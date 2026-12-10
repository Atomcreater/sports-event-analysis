"""Локальный кеш предматчевых расчётов, переживающий перезапуск бота."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import RLock


class AnalysisCache:
    def __init__(self, path):
        self.path = Path(path)
        self.locks = [RLock() for _ in range(64)]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS forecasts (
                    key TEXT PRIMARY KEY, expires REAL NOT NULL, payload TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS epl_outcome_snapshots (
                    fixture TEXT PRIMARY KEY, captured_at REAL NOT NULL, payload TEXT NOT NULL
                )
            """)
            db.execute("DELETE FROM forecasts WHERE expires <= ?", (time.time(),))

    def save_epl_outcomes(self, game, captured_at, payload):
        if captured_at >= game.start.timestamp():
            return
        fixture = f"{game.id}/{int(game.start.timestamp())}"
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("""
                INSERT INTO epl_outcome_snapshots VALUES (?, ?, ?)
                ON CONFLICT(fixture) DO UPDATE SET captured_at=excluded.captured_at,
                    payload=excluded.payload
                WHERE excluded.captured_at < epl_outcome_snapshots.captured_at
            """, (fixture, captured_at, json.dumps(payload)))

    def get(self, game, kind, compute=None, *, ttl=0):
        fixture = f"{game.league}/{game.id}/{game.start.isoformat()}"
        key = f"1/{kind}/{fixture}"
        with self.locks[hash(fixture) % len(self.locks)]:
            with closing(sqlite3.connect(self.path, timeout=15)) as db:
                row = db.execute("SELECT payload FROM forecasts WHERE key=? AND expires>?",
                                 (key, time.time())).fetchone()
                if row:
                    return json.loads(row[0])
                if compute is None:
                    return None
                value = compute()
                lifetime = ttl(value) if callable(ttl) else ttl
                if value is not None and lifetime > 0:
                    now = time.time()
                    with db:
                        db.execute("DELETE FROM forecasts WHERE expires <= ?", (now,))
                        db.execute("INSERT OR REPLACE INTO forecasts VALUES (?, ?, ?)",
                                   (key, min(now + lifetime, game.start.timestamp()), json.dumps(value)))
                return value
