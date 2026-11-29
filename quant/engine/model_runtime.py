"""Single-writer runtime. Only real callbacks advance orders; the wall clock drives sessions."""

from datetime import datetime
from copy import deepcopy
from time import monotonic
from uuid import uuid4
from quant.trading import paper as p
from quant.trading.model_catalog import PAPER, LIVE
from quant.trading.model_store import Store
from quant.gateway.model_market import Market


def act(config, a, symbol, q, now, previous, started):
    """Opening entries never catch up; unresolved exits may be retried on later sessions."""
    day = now.strftime("%Y%m%d")
    opening = now.replace(hour=9, minute=30, second=0, microsecond=0)
    if not p.fresh(q, now):
        return
    for sig in reversed(a["signals"]):
        if sig["symbol"] != symbol or sig["day"] > previous or sig.get("done"):
            continue
        side = sig["side"]
        key = f"{sig['day']}:{symbol}:{side}:{day}"
        if side == "买" and (
            sig["day"] != previous
            or started > opening
            or now.strftime("%H%M%S") >= "093100"
        ):
            sig.update(done=True, result="已过开盘执行窗口，不补单")
            continue
        if any(
            o["key"] == key or (o["symbol"] == symbol and o["state"] in p.OPEN_STATES)
            for o in a["orders"]
        ):
            return
        price = q["ask" if side == "买" else "bid"]
        if price <= 0:
            sig["result"] = "等待对手盘"
            return
        holdings = {s for s, v in a["positions"].items() if v["qty"]}
        if side == "卖":
            qty = p.sellable(a, symbol)
            if symbol not in holdings:
                sig.update(done=True, result="无策略持仓")
                continue
        else:
            slots = holdings | {
                o["symbol"]
                for o in a["orders"]
                if o["side"] == "买" and o["state"] in p.OPEN_STATES
            }
            if symbol in slots or len(slots) >= config["params"]["max_positions"]:
                sig["result"] = "已持有或持仓上限"
                return
            budget = min(
                a["cash"] - p.frozen(a),
                p.money(config["cap"]),
                p.money(config["initial"]) // config["params"]["max_positions"],
            )
            lo, hi = 0, max(0, budget // (100 * price))
            while lo < hi:
                mid = (lo + hi + 1) // 2
                gross = mid * 100 * price
                if gross + p.fee(a, side, gross) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            qty = lo * 100
        if qty <= 0:
            sig["result"] = "可用资金或可卖数量不足"
            return
        p.submit(a, key, symbol, side, qty, price, now, q)
        sig.update(done=side == "买", result="已生成限价委托")
        return


class Runtime:
    def __init__(self, root, market_factory=Market):
        self.store = Store(root)
        self.rows = self.store.load()
        self.factory = market_factory
        self.market = None
        self.active = {}
        self.status = {}
        self.snapshots = {}
        self.retry = {}
        self.market_retry = 0
        self.message = "尚未连接行情"
        self.now = lambda: datetime.now(p.CN)

    def command(self, cmd, *args):
        if cmd not in (
            "create",
            "start",
            "stop",
            "snapshot",
            "cancel",
            "end",
            "delete",
        ):
            raise ValueError("不支持此操作／实盘写入已锁定")
        if cmd == "create":
            i = self.store.create(*args)
            self.rows.update({i: self.store.load()[i]})
            return
        i = args[0]
        c, a = self.rows[i]
        if cmd == "delete":
            if not a.get("ended_at") or i in self.active:
                raise ValueError("请先结束实例再删除")
            self.store.archive(i)
            for cache in (self.rows, self.status, self.retry, self.snapshots):
                cache.pop(i, None)
            return
        if a.get("ended_at"):
            raise ValueError("实例已结束，不能重新启动或执行操作")
        if cmd == "end":
            if c["mode"] == PAPER:
                for order in a["orders"]:
                    if order["state"] in p.OPEN_STATES:
                        p.cancel(a, order["key"])
            self.active.pop(i, None)
            self.retry.pop(i, None)
            self.status[i] = "已结束"
            a["ended_at"] = self.now().isoformat(timespec="seconds")
            a["log"].append(a["ended_at"] + " 结束实例（不清仓）")
            self.store.save(i, a)
            return
        if cmd == "start":
            if i not in self.active:
                now = self.now()
                self.active[i] = now
                self.status[i] = "连接行情"
                self.retry.pop(i, None)
                a["log"].append(
                    f'{now.isoformat(timespec="seconds")} 启动 {uuid4().hex[:10]} · {c["version"]}'
                )
                self.store.save(i, a)
        elif cmd == "stop":
            self.active.pop(i, None)
            self.status[i] = "已停止出单" if c["mode"] == PAPER else "已停止观察"
            a["log"].append(
                "停止出单；在途委托仍可成交或撤销"
                if c["mode"] == PAPER
                else "停止观察，不改变券商委托或持仓"
            )
            self.store.save(i, a)
        elif cmd == "cancel":
            if c["mode"] != PAPER:
                raise ValueError("实盘写入已锁定")
            p.cancel(a, args[1])
            self.store.save(i, a)
        elif cmd == "snapshot":
            if c["mode"] != LIVE:
                raise ValueError("模拟实例不可访问券商账户")
            from qmt_account import query_model_account_snapshot

            self.snapshots.pop(i, None)
            snap = query_model_account_snapshot(c["account"])
            self.snapshots[i] = (self.now().isoformat(timespec="seconds"), snap)

    def step(self):
        now = self.now()
        day = now.strftime("%Y%m%d")
        tm = now.strftime("%H%M%S")
        # Expire DAY orders from their previously validated trading day even if the feed is down.
        for i, (cfg, a) in self.rows.items():
            if cfg["mode"] != PAPER or a.get("ended_at"):
                continue
            expired = [
                o
                for o in a["orders"]
                if o["state"] in p.OPEN_STATES
                and (o["day"] < day or (o["day"] == day and tm >= "150000"))
            ]
            if expired:
                for o in expired:
                    o["state"] = "当日到期"
                self.store.save(i, a)
        watch = {
            i
            for i, (_, a) in self.rows.items()
            if i in self.active or any(o["state"] in p.OPEN_STATES for o in a["orders"])
        }
        if not watch:
            if self.market:
                market, self.market = self.market, None
                try:
                    market.close()
                except Exception as err:
                    self.message = f"本地监控已结束；取消行情订阅失败：{err}"
                    return
            self.message = "行情未订阅"
            return
        if monotonic() < self.market_retry:
            return
        try:
            if self.market is None:
                self.market = self.factory()
            self.market.subscribe(
                {s for i in watch for s in self.rows[i][0]["symbols"]}
            )
            days = self.market.days(now)
            trading = day in days
            prev = next((d for d in reversed(days) if d < day), "")
            ticks = list(self.market.drain())
            now = self.now()
            self.message = "行情已订阅"
        except Exception as err:
            self.message = f"行情不可用：{err}"
            self.market_retry = monotonic() + 10
            if self.market:
                try:
                    self.market.close()
                except Exception:
                    pass
                self.market = None
            for i in watch:
                self.status[i] = ("行情中断，禁止新单/撮合" if self.rows[i][0]["mode"] == PAPER else "行情中断，实盘仅可核对账户")
            return
        for i in sorted(watch):
            c, a = self.rows[i]
            before = deepcopy(a)
            if trading and c["mode"] == PAPER:
                p.settle(a, day, tm >= "150000")
            selected = c["symbols"]
            paper = c["mode"] == PAPER
            for s, q in ticks:
                if trading and paper and s in selected:
                    p.match(a, s, q, self.now())
                    if not a["positions"].get(s, {}).get("qty"):
                        for sig in a["signals"]:
                            if (
                                sig["side"] == "卖"
                                and sig["symbol"] == s
                                and sig.get("result") == "已生成限价委托"
                            ):
                                sig.update(done=True, result="已退出持仓")
            if i in self.active:
                # Once subscribed, warm from confirmed daily bars. A late start never replays missed entries.
                target = day if trading and tm >= "150100" else prev
                self.status[i] = (
                    "休市／等待开市"
                    if not trading or not p.continuous(now)
                    else "运行中"
                )
                if (
                    trading
                    and p.continuous(now)
                    and not all(
                        p.fresh(self.market.latest.get(s, {"ms": 0}), now)
                        for s in selected
                    )
                ):
                    self.status[i] = "行情过期或不可交易"
                if (
                    target
                    and (
                        a["checked"] != target
                        or not all(s in self.market.candles for s in selected)
                    )
                    and monotonic() >= self.retry.get(i, 0)
                ):
                    try:
                        signals = self.market.signals(
                            selected, c["params"], target, c["strategy_id"]
                        )
                        if a["checked"] != target:
                            a["signals"].extend(signals)
                            a["checked"] = target
                            a["log"].append(f"{target} 收盘检查：{len(signals)} 条信号")
                        self.retry.pop(i, None)
                    except Exception as err:
                        self.retry[i] = monotonic() + 60
                        note = f"预热等待：{err}"
                        if not a["log"] or a["log"][-1] != note:
                            a["log"].append(note)
                if a["checked"] != target:
                    self.status[i] = "等待完整日K／预热"
                elif paper and trading and prev and a["checked"] == prev:
                    for s, q in ticks:
                        if s in selected:
                            act(c, a, s, q, self.now(), prev, self.active[i])
            if before != a:
                # Any write error is fatal: service stops rather than continuing with uncommitted positions.
                self.store.save(i, a)

    def close(self):
        try:
            if self.market:
                self.market.close()
        finally:
            self.store.db.close()
