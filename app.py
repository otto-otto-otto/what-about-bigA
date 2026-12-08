"""外盘行情实时监控看板 —— FastAPI 入口。

启动:  python -m uvicorn app:app --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import config
from failover import FailoverRouter
from market import MarketService, bj_str
from providers import EastmoneyProvider, SinaProvider
from storage import TickStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("app")
logging.getLogger("httpx").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = httpx.AsyncClient(timeout=config.REQUEST_TIMEOUT, follow_redirects=True,
                               limits=httpx.Limits(max_connections=20, max_keepalive_connections=10))
    store = TickStore(config.DB_PATH)
    providers = {"sina": SinaProvider(client), "eastmoney": EastmoneyProvider(client)}
    primary = providers.get(config.PRIMARY_SOURCE, providers["sina"])
    backup = next(p for p in providers.values() if p is not primary)
    router = FailoverRouter(primary, backup, config.FAIL_THRESHOLD, config.PRIMARY_PROBE_INTERVAL)
    service = MarketService(router, store)
    app.state.service = service
    log.info("主源=%s 备用源=%s 轮询=%.0fs DB=%s", primary.name, backup.name,
             config.POLL_INTERVAL, config.DB_PATH)
    await service.start()
    try:
        yield
    finally:
        await service.stop()
        await client.aclose()
        store.close()


# 关闭 /docs /redoc：其默认资源来自境外 CDN
app = FastAPI(title="外盘行情监控看板", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _fallback(msg: str) -> JSONResponse:
    """任何内部异常都以 200 + error 状态返回，前端据此展示「连接异常」而不是崩溃。"""
    now = time.time()
    return JSONResponse({"overall": "error", "error": msg, "server_time": bj_str(now),
                         "server_ts": int(now * 1000), "quotes": []})


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):  # noqa: ARG001
    log.exception("未处理异常: %s", request.url.path)
    return _fallback(f"服务内部异常: {type(exc).__name__}")


@app.get("/api/quotes")
async def api_quotes(request: Request, interval: float | None = None, cid: str | None = None):
    svc: MarketService = request.app.state.service
    try:
        svc.register_client(cid, interval)
        return svc.snapshot()
    except Exception as e:  # noqa: BLE001
        log.exception("snapshot 失败")
        return _fallback(str(e))


@app.get("/api/etfs")
async def api_etfs(request: Request, interval: float | None = None, cid: str | None = None):
    svc: MarketService = request.app.state.service
    try:
        svc.register_client(cid, interval)
        return svc.etf_snapshot()
    except Exception as e:  # noqa: BLE001
        log.exception("etf_snapshot 失败")
        return _fallback(str(e))


@app.post("/api/refresh")
async def api_refresh(request: Request, interval: float | None = None, cid: str | None = None, scope: str = "futures"):
    svc: MarketService = request.app.state.service
    try:
        svc.register_client(cid, interval)
        await svc.refresh_now()
        return svc.etf_snapshot() if scope == "etf" else svc.snapshot()
    except Exception as e:  # noqa: BLE001
        log.exception("refresh 失败")
        return _fallback(str(e))


@app.get("/api/history")
async def api_history(request: Request, symbol: str | None = None, scope: str = "futures"):
    svc: MarketService = request.app.state.service
    if symbol:
        ids = [symbol.upper()]
    elif scope == "etf":
        ids = [s.id for s in config.ETF_SYMBOLS]
    elif scope == "all":
        ids = [s.id for s in config.ALL_SYMBOLS]
    else:
        ids = [s.id for s in config.SYMBOLS]
    out = {}
    for sid in ids:
        if sid not in config.SYMBOL_MAP:
            out[sid] = {"id": sid, "error": "unknown symbol", "points": []}
            continue
        try:
            out[sid] = svc.history(sid)
        except Exception as e:  # noqa: BLE001
            log.exception("history 失败 %s", sid)
            out[sid] = {"id": sid, "error": str(e), "points": []}
    return {"server_ts": int(time.time() * 1000), "history": out}


@app.get("/api/kline")
async def api_kline(request: Request, symbol: str, period: str = "day"):
    svc: MarketService = request.app.state.service
    sid = symbol.upper()
    per = period.lower()
    if sid not in config.SYMBOL_MAP:
        return {"id": sid, "period": per, "error": "unknown symbol", "bars": []}
    if per not in config.KLINE_LIMITS:
        return {"id": sid, "period": per, "error": "invalid period", "bars": []}
    try:
        return await svc.kline(sid, per)
    except Exception as e:  # noqa: BLE001
        log.exception("kline 失败 %s/%s", sid, per)
        return {"id": sid, "period": per, "error": str(e), "bars": []}


@app.get("/api/health")
async def api_health(request: Request):
    svc: MarketService = request.app.state.service
    return {"ok": True, "uptime_s": int(time.time() - svc.started_at), "active_source": svc.router.active.name,
            "on_backup": svc.router.on_backup, "primary_failures": svc.router.failures,
            "poll_interval": svc.interval, "db_rows": svc.store.count()}


app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")


@app.get("/")
async def index():
    return FileResponse(config.STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})
