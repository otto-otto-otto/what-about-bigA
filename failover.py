"""主源 + 备用源自动故障转移。

规则:
  - 主源连续失败 FAIL_THRESHOLD 次 -> 切换到备用源（同一轮立即用备用源补抓）
  - 备用期间每 PRIMARY_PROBE_INTERVAL 秒探活主源一次，成功即切回
  - 备用源也失败时，立即尝试一次主源
  - 单个标的在活跃源中缺失时，尝试用另一个源补齐该标的
"""
from __future__ import annotations

import logging
import time

from config import Symbol
from providers import Intraday, KlineData, NavInfo, Provider, ProviderError, Quote

log = logging.getLogger("failover")


class FailoverRouter:
    def __init__(self, primary: Provider, backup: Provider, threshold: int, probe_interval: float):
        self.primary = primary
        self.backup = backup
        self.threshold = threshold
        self.probe_interval = probe_interval
        self.active: Provider = primary
        self.failures = 0
        self._last_probe = 0.0
        self.switched_at: float | None = None

    @property
    def on_backup(self) -> bool:
        return self.active is self.backup

    def _switch(self, to: Provider, reason: str) -> None:
        if to is self.active:
            return
        log.warning("数据源切换: %s -> %s (%s)", self.active.name, to.name, reason)
        self.active = to
        self.switched_at = time.time()
        self._last_probe = time.monotonic()
        if to is self.primary:
            self.failures = 0

    async def _try(self, prov: Provider, symbols: list[Symbol]) -> dict[str, Quote]:
        return await prov.fetch_quotes(symbols)

    async def fetch_quotes(self, symbols: list[Symbol]) -> tuple[dict[str, Quote], str | None]:
        """返回 (quotes, 错误描述)。永不抛异常。"""
        # 1) 备用期间定期探活主源
        if self.on_backup and time.monotonic() - self._last_probe >= self.probe_interval:
            self._last_probe = time.monotonic()
            try:
                q = await self._try(self.primary, symbols)
                self._switch(self.primary, "主源探活成功")
                return await self._fill_missing(q, symbols), None
            except Exception as e:  # noqa: BLE001
                log.info("主源探活失败: %s", e)

        prov = self.active
        try:
            q = await self._try(prov, symbols)
            if prov is self.primary:
                self.failures = 0
            return await self._fill_missing(q, symbols), None
        except Exception as e:  # noqa: BLE001
            err = f"{prov.label}: {e}"
            log.warning("抓取失败 %s", err)

        if prov is self.primary:
            self.failures += 1
            if self.failures < self.threshold:
                return {}, f"{err}（连续失败 {self.failures}/{self.threshold}）"
            self._switch(self.backup, f"主源连续失败 {self.failures} 次")
            try:
                return await self._fill_missing(await self._try(self.backup, symbols), symbols), None
            except Exception as e2:  # noqa: BLE001
                return {}, f"{err}; {self.backup.label}: {e2}"

        # 备用源失败 -> 立刻试主源
        try:
            q = await self._try(self.primary, symbols)
            self._switch(self.primary, "备用源失败，主源可用")
            return await self._fill_missing(q, symbols), None
        except Exception as e3:  # noqa: BLE001
            return {}, f"{err}; {self.primary.label}: {e3}"

    async def _fill_missing(self, q: dict[str, Quote], symbols: list[Symbol]) -> dict[str, Quote]:
        missing = [s for s in symbols if s.id not in q]
        if not missing:
            return q
        other = self.backup if self.active is self.primary else self.primary
        try:
            q.update(await other.fetch_quotes(missing))
        except Exception as e:  # noqa: BLE001
            log.info("补齐缺失标的失败 %s: %s", [s.id for s in missing], e)
        return q

    async def fetch_intraday(self, symbol: Symbol, trade_date: str | None = None) -> Intraday:
        """活跃源优先，失败再试另一个源；都失败抛 ProviderError。"""
        order = [self.active, self.backup if self.active is self.primary else self.primary]
        errors = []
        for prov in order:
            try:
                return await prov.fetch_intraday(symbol, trade_date=trade_date)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{prov.label}: {e}")
        raise ProviderError("; ".join(errors))

    async def fetch_kline(self, symbol: Symbol, period: str) -> KlineData:
        """需要前复权（A 股 ETF）时优先东财（原生前复权），否则活跃源优先。"""
        other = self.backup if self.active is self.primary else self.primary
        order = [self.active, other]
        if symbol.qfq:
            em = next((p for p in order if p.name == "eastmoney"), None)
            if em is not None:
                order = [em] + [p for p in order if p is not em]
        errors = []
        for prov in order:
            try:
                return await prov.fetch_kline(symbol, period)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{prov.label}: {e}")
        raise ProviderError("; ".join(errors))

    async def fetch_navs(self, symbols: list[Symbol]) -> tuple[dict[str, NavInfo], str | None]:
        """批量抓取官方净值：活跃源优先，缺失部分由另一源补齐。"""
        other = self.backup if self.active is self.primary else self.primary
        out: dict[str, NavInfo] = {}
        errors: list[str] = []
        for prov in (self.active, other):
            missing = [s for s in symbols if s.id not in out]
            if not missing:
                break
            try:
                out.update(await prov.fetch_navs(missing))
            except Exception as e:  # noqa: BLE001
                errors.append(f"{prov.label}: {e}")
        return out, ("; ".join(errors) if errors and not out else None)

    async def fetch_iopvs(self, symbols: list[Symbol]) -> dict[str, float]:
        """批量抓取 ETF 实时参考净值（IOPV）：优先支持该能力的源。"""
        other = self.backup if self.active is self.primary else self.primary
        for prov in (self.active, other):
            try:
                res = await prov.fetch_iopvs(symbols)
                if res:
                    return res
            except Exception as e:  # noqa: BLE001
                log.debug("IOPV 获取跳过 %s: %s", prov.name, e)
        return {}
