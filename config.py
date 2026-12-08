"""全局配置。所有数值可通过环境变量覆盖。

标的代码全部来自 probe_sources.py 实测结果（见 README「探针结论」）：
  新浪  hq.sinajs.cn  : hf_ES / hf_NQ / hf_XAU / hf_OIL
  东财  push2         : 103.ES00Y / 103.NQ00Y / 122.XAU / 112.B00Y
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


# 后台轮询周期（秒）。前端 3s/5s/10s 切换会在 [MIN, MAX] 区间内动态调整实际周期
POLL_INTERVAL = _f("POLL_INTERVAL", 5)
MIN_INTERVAL = 3.0
MAX_INTERVAL = 10.0
CLIENT_TTL = 30.0              # 前端心跳超过该时长未出现，视为已关闭的标签页

REQUEST_TIMEOUT = _f("REQUEST_TIMEOUT", 6)
HISTORY_REFRESH = _f("HISTORY_REFRESH", 60)        # 上游分时刷新周期（秒）
NAV_REFRESH = _f("NAV_REFRESH", 600)               # 基金官方净值刷新周期（秒）
IOPV_REFRESH = _f("IOPV_REFRESH", 10)              # 交易所实时参考净值(IOPV)刷新周期（秒）
KLINE_CACHE_TTL = _f("KLINE_CACHE_TTL", 300)       # K 线内存缓存周期（秒）
KLINE_LIMITS = {"day": 360, "week": 260, "month": 180}
FAIL_THRESHOLD = int(_f("FAIL_THRESHOLD", 3))     # 主源连续失败 N 次切换备用源
PRIMARY_PROBE_INTERVAL = _f("PRIMARY_PROBE_INTERVAL", 60)  # 备用期间探活主源周期
STALE_AFTER = _f("STALE_AFTER", 15)       # 超过该时长未成功抓取 -> stale
ERROR_AFTER = _f("ERROR_AFTER", 60)       # 超过该时长未成功抓取 -> error
CLOSED_AFTER = _f("CLOSED_AFTER", 900)    # 抓取成功但报价时间超过该时长未更新 -> closed
RETENTION_HOURS = _f("RETENTION_HOURS", 48)
PURGE_INTERVAL = 600

PRIMARY_SOURCE = os.getenv("PRIMARY_SOURCE", "sina").lower()
DB_PATH = Path(os.getenv("DB_PATH", BASE_DIR / "data" / "ticks.db"))


@dataclass(frozen=True)
class Symbol:
    id: str
    name_cn: str
    name_en: str
    sina_code: str       # hq.sinajs.cn 实时代码
    sina_min: str        # 新浪分时/K线代码参数
    em_secid: str        # 东方财富 secid
    decimals: int
    asset_type: str = "futures"   # futures | etf | fx
    group: str = ""               # SP500 | NDX100 (仅 ETF)
    benchmark: str = ""           # ES | NQ (ETF 锚定外盘期货 ID)
    nav_code: str = ""            # 6 位基金代码（查官方净值）
    qfq: bool = False             # K 线是否采用前复权


SYMBOLS: list[Symbol] = [
    Symbol("ES", "标普500期货", "E-mini S&P 500", "hf_ES", "ES", "103.ES00Y", 2),
    Symbol("NQ", "纳指100期货", "E-mini Nasdaq-100", "hf_NQ", "NQ", "103.NQ00Y", 2),
    Symbol("XAU", "伦敦金现货", "Spot Gold XAUUSD", "hf_XAU", "XAU", "122.XAU", 2),
    Symbol("BRENT", "布伦特原油期货", "Brent Crude Futures", "hf_OIL", "OIL", "112.B00Y", 2),
]

FX_SYMBOL = Symbol("USDCNH", "离岸人民币", "USD/CNH", "fx_susdcnh", "fx_susdcnh", "133.USDCNH", 4, asset_type="fx")

# 全市场纯追踪标普500 / 纳指100 的 A 股场内 ETF（2026-12-07 探针全量排查，不含 LOF 及行业主题 ETF）
ETF_SYMBOLS: list[Symbol] = [
    # 标普500 ETF (4)
    Symbol("513500", "博时标普500ETF", "SH · 513500", "sh513500", "sh513500", "1.513500", 3, "etf", "SP500", "ES", "513500", True),
    Symbol("159612", "国泰标普500ETF", "SZ · 159612", "sz159612", "sz159612", "0.159612", 3, "etf", "SP500", "ES", "159612", True),
    Symbol("513650", "南方标普500ETF", "SH · 513650", "sh513650", "sh513650", "1.513650", 3, "etf", "SP500", "ES", "513650", True),
    Symbol("159655", "华夏标普500ETF", "SZ · 159655", "sz159655", "sz159655", "0.159655", 3, "etf", "SP500", "ES", "159655", True),
    # 纳指100 ETF (12)
    Symbol("513100", "国泰纳指100ETF", "SH · 513100", "sh513100", "sh513100", "1.513100", 3, "etf", "NDX100", "NQ", "513100", True),
    Symbol("159941", "广发纳指100ETF", "SZ · 159941", "sz159941", "sz159941", "0.159941", 3, "etf", "NDX100", "NQ", "159941", True),
    Symbol("513300", "华夏纳指100ETF", "SH · 513300", "sh513300", "sh513300", "1.513300", 3, "etf", "NDX100", "NQ", "513300", True),
    Symbol("159632", "华安纳指100ETF", "SZ · 159632", "sz159632", "sz159632", "0.159632", 3, "etf", "NDX100", "NQ", "159632", True),
    Symbol("159659", "招商纳指100ETF", "SZ · 159659", "sz159659", "sz159659", "0.159659", 3, "etf", "NDX100", "NQ", "159659", True),
    Symbol("159660", "汇添富纳指100ETF", "SZ · 159660", "sz159660", "sz159660", "0.159660", 3, "etf", "NDX100", "NQ", "159660", True),
    Symbol("513110", "华泰柏瑞纳指100ETF", "SH · 513110", "sh513110", "sh513110", "1.513110", 3, "etf", "NDX100", "NQ", "513110", True),
    Symbol("513390", "博时纳指100ETF", "SH · 513390", "sh513390", "sh513390", "1.513390", 3, "etf", "NDX100", "NQ", "513390", True),
    Symbol("159501", "嘉实纳指100ETF", "SZ · 159501", "sz159501", "sz159501", "0.159501", 3, "etf", "NDX100", "NQ", "159501", True),
    Symbol("159513", "大成纳指100ETF", "SZ · 159513", "sz159513", "sz159513", "0.159513", 3, "etf", "NDX100", "NQ", "159513", True),
    Symbol("159696", "易方达纳指100ETF", "SZ · 159696", "sz159696", "sz159696", "0.159696", 3, "etf", "NDX100", "NQ", "159696", True),
    Symbol("513870", "富国纳指100ETF", "SH · 513870", "sh513870", "sh513870", "1.513870", 3, "etf", "NDX100", "NQ", "513870", True),
]

ALL_SYMBOLS: list[Symbol] = SYMBOLS + ETF_SYMBOLS
FUTURES_MAP = {s.id: s for s in SYMBOLS}
ETF_MAP = {s.id: s for s in ETF_SYMBOLS}
SYMBOL_MAP = {s.id: s for s in ALL_SYMBOLS}
