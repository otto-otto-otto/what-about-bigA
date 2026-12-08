"""新浪财经接口（主源）：支持外盘期货、A 股场内 ETF、外汇汇率与批量基金净值。

实测字段（hq.sinajs.cn/list=...，GBK 编码，必须带 Referer，否则 403）:
  外盘期货 hf_XXX:
    [0] 最新价  [1] 昨收  [4] 最高  [5] 最低  [6] 时间(BJ)  [7] 昨结  [8] 开盘  [12] 日期
  A股 ETF shXXXXXX / szXXXXXX:
    [0] 名称  [1] 今开  [2] 昨收  [3] 最新价  [4] 最高  [5] 最低  [30] 日期  [31] 时间(BJ)
  外汇 fx_susdcnh:
    [0] 时间(BJ)  [1] 买价/现价  [3] 昨收  [5] 开盘  [6] 最高  [7] 最低  [8] 现价  [17] 日期
  基金净值 f_XXXXXX:
    [0] 基金名  [1] 最新单位净值  [2] 累计净值  [3] 昨日净值  [4] 净值日期(YYYY-MM-DD)
"""
from __future__ import annotations

import re
import time
from datetime import datetime

import config
from config import Symbol

from .base import (
    BJ, UA, Candle, Intraday, KlineData, NavInfo, Provider, ProviderError, Quote,
    aggregate_candles, parse_bj, parse_jsonp, pos,
)

HEADERS = {"Referer": "https://finance.sina.com.cn/", "User-Agent": UA}
QUOTE_URL = "https://hq.sinajs.cn/list={codes}"
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q={codes}"
MIN_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t1hf_{s}=/"
           "GlobalFuturesService.getGlobalFuturesMinLine?symbol={s}")
DAILY_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{s}=/"
             "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={s}")
ETF_MIN_URL = "https://cn.finance.sina.com.cn/minline/getMinlineData?symbol={s}&version=7.11.0&dpc=1"
ETF_DAILY_URL = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                 "CN_MarketData.getKLineData?symbol={s}&scale=240&ma=no&datalen=1200")
FX_DAILY_URL = ("https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20_fx=/"
                "NewForexService.getDayKLine?symbol={s}")
_LINE_RE = re.compile(r'var hq_str_(\w+)="([^"]*)";')
_TENCENT_RE = re.compile(r'^v_(\w+)="([^"]*)";?')
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SinaProvider(Provider):
    name = "sina"
    label = "新浪财经"

    def __init__(self, client):
        super().__init__(client)
        self._daily_cache: dict[str, tuple[float, list[Candle]]] = {}

    async def fetch_quotes(self, symbols: list[Symbol]) -> dict[str, Quote]:
        if not symbols:
            return {}
        code_map = {s.sina_code: s for s in symbols}
        url = QUOTE_URL.format(codes=",".join(code_map))
        r = await self._get(url, headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"HTTP {r.status_code}")
        text = r.content.decode("gbk", errors="replace")
        out: dict[str, Quote] = {}
        for code, body in _LINE_RE.findall(text):
            sym = code_map.get(code)
            if not sym or not body:
                continue
            f = body.split(",")
            q = self._parse_quote(sym, f)
            if q is not None:
                out[sym.id] = q
        if not out:
            raise ProviderError("返回内容中无有效报价")
        return out

    def _parse_quote(self, sym: Symbol, f: list[str]) -> Quote | None:
        if sym.asset_type == "etf":
            if len(f) < 32:
                return None
            prev = pos(f[2])
            price = pos(f[3]) or prev
            if price is None:
                return None
            ts = parse_bj(f"{f[30]} {f[31]}", "%Y-%m-%d %H:%M:%S")
            if ts is None:
                return None
            return Quote(
                symbol=sym.id, price=price, prev_close=prev,
                open=pos(f[1]), high=pos(f[4]), low=pos(f[5]),
                quote_ts=ts, source=self.name,
            )
        if sym.asset_type == "fx":
            if len(f) < 18:
                return None
            price = pos(f[8]) or pos(f[1])
            if price is None:
                return None
            ts = parse_bj(f"{f[17]} {f[0]}", "%Y-%m-%d %H:%M:%S")
            if ts is None:
                return None
            return Quote(
                symbol=sym.id, price=price, prev_close=pos(f[3]),
                open=pos(f[5]), high=pos(f[6]), low=pos(f[7]),
                quote_ts=ts, source=self.name,
            )
        # futures
        if len(f) < 14:
            return None
        price = pos(f[0])
        if price is None:
            return None
        ts = parse_bj(f"{f[12]} {f[6]}", "%Y-%m-%d %H:%M:%S")
        if ts is None:
            return None
        return Quote(
            symbol=sym.id, price=price,
            prev_close=pos(f[7]) or pos(f[1]),
            open=pos(f[8]), high=pos(f[4]), low=pos(f[5]),
            quote_ts=ts, source=self.name,
        )

    async def fetch_navs(self, symbols: list[Symbol]) -> dict[str, NavInfo]:
        etfs = [s for s in symbols if s.nav_code]
        if not etfs:
            return {}
        code_map = {f"f_{s.nav_code}": s for s in etfs}
        url = QUOTE_URL.format(codes=",".join(code_map))
        r = await self._get(url, headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"净值 HTTP {r.status_code}")
        text = r.content.decode("gbk", errors="replace")
        out: dict[str, NavInfo] = {}
        for code, body in _LINE_RE.findall(text):
            sym = code_map.get(code)
            if not sym or not body:
                continue
            f = body.split(",")
            if len(f) < 5:
                continue
            nav = pos(f[1])
            dt = f[4].strip()
            if nav is not None and _DATE_RE.match(dt):
                out[sym.id] = NavInfo(sym.id, nav, dt, self.name)
        if not out:
            raise ProviderError("净值返回为空")
        return out

    async def fetch_iopvs(self, symbols: list[Symbol]) -> dict[str, float]:
        """新浪 ETF 行情无 IOPV 字段，改用腾讯财经批量行情接口字段 [78] 获取实时参考净值（IOPV）。"""
        etfs = [s for s in symbols if s.asset_type == "etf"]
        if not etfs:
            return {}
        code_map = {s.sina_code: s for s in etfs}
        url = TENCENT_QUOTE_URL.format(codes=",".join(code_map))
        r = await self._get(url, headers={"User-Agent": UA})
        if r.status_code != 200:
            raise ProviderError(f"IOPV HTTP {r.status_code}")
        text = r.content.decode("gbk", errors="replace")
        out: dict[str, float] = {}
        for line in text.splitlines():
            m = _TENCENT_RE.match(line.strip())
            if not m:
                continue
            sym = code_map.get(m.group(1))
            if not sym:
                continue
            parts = m.group(2).split("~")
            if len(parts) <= 78:
                continue
            val = pos(parts[78])
            if val is not None:
                out[sym.id] = val
        if not out:
            raise ProviderError("腾讯 IOPV 返回为空")
        return out

    async def fetch_intraday(self, symbol: Symbol, trade_date: str | None = None) -> Intraday:
        if symbol.asset_type == "etf":
            return await self._fetch_etf_intraday(symbol, trade_date)
        r = await self._get(MIN_URL.format(s=symbol.sina_min), headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"分时 HTTP {r.status_code}")
        data = parse_jsonp(r.text)
        rows = data.get("minLine_1d") if isinstance(data, dict) else None
        if not rows:
            raise ProviderError("分时数据为空")
        prev = None
        pts: dict[float, float] = {}
        for i, row in enumerate(rows):
            if not isinstance(row, list) or len(row) < 6:
                continue
            if i == 0 and len(row) >= 10:
                prev = pos(row[1])
            price = pos(row[-5])
            ts = parse_bj(str(row[-1]), "%Y-%m-%d %H:%M:%S")
            if price is not None and ts is not None:
                pts[ts] = price
        if not pts:
            raise ProviderError("分时数据无有效点")
        return Intraday(symbol.id, prev, sorted(pts.items()), self.name)

    async def _fetch_etf_intraday(self, symbol: Symbol, trade_date: str | None) -> Intraday:
        r = await self._get(ETF_MIN_URL.format(s=symbol.sina_code), headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"ETF分时 HTTP {r.status_code}")
        try:
            rows = ((r.json().get("result") or {}).get("data")) or []
        except ValueError as e:
            raise ProviderError("ETF分时 JSON 解析失败") from e
        if not rows:
            raise ProviderError("ETF分时数据为空")
        day = trade_date if (trade_date and _DATE_RE.match(trade_date)) else datetime.now(BJ).strftime("%Y-%m-%d")
        pts: dict[float, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            tm = str(row.get("m") or "").strip()
            price = pos(row.get("p"))
            if not tm or price is None:
                continue
            fmt = "%Y-%m-%d %H:%M:%S" if len(tm) == 8 else "%Y-%m-%d %H:%M"
            ts = parse_bj(f"{day} {tm}", fmt)
            if ts is not None:
                pts[ts] = price
        if not pts:
            raise ProviderError("ETF分时无有效点")
        return Intraday(symbol.id, None, sorted(pts.items()), self.name)

    async def _get_daily(self, symbol: Symbol) -> list[Candle]:
        cached = self._daily_cache.get(symbol.id)
        if cached and time.monotonic() - cached[0] < config.KLINE_CACHE_TTL:
            return cached[1]
        if symbol.asset_type == "fx":
            daily = await self._fetch_fx_daily(symbol)
        elif symbol.asset_type == "etf":
            daily = await self._fetch_etf_daily(symbol)
        else:
            daily = await self._fetch_futures_daily(symbol)
        self._daily_cache[symbol.id] = (time.monotonic(), daily)
        return daily

    async def _fetch_futures_daily(self, symbol: Symbol) -> list[Candle]:
        r = await self._get(DAILY_URL.format(s=symbol.sina_min), headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"K线 HTTP {r.status_code}")
        rows = parse_jsonp(r.text)
        if not isinstance(rows, list) or not rows:
            raise ProviderError("K线数据为空")
        by_date: dict[str, Candle] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            d = str(row.get("date") or "").strip()
            if not _DATE_RE.match(d):
                continue
            o, h, l, c = pos(row.get("open")), pos(row.get("high")), pos(row.get("low")), pos(row.get("close"))
            if None in (o, h, l, c):
                continue
            assert o is not None and h is not None and l is not None and c is not None
            by_date[d] = Candle(d, o, max(h, o, c), min(l, o, c), c)
        if not by_date:
            raise ProviderError("K线数据无有效行")
        return [by_date[k] for k in sorted(by_date)]

    async def _fetch_etf_daily(self, symbol: Symbol) -> list[Candle]:
        r = await self._get(ETF_DAILY_URL.format(s=symbol.sina_code), headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"ETF K线 HTTP {r.status_code}")
        try:
            rows = r.json()
        except ValueError as e:
            raise ProviderError("ETF K线 JSON 解析失败") from e
        if not isinstance(rows, list) or not rows:
            raise ProviderError("ETF K线数据为空")
        by_date: dict[str, Candle] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            d = str(row.get("day") or "").strip()[:10]
            if not _DATE_RE.match(d):
                continue
            o, h, l, c = pos(row.get("open")), pos(row.get("high")), pos(row.get("low")), pos(row.get("close"))
            if None in (o, h, l, c):
                continue
            assert o is not None and h is not None and l is not None and c is not None
            by_date[d] = Candle(d, o, max(h, o, c), min(l, o, c), c)
        if not by_date:
            raise ProviderError("ETF K线数据无有效行")
        return [by_date[k] for k in sorted(by_date)]

    async def _fetch_fx_daily(self, symbol: Symbol) -> list[Candle]:
        r = await self._get(FX_DAILY_URL.format(s=symbol.sina_min), headers=HEADERS)
        if r.status_code != 200:
            raise ProviderError(f"外汇K线 HTTP {r.status_code}")
        raw = parse_jsonp(r.text)
        if not isinstance(raw, str) or not raw:
            raise ProviderError("外汇K线为空")
        by_date: dict[str, Candle] = {}
        # 实测顺序: date,open,low,high,close
        for item in raw.split("|"):
            parts = item.strip().strip(",").split(",")
            if len(parts) < 5:
                continue
            d = parts[0].strip()
            if not _DATE_RE.match(d):
                continue
            o, l, h, c = pos(parts[1]), pos(parts[2]), pos(parts[3]), pos(parts[4])
            if None in (o, h, l, c):
                continue
            assert o is not None and h is not None and l is not None and c is not None
            by_date[d] = Candle(d, o, max(h, o, c), min(l, o, c), c)
        if not by_date:
            raise ProviderError("外汇K线无有效行")
        return [by_date[k] for k in sorted(by_date)]

    async def fetch_kline(self, symbol: Symbol, period: str) -> KlineData:
        daily = await self._get_daily(symbol)
        bars = aggregate_candles(daily, period)
        limit = config.KLINE_LIMITS.get(period, 360)
        return KlineData(symbol.id, period, bars[-limit:], self.name, adjusted=False)
