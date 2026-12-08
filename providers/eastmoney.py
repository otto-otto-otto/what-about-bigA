"""东方财富接口（备用源；A 股 ETF 前复权 K 线主源）。

实测:
  批量快照 push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=...
    统一支持外盘期货、A 股 ETF 与外汇（133.USDCNH）:
    f2 最新  f15 最高  f16 最低  f17 开盘  f18 昨收  f124 报价时间(unix 秒)  f12 代码  f13 市场
    注意: 期货优先使用分时接口返回的 preSettlement 作为昨结；ETF 的 preSettlement 是前日参考净值，
          因此 ETF 必须只用 f18 / preClose 作为昨收！
  分时 push2his.eastmoney.com/api/qt/stock/trends2/get?ndays=1
  K线 push2his.eastmoney.com/api/qt/stock/kline/get?klt=101|102|103&fqt=0|1
  历史净值 api.fund.eastmoney.com/f10/lsjz?fundCode=XXXXXX&pageIndex=1&pageSize=1
"""
from __future__ import annotations

import asyncio
import re

import config
from config import Symbol

from .base import UA, Candle, Intraday, KlineData, NavInfo, Provider, ProviderError, Quote, parse_bj, pos

HEADERS = {
    "Referer": "https://quote.eastmoney.com/",
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
FUND_HEADERS = {
    "Referer": "https://fundf10.eastmoney.com/",
    "User-Agent": UA,
    "Accept": "*/*",
}
ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
TRENDS_URL = "https://push2his.eastmoney.com/api/qt/stock/trends2/get"
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
LSJZ_URL = "https://api.fund.eastmoney.com/f10/lsjz"
ULIST_FIELDS = "f2,f12,f13,f15,f16,f17,f18,f124,f441"
_KLT = {"day": 101, "week": 102, "month": 103}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class EastmoneyProvider(Provider):
    name = "eastmoney"
    label = "东方财富"

    def __init__(self, client):
        super().__init__(client)
        self._pre_settle: dict[str, float] = {}

    async def fetch_quotes(self, symbols: list[Symbol]) -> dict[str, Quote]:
        if not symbols:
            return {}
        by_secid = {s.em_secid: s for s in symbols}
        params = {"fltt": 2, "invt": 2, "fields": ULIST_FIELDS, "secids": ",".join(by_secid)}
        r = await self._get(ULIST_URL, headers=HEADERS, params=params)
        if r.status_code != 200:
            raise ProviderError(f"HTTP {r.status_code}")
        try:
            diff = (r.json().get("data") or {}).get("diff") or []
        except ValueError as e:
            raise ProviderError("JSON 解析失败") from e
        if isinstance(diff, dict):
            diff = list(diff.values())
        out: dict[str, Quote] = {}
        for it in diff:
            sym = by_secid.get(f"{it.get('f13')}.{it.get('f12')}")
            if not sym:
                continue
            prev_raw = pos(it.get("f18"))
            price = pos(it.get("f2")) or (prev_raw if sym.asset_type == "etf" else None)
            ts = it.get("f124")
            if price is None or not isinstance(ts, (int, float)) or ts <= 0:
                continue
            prev = (self._pre_settle.get(sym.id) or prev_raw) if sym.asset_type == "futures" else prev_raw
            iopv = pos(it.get("f441")) if sym.asset_type == "etf" else None
            out[sym.id] = Quote(
                symbol=sym.id, price=price,
                prev_close=prev,
                open=pos(it.get("f17")), high=pos(it.get("f15")), low=pos(it.get("f16")),
                quote_ts=float(ts), source=self.name, iopv=iopv,
            )
        if not out:
            raise ProviderError("返回内容中无有效报价")
        return out

    async def fetch_navs(self, symbols: list[Symbol]) -> dict[str, NavInfo]:
        etfs = [s for s in symbols if s.nav_code]
        if not etfs:
            return {}
        sem = asyncio.Semaphore(4)
        out: dict[str, NavInfo] = {}

        async def one(sym: Symbol) -> None:
            async with sem:
                params = {"fundCode": sym.nav_code, "pageIndex": 1, "pageSize": 1}
                try:
                    r = await self._get(LSJZ_URL, headers=FUND_HEADERS, params=params)
                    if r.status_code != 200:
                        return
                    lst = ((r.json().get("Data") or {}).get("LSJZList")) or []
                    if not lst:
                        return
                    row = lst[0]
                    nav = pos(row.get("DWJZ"))
                    dt = str(row.get("FSRQ") or "").strip()
                    if nav is not None and _DATE_RE.match(dt):
                        out[sym.id] = NavInfo(sym.id, nav, dt, self.name)
                except Exception:  # noqa: BLE001
                    return

        await asyncio.gather(*(one(s) for s in etfs))
        if not out:
            raise ProviderError("东财净值返回为空")
        return out

    async def fetch_iopvs(self, symbols: list[Symbol]) -> dict[str, float]:
        etfs = [s for s in symbols if s.asset_type == "etf"]
        if not etfs:
            return {}
        by_secid = {s.em_secid: s for s in etfs}
        params = {"fltt": 2, "invt": 2, "fields": "f12,f13,f441", "secids": ",".join(by_secid)}
        r = await self._get(ULIST_URL, headers=HEADERS, params=params)
        if r.status_code != 200:
            raise ProviderError(f"IOPV HTTP {r.status_code}")
        try:
            diff = (r.json().get("data") or {}).get("diff") or []
        except ValueError as e:
            raise ProviderError("IOPV JSON 解析失败") from e
        if isinstance(diff, dict):
            diff = list(diff.values())
        out: dict[str, float] = {}
        for it in diff:
            sym = by_secid.get(f"{it.get('f13')}.{it.get('f12')}")
            val = pos(it.get("f441"))
            if sym and val is not None:
                out[sym.id] = val
        if not out:
            raise ProviderError("东财 IOPV 返回为空")
        return out

    async def fetch_intraday(self, symbol: Symbol, trade_date: str | None = None) -> Intraday:  # noqa: ARG002
        params = {
            "secid": symbol.em_secid,
            "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
            "ndays": 1, "iscr": 0,
        }
        r = await self._get(TRENDS_URL, headers=HEADERS, params=params)
        try:
            d = r.json().get("data") or {}
        except ValueError as e:
            raise ProviderError("分时 JSON 解析失败") from e
        if symbol.asset_type == "futures":
            prev = pos(d.get("preSettlement")) or pos(d.get("preClose"))
            if prev:
                self._pre_settle[symbol.id] = prev
        else:
            prev = pos(d.get("preClose"))
        pts: dict[float, float] = {}
        for line in d.get("trends") or []:
            parts = str(line).split(",")
            if len(parts) < 3:
                continue
            ts = parse_bj(parts[0], "%Y-%m-%d %H:%M")
            price = pos(parts[2])
            if ts is not None and price is not None:
                pts[ts] = price
        if not pts:
            raise ProviderError("分时数据为空")
        return Intraday(symbol.id, prev, sorted(pts.items()), self.name)

    async def fetch_kline(self, symbol: Symbol, period: str) -> KlineData:
        klt = _KLT.get(period, 101)
        lmt = config.KLINE_LIMITS.get(period, 360)
        fqt = 1 if symbol.qfq else 0
        params = {
            "secid": symbol.em_secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": klt, "fqt": fqt, "end": "20500101", "lmt": lmt,
        }
        r = await self._get(KLINE_URL, headers=HEADERS, params=params)
        if r.status_code != 200:
            raise ProviderError(f"K线 HTTP {r.status_code}")
        try:
            klines = (r.json().get("data") or {}).get("klines") or []
        except ValueError as e:
            raise ProviderError("K线 JSON 解析失败") from e
        bars: list[Candle] = []
        for line in klines:
            parts = str(line).split(",")
            if len(parts) < 5:
                continue
            # 东财 K 线顺序：0日期, 1开, 2收, 3高, 4低
            o, c, h, l = pos(parts[1]), pos(parts[2]), pos(parts[3]), pos(parts[4])
            if None in (o, c, h, l):
                continue
            assert o is not None and c is not None and h is not None and l is not None
            bars.append(Candle(parts[0].strip(), o, max(h, o, c), min(l, o, c), c))
        if not bars:
            raise ProviderError("K线数据为空")
        return KlineData(symbol.id, period, bars, self.name, adjusted=bool(fqt))
