"""Atomic per-instance snapshots. A process lock prevents two workbenches driving one ledger."""

import json
import sqlite3
from pathlib import Path
from uuid import uuid4
from math import isfinite
from quant.trading.paper import account, stock
from quant.trading.model_catalog import ADAPTERS, PAPER, LIVE, mode_of
from quant.strategy.registry import get_strategy_spec


class Store:
    def __init__(self, root):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "instances.sqlite", timeout=1)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS instances(id TEXT PRIMARY KEY, config TEXT NOT NULL, state TEXT NOT NULL)"
        )

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS archived_instances AS SELECT * FROM instances WHERE 0"
        )

    def archive(self, i):
        with self.db:
            self.db.execute(
                "INSERT INTO archived_instances SELECT * FROM instances WHERE id=?",
                (i,),
            )
            self.db.execute("DELETE FROM instances WHERE id=?", (i,))

    def create(
        self,
        name,
        symbols,
        mode,
        capital,
        account_id,
        params,
        cap,
        strategy_id="S000006",
    ):
        mode = mode_of(mode)
        symbols = sorted(set(symbols))
        spec = get_strategy_spec(strategy_id)
        if (
            strategy_id not in ADAPTERS
            or spec is None
            or "paper" not in spec.supported_modes
        ):
            raise ValueError("策略尚未适配模型交易")
        params = spec.parameter_schema.validate(params)
        if (
            not name.strip()
            or not 1 <= len(symbols) <= 30
            or not all(stock(s) for s in symbols)
        ):
            raise ValueError("请输入名称和 1–30 个沪深主板股票代码，例如 600000.SH")
        if (
            (mode == PAPER and not (0 < capital <= 1e10 and 0 < cap <= 1e10))
            or not all(isfinite(float(x)) for x in params.values())
            or min(params["minimum_commission"], params["commission_rate"]) < 0
            or params["max_positions"] < 1
        ):
            raise ValueError("无效资金、费用或仓位上限")
        if mode == LIVE and not account_id.isdigit():
            raise ValueError("只读实例需要显式指定资金账号")
        i = uuid4().hex
        c = dict(
            id=i,
            name=name.strip(),
            symbols=symbols,
            mode=mode,
            account=account_id if mode == LIVE else "SIM-" + i[:6],
            params=params,
            strategy_id=strategy_id,
            cap=cap if mode == PAPER else None,
            version=f"{spec.strategy_id}/{spec.strategy_version}",
            initial=capital if mode == PAPER else None,
        )
        with self.db:
            self.db.execute(
                "INSERT INTO instances VALUES(?,?,?)",
                (
                    i,
                    json.dumps(c),
                    json.dumps(
                        account(capital, params)
                        if mode == PAPER
                        else dict(signals=[], log=[], checked="", orders=[], trades=[])
                    ),
                ),
            )
        return i

    def load(self):
        rows = {}
        for i, c, a in self.db.execute("SELECT * FROM instances ORDER BY rowid"):
            c = json.loads(c)
            c["mode"] = mode_of(c["mode"])
            c.setdefault("strategy_id", c["version"].split("/")[0])
            rows[i] = (c, json.loads(a))
        return rows

    def save(self, i, a):
        with self.db:
            self.db.execute(
                "UPDATE instances SET state=? WHERE id=?",
                (json.dumps(a, allow_nan=False), i),
            )
