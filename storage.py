"""本地 SQLite 采样存储：每次有效报价写入 (symbol, ts, price)，用于分时降级与刷新不丢轨迹。"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path


class TickStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS ticks ("
                " symbol TEXT NOT NULL, ts INTEGER NOT NULL, price REAL NOT NULL,"
                " PRIMARY KEY (symbol, ts)) WITHOUT ROWID")
            self._conn.commit()

    def insert_many(self, rows: list[tuple[str, int, float]]) -> None:
        if not rows:
            return
        with self._lock:
            # 同一秒重复报价以最新价格覆盖
            self._conn.executemany("INSERT OR REPLACE INTO ticks(symbol, ts, price) VALUES (?,?,?)", rows)
            self._conn.commit()

    def query(self, symbol: str, since: float) -> list[tuple[float, float]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, price FROM ticks WHERE symbol=? AND ts>=? ORDER BY ts", (symbol, int(since)))
            return [(float(t), float(p)) for t, p in cur.fetchall()]

    def last_ts(self, symbol: str) -> float | None:
        with self._lock:
            row = self._conn.execute("SELECT MAX(ts) FROM ticks WHERE symbol=?", (symbol,)).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM ticks").fetchone()[0])

    def purge(self, older_than: float) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM ticks WHERE ts<?", (int(older_than),))
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()
