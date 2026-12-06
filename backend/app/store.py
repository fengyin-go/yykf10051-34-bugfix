"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        self.tx_active = ContextVar("workbench_cross_module_tx", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _upsert(db, module: str, records: list[dict[str, Any]]) -> None:
        db.execute(
            "INSERT INTO modules(name, records) VALUES (?,?) "
            "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
            (module, json.dumps(records, ensure_ascii=False)),
        )

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                self._upsert(db, module, records)
            finally:
                self.active.reset(token)

    @contextmanager
    def transaction(self):
        """跨模块原子事务：同一连接持有写锁，缓存各模块行列表，提交时统一落库。

        领域层在一个事务内可同时修改 accept / repair / closure_batch 等模块，
        任一环节失败整体回滚，避免“两笔都已受理但部分生效”。
        """
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cache: dict[str, list[dict[str, Any]]] = {}
            token = self.tx_active.set((db, cache))
            try:
                yield cache
                for module, records in cache.items():
                    self._upsert(db, module, records)
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self.tx_active.reset(token)
        finally:
            db.close()

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        tx = self.tx_active.get()
        if tx is not None:
            db, cache = tx
            if module not in cache:
                cache[module] = self.read(db, module)
            return cache[module]
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
