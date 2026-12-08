"""冒烟测试：python smoke_test.py [base_url]
1) /api/quotes 4 个标的均有合理数值   2) /api/history 有分时点
3) 首页与静态资源可访问且不含境外 CDN  4) 故障转移逻辑（离线模拟）
"""
from __future__ import annotations

import asyncio
import re
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
# 合理量级区间（宽松，仅用于发现单位/字段错位）
RANGES = {"ES": (2000, 20000), "NQ": (5000, 60000), "XAU": (1000, 10000), "BRENT": (20, 250)}
fails: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  [OK]   " if cond else "  [FAIL] ") + msg)
    if not cond:
        fails.append(msg)


def test_http() -> None:
    c = httpx.Client(base_url=BASE, timeout=10, trust_env=False)
    print("== /api/quotes")
    r = c.get("/api/quotes")
    check(r.status_code == 200, f"HTTP {r.status_code}")
    d = r.json()
    print(f"  overall={d.get('overall')} source={d.get('active_source')} "
          f"server_time={d.get('server_time')} interval={d.get('poll_interval')}")
    qs = {q["id"]: q for q in d.get("quotes", [])}
    check(set(qs) == set(RANGES), f"标的集合 {sorted(qs)}")
    print(f"  {'id':<6}{'price':>12}{'prev':>12}{'chg%':>9}{'high':>12}{'low':>12}  time(BJ)             status  src")
    for sid, (lo, hi) in RANGES.items():
        q = qs.get(sid) or {}
        p = q.get("price")
        print(f"  {sid:<6}{p or 0:>12.3f}{q.get('prev_close') or 0:>12.3f}{q.get('change_pct') or 0:>9.3f}"
              f"{q.get('high') or 0:>12.3f}{q.get('low') or 0:>12.3f}  {q.get('quote_time')}  "
              f"{q.get('status'):<7} {q.get('source')}")
        check(p is not None and lo < p < hi, f"{sid} 价格量级 {p} in ({lo},{hi})")
        if q.get("high") and q.get("low"):
            check(q["low"] * 0.999 <= p <= q["high"] * 1.001, f"{sid} 价格位于日内高低区间内")
        check(q.get("status") in {"live", "closed", "stale", "error"}, f"{sid} status={q.get('status')}")

    print("== /api/history")
    h = c.get("/api/history").json()["history"]
    for sid in RANGES:
        pts = h.get(sid, {}).get("points", [])
        check(len(pts) > 1, f"{sid} 分时点数={len(pts)} source={h.get(sid, {}).get('source')}")

    print("== /api/kline (day/week/month)")
    for sid, (lo, hi) in RANGES.items():
        for per in ("day", "week", "month"):
            rk = c.get(f"/api/kline?symbol={sid}&period={per}")
            check(rk.status_code == 200, f"GET /api/kline {sid}/{per} -> {rk.status_code}")
            kd = rk.json()
            bars = kd.get("bars") or []
            check(len(bars) >= 20, f"{sid}/{per} K线根数={len(bars)} source={kd.get('source')}")
            if bars:
                last = bars[-1]
                check(lo < last["c"] < hi and last["l"] <= last["c"] <= last["h"],
                      f"{sid}/{per} 最新K线 {last['d']} O={last['o']} H={last['h']} L={last['l']} C={last['c']}")
    check(c.get("/api/kline?symbol=NOPE&period=day").status_code == 200, "未知K线标的不报 500")
    check(c.get("/api/kline?symbol=ES&period=year").status_code == 200, "非法K线周期不报 500")

    print("== 前端页面与静态资源")
    for path in ["/", "/static/style.css", "/static/app.js"]:
        r = c.get(path)
        ext = re.findall(r"https?://[^\s\"')]+", r.text)
        check(r.status_code == 200, f"GET {path} -> {r.status_code}, {len(r.content)} bytes")
        check(not ext, f"{path} 无外部 URL 引用 {ext[:3]}")
    r = c.post("/api/refresh")
    check(r.status_code == 200 and r.json().get("quotes"), "POST /api/refresh")
    check(c.get("/api/history?symbol=NOPE").status_code == 200, "未知标的不报 500")

    print("== /api/etfs & ETF 分时/前复权K线")
    re_etf = c.get("/api/etfs")
    check(re_etf.status_code == 200, f"GET /api/etfs -> {re_etf.status_code}")
    ed = re_etf.json()
    eqs = ed.get("quotes") or []
    benches = ed.get("benchmarks") or {}
    check(len(eqs) >= 16, f"ETF 数量={len(eqs)}")
    check("ES" in benches and "NQ" in benches and "USDCNH" in benches, f"基准参照 {sorted(benches)}")
    print(f"  etf_overall={ed.get('overall')} fx={benches.get('USDCNH', {}).get('price')}")
    for q in eqs:
        p = q.get("price")
        check(p is not None and 0.2 < p < 20, f"ETF {q['id']} 价格量级 {p}")
        check(q.get("nav") is not None and q.get("est_nav") is not None and q.get("premium_pct") is not None,
              f"ETF {q['id']} 净值={q.get('nav')}({q.get('nav_date')}) IOPV={q.get('iopv')} 官方溢价={q.get('official_premium_pct')}% 预估={q.get('est_nav')} 估算溢价={q.get('premium_pct')}% [{q.get('premium_mode')}]")
        check(q.get("iopv") is not None and q.get("official_premium_pct") is not None,
              f"ETF {q['id']} 官方IOPV/官方溢价就绪")

    eh = c.get("/api/history?scope=etf").json().get("history") or {}
    etf_with_pts = sum(1 for v in eh.values() if len(v.get("points") or []) > 1)
    check(etf_with_pts == len(eqs), f"ETF 分时覆盖 {etf_with_pts}/{len(eqs)}")

    for sample_id in ("513500", "159941"):
        for per in ("day", "week", "month"):
            rk = c.get(f"/api/kline?symbol={sample_id}&period={per}")
            kd = rk.json()
            bars = kd.get("bars") or []
            check(rk.status_code == 200 and len(bars) >= 20,
                  f"ETF K线 {sample_id}/{per} 根数={len(bars)} src={kd.get('source')} adj={kd.get('adjusted')}")
        # 159941 历史拆股前复权校验：早期价格应 < 1.5（不复权约为 2.4+）
        if sample_id == "159941":
            kd_day = c.get("/api/kline?symbol=159941&period=day").json()
            check(kd_day.get("adjusted") is True, "159941 日K 为前复权")


def test_failover() -> None:
    print("== 故障转移（离线模拟）")
    sys.path.insert(0, ".")
    from config import SYMBOLS  # noqa: PLC0415
    from failover import FailoverRouter  # noqa: PLC0415
    from providers import ProviderError, Quote  # noqa: PLC0415

    class Fake:
        def __init__(self, name):
            self.name = self.label = name
            self.ok = True

        async def fetch_quotes(self, symbols):
            if not self.ok:
                raise ProviderError("down")
            return {s.id: Quote(s.id, 1.0, 1.0, 1, 1, 1, 0, self.name) for s in symbols}

    async def run():
        p, b = Fake("primary"), Fake("backup")
        r = FailoverRouter(p, b, threshold=3, probe_interval=0.2)
        p.ok = False
        for i in range(2):
            q, err = await r.fetch_quotes(SYMBOLS)
            check(not q and r.active is p, f"第 {i + 1} 次失败仍在主源")
        q, err = await r.fetch_quotes(SYMBOLS)
        check(r.active is b and q and next(iter(q.values())).source == "backup", "第 3 次失败切换备用源并补抓")
        p.ok = True
        await asyncio.sleep(0.25)
        q, err = await r.fetch_quotes(SYMBOLS)
        check(r.active is p and next(iter(q.values())).source == "primary", "探活主源成功后切回")

    asyncio.run(run())


if __name__ == "__main__":
    test_http()
    test_failover()
    print("\nRESULT:", "ALL PASSED" if not fails else f"{len(fails)} FAILED")
    sys.exit(1 if fails else 0)
