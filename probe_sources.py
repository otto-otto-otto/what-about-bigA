"""
probe_sources.py —— 外盘行情数据源探针（独立脚本，正式代码基于本脚本实测结果编写）

用法:  python probe_sources.py
探测内容:
  1. 新浪财经外盘实时接口 hq.sinajs.cn (hf_ 前缀), 需要 Referer 头
  2. 新浪外盘分时接口 (若干候选)
  3. 东方财富 搜索接口 -> 找真实 secid
  4. 东方财富 push2 实时快照 / push2his 分时 trends2
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import httpx

BJ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn/", "User-Agent": UA}
EM_HEADERS = {"Referer": "https://quote.eastmoney.com/", "User-Agent": UA}

client = httpx.Client(timeout=8.0, follow_redirects=True)


def hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def short(s: str, n: int = 300) -> str:
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[:n] + f" ...(+{len(s) - n} chars)"


# ---------------------------------------------------------------------------
# 1. 新浪实时
# ---------------------------------------------------------------------------
SINA_CANDIDATES = ["hf_ES", "hf_NQ", "hf_XAU", "hf_GC", "hf_OIL", "hf_CL"]


def probe_sina_realtime() -> dict:
    hr("[1] 新浪 hq.sinajs.cn 实时报价 (Referer: finance.sina.com.cn)")
    url = "https://hq.sinajs.cn/list=" + ",".join(SINA_CANDIDATES)
    out = {}
    try:
        r = client.get(url, headers=SINA_HEADERS)
        text = r.content.decode("gbk", errors="replace")
        print(f"HTTP {r.status_code}, {len(text)} chars")
        for m in re.finditer(r'var hq_str_(\w+)="([^"]*)";', text):
            code, body = m.group(1), m.group(2)
            fields = body.split(",")
            out[code] = fields
            print(f"\n  {code}: {len(fields)} fields")
            for i, f in enumerate(fields):
                print(f"    [{i:2d}] {f}")
    except Exception as e:  # noqa: BLE001
        print("  FAILED:", repr(e))
    # 无 Referer 对照
    try:
        r2 = client.get("https://hq.sinajs.cn/list=hf_ES", headers={"User-Agent": UA})
        print(f"\n  对照: 不带 Referer -> HTTP {r2.status_code}: {short(r2.text, 120)}")
    except Exception as e:  # noqa: BLE001
        print("  对照请求失败:", repr(e))
    return out


# ---------------------------------------------------------------------------
# 2. 新浪分时
# ---------------------------------------------------------------------------
def probe_sina_minute() -> None:
    hr("[2] 新浪外盘分时候选接口")
    cands = {
        "GlobalFuturesService.getGlobalFuturesMinLine":
            "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t1hf_{s}=/"
            "GlobalFuturesService.getGlobalFuturesMinLine?symbol={s}",
        "gu.sina.cn GlobalService.getMink(type=1)":
            "https://gu.sina.cn/ft/api/jsonp.php/var%20_{s}=/GlobalService.getMink?symbol={s}&type=1",
        "GlobalFuturesService.getGlobalFuturesDailyKLine(对照)":
            "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{s}=/"
            "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={s}",
    }
    for sym in ["ES", "NQ", "XAU", "OIL"]:
        for name, tpl in list(cands.items())[:2]:
            url = tpl.format(s=sym)
            try:
                r = client.get(url, headers=SINA_HEADERS)
                t = r.text
                print(f"\n  [{sym}] {name}: HTTP {r.status_code}, {len(t)} chars")
                print("    head:", short(t, 260))
                print("    tail:", short(t[-200:], 200))
            except Exception as e:  # noqa: BLE001
                print(f"\n  [{sym}] {name}: FAILED {e!r}")


# ---------------------------------------------------------------------------
# 3. 东方财富搜索 -> secid
# ---------------------------------------------------------------------------
def probe_em_search() -> None:
    hr("[3] 东方财富 searchapi 查找 secid")
    for kw in ["ES00Y", "NQ00Y", "XAU", "伦敦金", "B00Y", "布伦特"]:
        url = ("https://searchapi.eastmoney.com/api/suggest/get?input={}&type=14"
               "&token=D43BF722C8E33BDC906FB84D85E326E8&count=6").format(kw)
        try:
            r = client.get(url, headers=EM_HEADERS)
            data = r.json()
            items = (data.get("QuotationCodeTable") or {}).get("Data") or []
            print(f"\n  '{kw}': {len(items)} hits")
            for it in items[:6]:
                print(f"    QuoteID={it.get('QuoteID'):<16} Code={it.get('Code'):<10} "
                      f"Name={it.get('Name')} Type={it.get('SecurityTypeName')}")
        except Exception as e:  # noqa: BLE001
            print(f"  '{kw}': FAILED {e!r}")


# ---------------------------------------------------------------------------
# 4. 东方财富快照 + 分时
# ---------------------------------------------------------------------------
EM_SECIDS = ["103.ES00Y", "103.NQ00Y", "122.XAU", "112.B00Y"]
EM_FIELDS = "f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f86,f152,f169,f170,f171,f292"


def probe_em_quote() -> None:
    hr("[4] 东方财富 push2 实时快照 stock/get")
    for secid in EM_SECIDS:
        url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields={EM_FIELDS}"
        try:
            r = client.get(url, headers=EM_HEADERS)
            d = r.json().get("data")
            print(f"\n  {secid}: HTTP {r.status_code}")
            print("    data:", json.dumps(d, ensure_ascii=False))
            if d and d.get("f86"):
                print("    f86 ->", datetime.fromtimestamp(d["f86"], BJ).isoformat())
        except Exception as e:  # noqa: BLE001
            print(f"  {secid}: FAILED {e!r}")


def probe_em_trends() -> None:
    hr("[5] 东方财富 push2his 分时 trends2 (ndays=1)")
    for host in ["push2his.eastmoney.com", "push2.eastmoney.com"]:
        for secid in EM_SECIDS:
            url = (f"https://{host}/api/qt/stock/trends2/get?secid={secid}"
                   "&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13"
                   "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=1&iscr=0")
            try:
                r = client.get(url, headers=EM_HEADERS)
                d = r.json().get("data") or {}
                trends = d.get("trends") or []
                meta = {k: v for k, v in d.items() if k != "trends"}
                print(f"\n  {host} {secid}: HTTP {r.status_code}, {len(trends)} points")
                print("    meta:", short(json.dumps(meta, ensure_ascii=False), 400))
                if trends:
                    print("    first:", trends[0])
                    print("    last :", trends[-1])
            except Exception as e:  # noqa: BLE001
                print(f"  {host} {secid}: FAILED {e!r}")


def probe_em_settle_fields() -> dict:
    hr("[6] 东方财富 期货昨结候选字段 f18 / f28 / f60 对照")
    out = {}
    for secid in EM_SECIDS:
        url = (f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}"
               "&fields=f43,f18,f28,f60,f59,f86")
        try:
            d = client.get(url, headers=EM_HEADERS).json().get("data") or {}
            out[secid] = d
            print(f"  {secid}: {json.dumps(d, ensure_ascii=False)}")
        except Exception as e:  # noqa: BLE001
            print(f"  {secid}: FAILED {e!r}")
    return out


def summary(sina: dict, em: dict) -> None:
    hr("[7] 验证结论: 新浪 vs 东财 最新价交叉比对")
    pairs = [("标普500期货", "hf_ES", "103.ES00Y"), ("纳指100期货", "hf_NQ", "103.NQ00Y"),
             ("伦敦金现货", "hf_XAU", "122.XAU"), ("布伦特原油", "hf_OIL", "112.B00Y")]
    print(f"  {'标的':<10}{'新浪代码':<10}{'新浪最新':>12}{'新浪昨结':>12}  "
          f"{'东财secid':<12}{'东财最新':>12}{'偏差%':>8}  东财时间")
    for name, sc, ec in pairs:
        sf = sina.get(sc) or []
        s_last = float(sf[0]) if sf and sf[0] else float("nan")
        s_prev = float(sf[7]) if len(sf) > 7 and sf[7] else float("nan")
        d = em.get(ec) or {}
        dec = d.get("f59", 2) or 2
        e_last = d["f43"] / 10 ** dec if isinstance(d.get("f43"), (int, float)) else float("nan")
        dev = (s_last - e_last) / e_last * 100 if e_last == e_last and e_last else float("nan")
        ts = datetime.fromtimestamp(d["f86"], BJ).strftime("%H:%M:%S") if d.get("f86") else "-"
        print(f"  {name:<10}{sc:<12}{s_last:>12.3f}{s_prev:>12.3f}  {ec:<14}{e_last:>12.2f}"
              f"{dev:>8.3f}  {ts}")


def probe_em_ulist() -> None:
    hr("[6b] 东方财富 ulist.np 批量快照（一次请求 4 个标的，降低风控概率）")
    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
           "&fields=f1,f2,f3,f4,f12,f13,f14,f15,f16,f17,f18,f124,f152&secids=" + ",".join(EM_SECIDS))
    for attempt in range(3):
        try:
            r = client.get(url, headers=EM_HEADERS)
            diff = ((r.json().get("data") or {}).get("diff")) or []
            print(f"  HTTP {r.status_code}, {len(diff)} items")
            for it in diff:
                print("   ", json.dumps(it, ensure_ascii=False),
                      "f124->", datetime.fromtimestamp(it.get("f124") or 0, BJ).strftime("%H:%M:%S"))
            return
        except Exception as e:  # noqa: BLE001
            print(f"  attempt {attempt + 1} FAILED {e!r}")
            time.sleep(1.5)


def probe_em_hosts() -> None:
    hr("[6c] 东方财富 ulist.np 多主机稳定性对比（每个主机 4 次，间隔 1s）")
    qs = ("/api/qt/ulist.np/get?fltt=2&invt=2&fields=f2,f12,f13,f124&secids=" + ",".join(EM_SECIDS))
    for host in ["push2.eastmoney.com", "push2his.eastmoney.com", "82.push2.eastmoney.com",
                 "push2delay.eastmoney.com"]:
        res = []
        for _ in range(4):
            try:
                r = client.get(f"https://{host}{qs}", headers=EM_HEADERS)
                n = len(((r.json().get("data") or {}).get("diff")) or [])
                res.append(f"{r.status_code}/{n}")
            except Exception as e:  # noqa: BLE001
                res.append(type(e).__name__)
            time.sleep(1)
        print(f"  {host:<28} {res}")


def probe_etf_catalog() -> None:
    hr("[8] A 股标普500 / 纳指100 场内 ETF 清单扫描与新上市排查")
    import config  # noqa: PLC0415

    configured = {s.id for s in config.ETF_SYMBOLS}
    all_etfs = []
    pn = 1
    while True:
        params = {
            "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2, "fid": "f12",
            "fs": "b:MK0021,b:MK0022,b:MK0023,b:MK0024",
            "fields": "f2,f12,f13,f14",
        }
        diff = []
        total = 0
        for attempt in range(3):
            try:
                r = client.get("https://push2.eastmoney.com/api/qt/clist/get", headers=EM_HEADERS, params=params)
                d = r.json().get("data") or {}
                diff = d.get("diff") or []
                total = d.get("total") or 0
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5 * (attempt + 1))
        if not diff:
            break
        all_etfs.extend(diff)
        if len(all_etfs) >= total or len(diff) < 100:
            break
        pn += 1
        time.sleep(0.15)

    print(f"  全市场场内 ETF 扫描数: {len(all_etfs)}，已配置纯指数 ETF: {len(configured)} 只")
    exclude_kw = ("生物", "科技", "油气", "消费", "红利", "信息", "医疗", "精选", "等权", "低波", "质量")
    potential_new = []
    for it in all_etfs:
        code = str(it.get("f12") or "")
        name = str(it.get("f14") or "")
        if any(k in name for k in ("标普", "纳指", "纳斯达克")):
            tag = "已收录" if code in configured else ("排除行业/主题" if any(x in name for x in exclude_kw) else "★ 疑似新上市/未收录")
            print(f"  {it.get('f13')}.{code}  {name:<18}  px={it.get('f2')}  [{tag}]")
            if tag.startswith("★"):
                potential_new.append((code, name))
    if potential_new:
        print(f"\n  [提示] 发现 {len(potential_new)} 只疑似未收录的标普500/纳指100 ETF，请核实后补充至 config.ETF_SYMBOLS: {potential_new}")
    else:
        print("\n  [OK] 未发现遗漏或新上市的纯标普500/纳指100 场内 ETF。")

    # 校验已配置 ETF 的新浪行情与批量净值
    q_url = "https://hq.sinajs.cn/list=" + ",".join(s.sina_code for s in config.ETF_SYMBOLS)
    n_url = "https://hq.sinajs.cn/list=" + ",".join(f"f_{s.nav_code}" for s in config.ETF_SYMBOLS)
    rq = client.get(q_url, headers=SINA_HEADERS).content.decode("gbk", errors="replace")
    rn = client.get(n_url, headers=SINA_HEADERS).content.decode("gbk", errors="replace")
    q_cnt = len(re.findall(r'var hq_str_\w+="[^"]+";', rq))
    n_cnt = len(re.findall(r'var hq_str_f_\w+="[^"]+";', rn))
    print(f"  新浪批量校验: ETF 行情 {q_cnt}/{len(config.ETF_SYMBOLS)}, 基金净值 {n_cnt}/{len(config.ETF_SYMBOLS)}")


def main() -> int:
    print("probe time (Beijing):", datetime.now(BJ).isoformat(timespec="seconds"))
    t0 = time.time()
    if "--etf" in sys.argv:
        probe_etf_catalog()
    else:
        sina = probe_sina_realtime()
        probe_sina_minute()
        probe_em_search()
        probe_em_quote()
        probe_em_trends()
        em = probe_em_settle_fields()
        probe_em_ulist()
        probe_em_hosts()
        summary(sina, em)
        probe_etf_catalog()
    print(f"\nprobe done in {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
