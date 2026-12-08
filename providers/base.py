"""数据源适配层公共定义。"""
from __future__ import annotations

import asyncio
import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from config import Symbol

BJ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class ProviderError(Exception):
    """上游请求失败 / 返回无法解析。"""


@dataclass
class Quote:
    symbol: str
    price: float
    prev_close: float | None
    open: float | None
    high: float | None
    low: float | None
    quote_ts: float          # 上游报价时间（epoch 秒）
    source: str
    iopv: float | None = None  # ETF 实时参考净值（IOPV），仅部分源提供


@dataclass
class Intraday:
    symbol: str
    prev_close: float | None
    points: list[tuple[float, float]] = field(default_factory=list)  # (epoch 秒, 价格)
    source: str = ""


@dataclass
class Candle:
    date: str       # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float


@dataclass
class KlineData:
    symbol: str
    period: str     # day | week | month
    bars: list[Candle] = field(default_factory=list)
    source: str = ""
    adjusted: bool = False


@dataclass
class NavInfo:
    symbol: str
    nav: float
    nav_date: str   # YYYY-MM-DD
    source: str = ""


def period_key(date_str: str, period: str) -> str:
    if period == "month":
        return date_str[:7]
    if period == "week":
        iso = datetime.strptime(date_str, "%Y-%m-%d").date().isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    return date_str


def aggregate_candles(daily: list[Candle], period: str) -> list[Candle]:
    """将按日期升序排列的日 K 聚合为周 K 或月 K（date 取该周期最后一个交易日）。"""
    if period == "day" or not daily:
        return list(daily)
    out: list[Candle] = []
    cur_key: str | None = None
    cur: Candle | None = None
    for b in daily:
        k = period_key(b.date, period)
        if k != cur_key or cur is None:
            if cur is not None:
                out.append(cur)
            cur_key = k
            cur = Candle(b.date, b.open, b.high, b.low, b.close)
        else:
            cur.date = b.date
            if b.high > cur.high:
                cur.high = b.high
            if b.low < cur.low:
                cur.low = b.low
            cur.close = b.close
    if cur is not None:
        out.append(cur)
    return out


def pos(v: Any) -> float | None:
    """转换为正浮点数；空串、'-'、0、负数均返回 None。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def parse_bj(s: str, fmt: str) -> float | None:
    try:
        return datetime.strptime(s.strip(), fmt).replace(tzinfo=BJ).timestamp()
    except (ValueError, AttributeError):
        return None


_JSONP_RE = re.compile(r"=\s*\((.*)\)\s*;?\s*$", re.S)


def parse_jsonp(text: str) -> Any:
    m = _JSONP_RE.search(text)
    if not m:
        raise ProviderError("jsonp 格式无法识别")
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise ProviderError(f"jsonp 解析失败: {e}") from e


class Provider(ABC):
    name: str = ""
    label: str = ""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, url: str, **kw) -> httpx.Response:
        """GET；连接被重置/协议错误时最多重试 2 次（超时不重试，避免拖慢轮询）。"""
        for attempt in (1, 2, 3):
            try:
                return await self.client.get(url, **kw)
            except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError) as e:
                if attempt == 3:
                    raise ProviderError(f"请求失败: {type(e).__name__}") from e
                await asyncio.sleep(0.4 * attempt)
            except httpx.HTTPError as e:
                raise ProviderError(f"请求失败: {type(e).__name__}") from e
        raise ProviderError("unreachable")

    @abstractmethod
    async def fetch_quotes(self, symbols: list[Symbol]) -> dict[str, Quote]:
        """返回 {symbol_id: Quote}；全部失败时抛 ProviderError。"""

    @abstractmethod
    async def fetch_intraday(self, symbol: Symbol, trade_date: str | None = None) -> Intraday:
        """返回当日（最近一个交易日）分时；失败抛 ProviderError。"""

    @abstractmethod
    async def fetch_kline(self, symbol: Symbol, period: str) -> KlineData:
        """返回日/周/月 K 线（period in {'day','week','month'}）；失败抛 ProviderError。"""

    async def fetch_navs(self, symbols: list[Symbol]) -> dict[str, NavInfo]:
        """返回 {symbol_id: NavInfo}；默认不支持则抛 ProviderError。"""
        raise ProviderError("该数据源不支持净值查询")

    async def fetch_iopvs(self, symbols: list[Symbol]) -> dict[str, float]:
        """返回 ETF 实时参考净值 {symbol_id: iopv}；默认不支持则抛 ProviderError。"""
        raise ProviderError("该数据源不支持 IOPV 查询")
