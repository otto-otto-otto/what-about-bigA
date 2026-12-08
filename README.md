# 行情实时监控看板（外盘期货 + A 股美股 ETF）

本地运行的极简双面盯盘看板：
- **第一面（外盘期货）**：监控 4 个标的——**标普500期货 (ES)**、**纳指100期货 (NQ)**、**伦敦金现货 (XAUUSD)**、**布伦特原油期货 (Brent)**。
- **第二面（美股 ETF）**：列出全市场 A 股纯追踪**标普500**（4 只）与**纳指100**（12 只）的场内 ETF，每支占一行，具备与外盘期货同规格的实时报价、涨跌、高低昨收、行内迷你分时、点击前复权日/周/月 K 线，并额外提供基于 ES/NQ 实时期货与离岸人民币（USD/CNH）推算的**预估净值**与**估算溢价%**。

只用 Python（FastAPI + uvicorn + httpx + SQLite）。前端是原生 HTML/CSS/JS，没有任何外部 CDN，也不需要构建步骤。

## 启动

```powershell
pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

也可以直接双击 `start.bat`，然后在浏览器打开 <http://127.0.0.1:8000>。

| 文件 | 用途 |
| --- | --- |
| `probe_sources.py` | 数据源探针。运行 `python probe_sources.py`（或 `python probe_sources.py --etf` 专项核查新上市标普/纳指 ETF） |
| `smoke_test.py` | 冒烟测试，需先启动服务：`python smoke_test.py` |

## 探针结论（2026-12-07 实测）

| 标的 | 新浪（主源） | 东方财富（备用源） | 实测价格 |
| --- | --- | --- | --- |
| 标普500期货 | `hf_ES` | `103.ES00Y` | ≈7290 |
| 纳指100期货 | `hf_NQ` | `103.NQ00Y` | ≈26750 |
| 伦敦金现货 | `hf_XAU`（伦敦金，不是 `hf_GC` 纽约金） | `122.XAU` | ≈3760 |
| 布伦特原油 | `hf_OIL`（不是 `hf_CL` WTI） | `112.B00Y` | ≈91.7 |

两个源的最新价偏差都在 0.04% 以内。

**新浪实时接口** `hq.sinajs.cn/list=hf_XX`
- 返回 GBK 编码，请求时必须带 `Referer: https://finance.sina.com.cn/`，否则返回 403。
- 字段：`[0]`最新、`[4]`最高、`[5]`最低、`[6]`时间(北京时间)、`[7]`昨结/昨收、`[8]`开盘、`[12]`日期。

**新浪分时 / K线接口** `GlobalFuturesService.getGlobalFuturesMinLine` / `getGlobalFuturesDailyKLine`
- 分时返回北京时间 07:00 起的当日 1 分钟线；日 K 覆盖近 8–20 年，后端由日 K 聚合生成周 K / 月 K 并与实时报价合并，5 分钟内存缓存。

**东方财富快照接口** `ulist.np`（`fltt=2`，一次请求取 4 个标的）
- 字段：`f2`最新、`f15`高、`f16`低、`f17`开、`f18`昨收、`f124`时间戳。
- 期货的 `f18` 是昨收，不是昨结，所以昨结改从分时接口的 `preSettlement` 取。
- 布伦特约有 10 分钟延迟。
- 短时间内请求过多会被直接断开连接，所以用批量接口，并对连接错误最多重试 2 次。

**东方财富分时 / K线接口** `trends2/get?ndays=1` / `kline/get?klt=101|102|103`
- 均可用，作为主源不可用时的备用源。

## 架构

```
providers/sina.py, eastmoney.py   数据源适配层（统一 Quote / Intraday 结构）
failover.py                       主源连续失败 3 次切到备用源；备用期间每 60s 探活主源，恢复后切回
market.py                         后台统一轮询 + 内存缓存 + 状态判定 + 分时合并
storage.py                        SQLite 采样（data/ticks.db，保留 48h，每 10 分钟清理一次）
app.py                            /api/quotes  /api/history  /api/kline  /api/refresh  /api/health + 静态页
static/                           index.html + style.css + app.js（原生 SVG 分时 + 原生 Canvas 日/周/月K弹窗）
```

- **统一轮询**：上游只由后端访问，默认每 5 秒一次，前端只读本地缓存，多开标签页也不会增加上游请求。前端选 3s/5s/10s 时，后端按所有活跃标签页中最小的间隔调整（限定在 3–10 秒之间）。
- **分时曲线**：上游 1 分钟线每 60 秒刷新一次，再和 SQLite 中更新的实时采样点按分钟合并去重。上游分时不可用时，改用 SQLite 中当前交易日（北京时间 06:00 起）的累积采样，刷新浏览器也不会丢掉已有轨迹。
- **状态字段** `status`：
  - `live`：正常实时
  - `stale`：最近一次抓取失败，或超过 15 秒没有成功更新
  - `closed`：抓取成功，但报价时间超过 15 分钟没有变化（休市）
  - `error`：超过 60 秒没有成功抓取，或者从未拿到过数据

  无论哪种状态，接口都会保留最近一次有效报价，并给出 `last_update`（北京时间）。接口出现异常时也返回 200 和 error 状态，不会返回 500。

## 可选环境变量

`POLL_INTERVAL`(5)、`PRIMARY_SOURCE`(sina|eastmoney)、`HISTORY_REFRESH`(60)、`FAIL_THRESHOLD`(3)、
`PRIMARY_PROBE_INTERVAL`(60)、`CLOSED_AFTER`(900)、`RETENTION_HOURS`(48)、`DB_PATH`、`REQUEST_TIMEOUT`(6)。

## 免责声明

本项目仅供个人学习、技术研究与本地自用，不构成任何投资建议或交易依据。行情与净值数据来自第三方公开接口，可能存在延迟、偏差或中断风险；请合理控制轮询频率，切勿用于高频抓取或任何商业用途。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
