"""后台统一轮询 + 内存缓存 + SQLite 采样 + 分时合并 + ETF 实时估算溢价引擎。"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import config
from config import ALL_SYMBOLS, ETF_SYMBOLS, FX_SYMBOL, SYMBOL_MAP, SYMBOLS, Symbol
from failover import FailoverRouter
from providers import Candle, Intraday, KlineData, NavInfo, Quote
from providers.base import BJ, period_key
from storage import TickStore

log = logging.getLogger("market")

STATUS_TEXT = {"live": "正常实时", "stale": "数据延迟", "closed": "休市或无更新", "error": "连接异常"}


def bj_str(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, BJ).strftime("%Y-%m-%d %H:%M:%S") if ts else None


def bj_date(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, BJ).strftime("%Y-%m-%d") if ts else None


def trading_day_start(ts: float, asset_type: str = "futures") -> float:
    """交易日起点：外盘期货为北京时间 06:00；A 股 ETF 为北京时间 00:00。"""
    dt = datetime.fromtimestamp(ts, BJ)
    if asset_type == "etf":
        return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    start = dt.replace(hour=6, minute=0, second=0, microsecond=0)
    if dt < start:
        start -= timedelta(days=1)
    return start.timestamp()


def minute_bucket(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """按分钟聚合，保留每分钟最后一个点（含真实时间戳）。"""
    buckets: dict[int, tuple[float, float]] = {}
    for ts, p in points:
        buckets[int(ts // 60)] = (ts, p)
    return [buckets[k] for k in sorted(buckets)]


def _ref_close_for_date(
    daily_bars: list[Candle] | None,
    target_date: str,
    live_quote: Quote | None = None,
    asset_type: str = "futures",
) -> tuple[float | None, str | None]:
    """查找 <= target_date 的最近一根日 K 收盘价作为净值日期对齐基准。"""
    matched: Candle | None = None
    if daily_bars:
        for b in daily_bars:
            if b.date <= target_date:
                matched = b
            else:
                break
    # 若精准命中 target_date，直接返回
    if matched and matched.date == target_date:
        return matched.close, matched.date
    # 若日 K 尚未落盘 target_date，但实时报价已是更晚交易日，prev_close 恰好对应 target_date 收盘/结算
    if live_quote and live_quote.prev_close:
        q_day = datetime.fromtimestamp(trading_day_start(live_quote.quote_ts, asset_type), BJ).strftime("%Y-%m-%d")
        if q_day > target_date and (matched is None or matched.date < target_date):
            return live_quote.prev_close, target_date
    if matched:
        return matched.close, matched.date
    if live_quote and live_quote.prev_close:
        return live_quote.prev_close, target_date
    return None, None


@dataclass
class SymbolState:
    quote: Quote | None = None
    last_ok: float | None = None         # 最近一次成功抓到该标的的本地时间
    last_attempt_ok: bool = False
    last_error: str | None = None
    intraday: Intraday | None = None
    intraday_at: float = 0.0
    intraday_error: str | None = None
    nav: NavInfo | None = None
    nav_at: float = 0.0
    iopv: float | None = None
    iopv_at: float = 0.0


class MarketService:
    def __init__(
        self,
        router: FailoverRouter,
        store: TickStore,
        symbols: list[Symbol] = SYMBOLS,
        etf_symbols: list[Symbol] = ETF_SYMBOLS,
        fx_symbol: Symbol = FX_SYMBOL,
    ):
        self.router = router
        self.store = store
        self.symbols = list(symbols)
        self.etf_symbols = list(etf_symbols)
        self.fx_symbol = fx_symbol
        self._poll_symbols: list[Symbol] = self.symbols + [self.fx_symbol] + self.etf_symbols
        self._all_map: dict[str, Symbol] = {s.id: s for s in self._poll_symbols}
        self.state: dict[str, SymbolState] = {s.id: SymbolState() for s in self._poll_symbols}

        self._clients: dict[str, tuple[float, float]] = {}
        self._task: asyncio.Task | None = None
        self._hist_task: asyncio.Task | None = None
        self._nav_task: asyncio.Task | None = None
        self._iopv_task: asyncio.Task | None = None
        self._poll_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._last_hist = 0.0
        self._last_nav = 0.0
        self._last_iopv = 0.0
        self._last_purge = 0.0
        self._last_poll = 0.0
        self.last_success: float | None = None
        self.etf_last_success: float | None = None
        self.started_at = time.time()
        self._kline_cache: dict[tuple[str, str], tuple[float, KlineData]] = {}
        self._kline_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._ref_daily: dict[str, tuple[float, list[Candle]]] = {}

    # ------------------------------------------------------------------ 轮询周期
    def register_client(self, cid: str | None, interval: float | None) -> None:
        if not cid or interval is None:
            return
        iv = min(max(float(interval), config.MIN_INTERVAL), config.MAX_INTERVAL)
        now = time.time()
        old = self._clients.get(cid)
        self._clients[cid[:64]] = (iv, now)
        for k in [k for k, (_, t) in self._clients.items() if now - t > config.CLIENT_TTL]:
            self._clients.pop(k, None)
        if len(self._clients) > 200:
            self._clients.clear()
        if old is None or old[0] != iv:
            self._wake.set()

    @property
    def interval(self) -> float:
        now = time.time()
        active = [iv for iv, t in self._clients.values() if now - t <= config.CLIENT_TTL]
        base = min(active) if active else config.POLL_INTERVAL
        return min(max(base, config.MIN_INTERVAL), config.MAX_INTERVAL)

    # ------------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        # 启动时先同步完成首轮报价 + 净值/基准日K + 分时抓取（最多等 15 秒），保证首屏与切页即有完整数据
        try:
            await asyncio.wait_for(self._warmup(), timeout=15)
        except Exception as e:  # noqa: BLE001
            log.warning("预热未完成: %r（后台继续）", e)
        self._task = asyncio.create_task(self._loop(), name="market-poller")

    async def _warmup(self) -> None:
        await self.poll_once()
        tasks = [asyncio.shield(t) for t in (self._nav_task, self._hist_task, self._iopv_task) if t is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        fut_ok = sum(1 for s in self.symbols if self.state[s.id].quote)
        etf_ok = sum(1 for s in self.etf_symbols if self.state[s.id].quote)
        nav_ok = sum(1 for s in self.etf_symbols if self.state[s.id].nav)
        log.info(
            "预热完成: 外盘 %d/%d, ETF %d/%d, 净值 %d/%d, 汇率=%s",
            fut_ok, len(self.symbols), etf_ok, len(self.etf_symbols),
            nav_ok, len(self.etf_symbols),
            f"{self.state[self.fx_symbol.id].quote.price:.4f}" if self.state[self.fx_symbol.id].quote else "N/A",
        )

    async def stop(self) -> None:
        for t in (self._task, self._hist_task, self._nav_task, self._iopv_task):
            if t:
                t.cancel()
        for t in (self._task, self._hist_task, self._nav_task, self._iopv_task):
            if t:
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    async def _loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("轮询异常")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def refresh_now(self) -> None:
        """手动刷新：2 秒内去重，避免频繁点击打到上游。"""
        now = time.time()
        if now - self._last_poll < 2:
            return
        await self.poll_once()
        # 若净值/基准日 K 缺失，或距上次刷新超过 30 秒，手动刷新顺带更新官方净值与基准日 K
        missing_nav = any(self.state[s.id].nav is None for s in self.etf_symbols)
        missing_ref = any(k not in self._ref_daily for k in ("ES", "NQ", self.fx_symbol.id))
        if (missing_nav or missing_ref or now - self._last_nav >= 30) and (
                self._nav_task is None or self._nav_task.done()):
            self._last_nav = now
            self._nav_task = asyncio.create_task(self._refresh_nav_and_refs())
        if self.etf_symbols and (self._iopv_task is None or self._iopv_task.done()):
            missing_iopv = any(self.state[s.id].iopv is None for s in self.etf_symbols)
            if missing_iopv or now - self._last_iopv >= 2:
                self._last_iopv = now
                self._iopv_task = asyncio.create_task(self._refresh_iopvs())

    # ------------------------------------------------------------------ 抓取
    async def poll_once(self) -> None:
        async with self._poll_lock:
            self._last_poll = time.time()
            quotes, err = await self.router.fetch_quotes(self._poll_symbols)
            now = time.time()
            rows = []
            fut_hit = False
            etf_hit = False
            for s in self._poll_symbols:
                st = self.state[s.id]
                q = quotes.get(s.id)
                if q is None:
                    st.last_attempt_ok = False
                    st.last_error = err or "本轮未返回该标的"
                    continue
                if q.quote_ts > now + 120:
                    q.quote_ts = now
                if q.prev_close is None and st.intraday and st.intraday.prev_close:
                    q.prev_close = st.intraday.prev_close
                st.quote, st.last_ok, st.last_attempt_ok, st.last_error = q, now, True, None
                if q.iopv is not None:
                    st.iopv, st.iopv_at = q.iopv, now
                if s.asset_type in ("futures", "etf"):
                    rows.append((s.id, int(q.quote_ts), q.price))
                if s.asset_type == "futures":
                    fut_hit = True
                elif s.asset_type == "etf":
                    etf_hit = True
            if fut_hit:
                self.last_success = now
            if etf_hit:
                self.etf_last_success = now
            if rows:
                try:
                    await asyncio.to_thread(self.store.insert_many, rows)
                except Exception:  # noqa: BLE001
                    log.exception("写入 SQLite 失败")

            if now - self._last_hist >= config.HISTORY_REFRESH and (
                    self._hist_task is None or self._hist_task.done()):
                self._last_hist = now
                self._hist_task = asyncio.create_task(self._refresh_intraday())

            if now - self._last_nav >= config.NAV_REFRESH and (
                    self._nav_task is None or self._nav_task.done()):
                self._last_nav = now
                self._nav_task = asyncio.create_task(self._refresh_nav_and_refs())

            if self.etf_symbols and (self._iopv_task is None or self._iopv_task.done()):
                missing_iopv = any(self.state[s.id].iopv is None for s in self.etf_symbols)
                due_iopv = (now - self._last_iopv >= 2) if missing_iopv else (now - self._last_iopv >= config.IOPV_REFRESH)
                if due_iopv:
                    # 若本轮东财已直接在报价中带回全部 ETF 的 IOPV，无需重复请求
                    need_iopv = any(
                        not (self.state[s.id].quote and self.state[s.id].quote.iopv is not None)
                        for s in self.etf_symbols
                    )
                    if need_iopv:
                        self._last_iopv = now
                        self._iopv_task = asyncio.create_task(self._refresh_iopvs())

            if now - self._last_purge >= config.PURGE_INTERVAL:
                self._last_purge = now
                cutoff = now - config.RETENTION_HOURS * 3600
                n = await asyncio.to_thread(self.store.purge, cutoff)
                if n:
                    log.info("清理过期采样 %d 条", n)

    async def _refresh_intraday(self) -> None:
        sem = asyncio.Semaphore(6)
        targets = self.symbols + self.etf_symbols

        async def one(s: Symbol) -> None:
            st = self.state[s.id]
            trade_date = bj_date(st.quote.quote_ts) if (s.asset_type == "etf" and st.quote) else None
            async with sem:
                try:
                    st.intraday = await self.router.fetch_intraday(s, trade_date=trade_date)
                    st.intraday_at, st.intraday_error = time.time(), None
                except Exception as e:  # noqa: BLE001
                    st.intraday_error = str(e)
                    log.warning("分时获取失败 %s: %s（使用本地采样）", s.id, e)

        await asyncio.gather(*(one(s) for s in targets))

    async def _refresh_nav_and_refs(self) -> None:
        # 1) 刷新 ETF 最新官方单位净值
        if self.etf_symbols:
            try:
                navs, err = await self.router.fetch_navs(self.etf_symbols)
                now = time.time()
                for sid, info in navs.items():
                    if sid in self.state:
                        self.state[sid].nav = info
                        self.state[sid].nav_at = now
                if err:
                    log.warning("净值获取告警: %s", err)
            except Exception as e:  # noqa: BLE001
                log.warning("净值刷新失败: %s", e)

        # 2) 刷新 ES / NQ / USDCNH 日 K 作为按 nav_date 对齐的历史收盘基准
        ref_syms = [self._all_map[k] for k in ("ES", "NQ", self.fx_symbol.id) if k in self._all_map]

        async def load_ref(s: Symbol) -> None:
            try:
                kd = await self.router.fetch_kline(s, "day")
                if kd.bars:
                    self._ref_daily[s.id] = (time.time(), kd.bars)
                    self._kline_cache[(s.id, "day")] = (time.time(), kd)
            except Exception as e:  # noqa: BLE001
                log.warning("基准日K刷新失败 %s: %s", s.id, e)

        await asyncio.gather(*(load_ref(s) for s in ref_syms))

    async def _refresh_iopvs(self) -> None:
        if not self.etf_symbols:
            return
        try:
            iopvs = await self.router.fetch_iopvs(self.etf_symbols)
            now = time.time()
            for sid, val in iopvs.items():
                if sid in self.state:
                    self.state[sid].iopv = val
                    self.state[sid].iopv_at = now
        except Exception as e:  # noqa: BLE001
            log.debug("IOPV 刷新失败: %s", e)

    # ------------------------------------------------------------------ 输出
    def _status(self, st: SymbolState, now: float) -> str:
        if st.quote is None or st.last_ok is None:
            return "error"
        since_ok = now - st.last_ok
        if since_ok > config.ERROR_AFTER:
            return "error"
        if not st.last_attempt_ok or since_ok > max(config.STALE_AFTER, self.interval * 3):
            return "stale"
        if now - st.quote.quote_ts > config.CLOSED_AFTER:
            return "closed"
        return "live"

    def _overall(self, items: list[dict]) -> str:
        if not items:
            return "error"
        statuses = {i["status"] for i in items}
        if statuses == {"error"}:
            return "error"
        if statuses & {"error", "stale"}:
            return "degraded"
        if self.router.on_backup or any(i["backup"] for i in items):
            return "backup"
        if statuses == {"closed"}:
            return "closed"
        return "live"

    def _quote_item(self, s: Symbol, now: float) -> dict:
        st = self.state[s.id]
        q = st.quote
        status = self._status(st, now)
        change = pct = None
        if q and q.prev_close:
            change = q.price - q.prev_close
            pct = change / q.prev_close * 100
        return {
            "id": s.id, "name_cn": s.name_cn, "name_en": s.name_en, "decimals": s.decimals,
            "asset_type": s.asset_type,
            "price": q.price if q else None,
            "prev_close": q.prev_close if q else None,
            "open": q.open if q else None,
            "high": q.high if q else None,
            "low": q.low if q else None,
            "change": round(change, 6) if change is not None else None,
            "change_pct": round(pct, 4) if pct is not None else None,
            "quote_ts": int(q.quote_ts * 1000) if q else None,
            "quote_time": bj_str(q.quote_ts) if q else None,
            "source": q.source if q else None,
            "backup": bool(q and q.source != self.router.primary.name),
            "status": status,
            "status_text": STATUS_TEXT[status],
            "last_update": bj_str(st.last_ok),
            "message": st.last_error,
        }

    def _calc_etf_premium(
        self, s: Symbol, q: Quote | None, nav: NavInfo | None, iopv: float | None = None
    ) -> dict:
        off_prem = None
        if q and q.price and iopv and iopv > 0:
            off_prem = round((q.price / iopv - 1.0) * 100.0, 4)
        out: dict = {
            "nav": nav.nav if nav else None,
            "nav_date": nav.nav_date if nav else None,
            "nav_source": nav.source if nav else None,
            "iopv": round(iopv, 6) if iopv else None,
            "official_premium_pct": off_prem,
            "est_nav": None,
            "premium_pct": None,
            "premium_mode": "unavailable",
            "premium_note": None,
            "fut_now": None,
            "fut_ref": None,
            "fut_ref_date": None,
            "fut_chg_pct": None,
            "fx_now": None,
            "fx_ref": None,
            "fx_ref_date": None,
            "fx_chg_pct": None,
        }
        if nav is None:
            out["premium_note"] = "官方净值暂缺"
            return out

        bench_st = self.state.get(s.benchmark)
        bench_q = bench_st.quote if bench_st else None
        bench_bars = (self._ref_daily.get(s.benchmark) or (0.0, None))[1]
        fut_ref, fut_ref_date = _ref_close_for_date(bench_bars, nav.nav_date, bench_q, "futures")

        fx_st = self.state.get(self.fx_symbol.id)
        fx_q = fx_st.quote if fx_st else None
        fx_bars = (self._ref_daily.get(self.fx_symbol.id) or (0.0, None))[1]
        fx_ref, fx_ref_date = _ref_close_for_date(fx_bars, nav.nav_date, fx_q, "fx")

        fut_now = bench_q.price if bench_q else None
        fx_now = fx_q.price if fx_q else None
        out["fut_now"] = fut_now
        out["fut_ref"] = fut_ref
        out["fut_ref_date"] = fut_ref_date
        out["fx_now"] = fx_now
        out["fx_ref"] = fx_ref
        out["fx_ref_date"] = fx_ref_date

        if fut_now and fut_ref:
            fut_ratio = fut_now / fut_ref
            out["fut_chg_pct"] = round((fut_ratio - 1.0) * 100.0, 4)
            if fx_now and fx_ref:
                fx_ratio = fx_now / fx_ref
                out["fx_chg_pct"] = round((fx_ratio - 1.0) * 100.0, 4)
                est_nav = nav.nav * fut_ratio * fx_ratio
                out["premium_mode"] = "estimated"
            else:
                est_nav = nav.nav * fut_ratio
                out["premium_mode"] = "estimated_no_fx"
                out["premium_note"] = "汇率数据暂缺，仅按期货涨跌估算"
        else:
            est_nav = nav.nav
            out["premium_mode"] = "static"
            out["premium_note"] = "期货或基准日K暂缺，降级使用官方净值静态溢价"

        out["est_nav"] = round(est_nav, 6)
        if q and q.price and est_nav > 0:
            out["premium_pct"] = round((q.price / est_nav - 1.0) * 100.0, 4)
        return out

    def snapshot(self) -> dict:
        now = time.time()
        items = [self._quote_item(s, now) for s in self.symbols]
        return {
            "overall": self._overall(items),
            "server_time": bj_str(now),
            "server_ts": int(now * 1000),
            "last_success": bj_str(self.last_success),
            "poll_interval": self.interval,
            "active_source": self.router.active.name,
            "primary_source": self.router.primary.name,
            "on_backup": self.router.on_backup,
            "quotes": items,
        }

    def etf_snapshot(self) -> dict:
        now = time.time()
        items = []
        for s in self.etf_symbols:
            st = self.state[s.id]
            item = self._quote_item(s, now)
            item["group"] = s.group
            item["benchmark"] = s.benchmark
            item.update(self._calc_etf_premium(s, st.quote, st.nav, st.iopv))
            items.append(item)

        benchmarks = {}
        for bid in ("ES", "NQ", self.fx_symbol.id):
            if bid in self._all_map:
                benchmarks[bid] = self._quote_item(self._all_map[bid], now)

        return {
            "overall": self._overall(items),
            "server_time": bj_str(now),
            "server_ts": int(now * 1000),
            "last_success": bj_str(self.etf_last_success),
            "poll_interval": self.interval,
            "active_source": self.router.active.name,
            "primary_source": self.router.primary.name,
            "on_backup": self.router.on_backup,
            "benchmarks": benchmarks,
            "quotes": items,
        }

    def history(self, sid: str) -> dict:
        s = SYMBOL_MAP[sid]
        st = self.state[sid]
        q = st.quote
        intr = st.intraday
        ref_ts = q.quote_ts if q else (self.store.last_ts(sid) or time.time())
        day0 = trading_day_start(ref_ts, s.asset_type)
        use_up = bool(intr and intr.points and trading_day_start(intr.points[-1][0], s.asset_type) == day0)
        if use_up:
            assert intr is not None
            last_up = intr.points[-1][0]
            local = self.store.query(sid, since=last_up + 1)
            points = minute_bucket(list(intr.points) + local)
            source = f"{intr.source}+local" if local else intr.source
        else:
            points = minute_bucket(self.store.query(sid, since=day0))
            source = "local"
        if q and (not points or q.quote_ts > points[-1][0]) and trading_day_start(q.quote_ts, s.asset_type) == day0:
            points.append((q.quote_ts, q.price))
        prev = (q.prev_close if q else None) or (intr.prev_close if intr else None)
        return {
            "id": s.id,
            "prev_close": prev,
            "session_start": int(day0 * 1000),
            "source": source,
            "upstream_error": st.intraday_error,
            "points": [[int(t * 1000), p] for t, p in points],
        }

    async def kline(self, sid: str, period: str) -> dict:
        s = SYMBOL_MAP[sid]
        key = (sid, period)
        now = time.time()
        cached = self._kline_cache.get(key)
        stale = False
        err: str | None = None
        data: KlineData | None = cached[1] if cached else None
        updated_at: float | None = cached[0] if cached else None

        if not cached or now - cached[0] >= config.KLINE_CACHE_TTL:
            lock = self._kline_locks.setdefault(key, asyncio.Lock())
            async with lock:
                cached = self._kline_cache.get(key)
                if not cached or time.time() - cached[0] >= config.KLINE_CACHE_TTL:
                    try:
                        fetched = await self.router.fetch_kline(s, period)
                        updated_at = time.time()
                        self._kline_cache[key] = (updated_at, fetched)
                        data = fetched
                    except Exception as e:  # noqa: BLE001
                        err = str(e)
                        log.warning("K线获取失败 %s/%s: %s", sid, period, e)
                        if cached:
                            data, updated_at, stale = cached[1], cached[0], True
                else:
                    updated_at, data = cached

        bars = [Candle(b.date, b.open, b.high, b.low, b.close) for b in (data.bars if data else [])]
        q = self.state[sid].quote
        if q and bars:
            q_date = datetime.fromtimestamp(trading_day_start(q.quote_ts, s.asset_type), BJ).strftime("%Y-%m-%d")
            last = bars[-1]
            cur_k = period_key(last.date, period)
            q_k = period_key(q_date, period)
            if q_k == cur_k:
                last.date = max(last.date, q_date)
                last.close = q.price
                last.high = max(last.high, q.high or q.price, q.price)
                last.low = min(last.low, q.low or q.price, q.price)
            elif q_date > last.date:
                o = q.open or q.price
                bars.append(Candle(
                    q_date, o, max(o, q.high or q.price, q.price),
                    min(o, q.low or q.price, q.price), q.price,
                ))

        return {
            "id": s.id,
            "name_cn": s.name_cn,
            "name_en": s.name_en,
            "decimals": s.decimals,
            "period": period,
            "source": data.source if data else None,
            "adjusted": bool(data.adjusted) if data else False,
            "updated_at": bj_str(updated_at),
            "stale": stale,
            "error": err,
            "bars": [{"d": b.date, "o": b.open, "h": b.high, "l": b.low, "c": b.close} for b in bars],
        }
