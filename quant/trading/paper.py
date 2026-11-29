"""Local-only cash equity broker. Integer cents; atomic persistence is owned by Store."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite
import re

CN = timezone(timedelta(hours=8))
OPEN_STATES = ("已报", "部分成交")


def money(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def stock(symbol):
    return bool(re.fullmatch(r"(?:60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)", symbol))


def clock(ms):
    return datetime.fromtimestamp(ms / 1000, CN)


def continuous(dt):
    t = dt.strftime("%H%M%S")
    return dt.weekday() < 5 and ("093000" <= t < "113000" or "130000" <= t < "145700")


def book(raw):
    def first(key):
        vals = raw.get(key, [])
        return (
            float(vals[0])
            if len(vals) and isfinite(float(vals[0])) and vals[0] >= 0
            else 0
        )

    return dict(
        ms=int(raw["time"]),
        last=money(raw["lastPrice"]),
        bid=money(first("bidPrice")),
        ask=money(first("askPrice")),
        bid_qty=int(first("bidVol")) * 100,
        ask_qty=int(first("askVol")) * 100,
        status=int(raw.get("stockStatus", -1)),
    )


def fresh(q, now):
    return (
        0 <= now.timestamp() * 1000 - q["ms"] <= 15000
        and continuous(now)
        and continuous(clock(q["ms"]))
        and q["status"] in (3, 13)
        and q["last"] > 0
    )


def account(cash, params):
    return dict(
        cash=money(cash),
        positions={},
        orders=[],
        trades=[],
        signals=[],
        checked="",
        log=[],
        day="",
        last_ms={},
        depth={},
        fees=dict(
            rate=params["commission_rate"],
            minimum=money(params["minimum_commission"]),
            transfer=0.00001,
            sell_tax=0.0005,
        ),
    )


def fee(a, side, gross):
    if not gross:
        return 0
    f = a["fees"]
    return max(f["minimum"], round(gross * f["rate"])) + round(
        gross * (f["transfer"] + (f["sell_tax"] if side == "卖" else 0))
    )


def remaining(o):
    return o["qty"] - o["filled"]


def frozen(a):
    return sum(
        remaining(o) * o["price"]
        + fee(a, "买", o["gross"] + remaining(o) * o["price"])
        - fee(a, "买", o["gross"])
        for o in a["orders"]
        if o["side"] == "买" and o["state"] in OPEN_STATES
    )


def sellable(a, s):
    return a["positions"].get(s, {}).get("available", 0) - sum(
        remaining(o)
        for o in a["orders"]
        if o["symbol"] == s and o["side"] == "卖" and o["state"] in OPEN_STATES
    )


def settle(a, day, closed=False):
    if day < a["day"]:
        raise ValueError("交易日倒退")
    if day != a["day"] or closed:
        for o in a["orders"]:
            if o["state"] in OPEN_STATES and (closed or o["day"] < day):
                o["state"] = "当日到期"
        if day != a["day"]:
            a["depth"] = {}
            for p in a["positions"].values():
                p["available"] = p["qty"]
        a["day"] = day


def submit(a, key, symbol, side, qty, limit, now, q):
    if any(o["key"] == key for o in a["orders"]):
        return
    if (
        not stock(symbol)
        or not fresh(q, now)
        or not isinstance(qty, int)
        or qty <= 0
        or qty % 100
        or limit <= 0
        or a["day"] != now.strftime("%Y%m%d")
    ):
        raise ValueError("行情/时段/交易日或申报单位不满足条件")
    if side == "买" and qty * limit + fee(a, side, qty * limit) > a["cash"] - frozen(a):
        raise ValueError("可用资金不足")
    if side == "卖" and qty > sellable(a, symbol):
        raise ValueError("可卖数量不足")
    if side not in ("买", "卖"):
        raise ValueError("未知方向")
    a["orders"].append(
        dict(
            key=key,
            symbol=symbol,
            side=side,
            qty=qty,
            price=limit,
            filled=0,
            gross=0,
            day=a["day"],
            after=max(q["ms"], int(now.timestamp() * 1000)) + 250,
            state="已报",
        )
    )


def cancel(a, key):
    for o in a["orders"]:
        if o["key"] == key and o["state"] in OPEN_STATES:
            o["state"] = "已撤"
            return
    raise ValueError("该委托不可撤")


def match(a, s, q, now):
    if (
        not fresh(q, now)
        or a["day"] != now.strftime("%Y%m%d")
        or q["ms"] <= a["last_ms"].get(s, 0)
    ):
        return
    orders = [o for o in a["orders"] if o["symbol"] == s and o["state"] in OPEN_STATES]
    if not orders:
        return
    a["last_ms"][s] = q["ms"]
    depth = {"买": q["ask_qty"], "卖": q["bid_qty"]}
    # Do not refill the same unchanged displayed liquidity on every quote update.
    cache = a.setdefault("depth", {}).setdefault(s, {})
    for side, field in [("买", "ask"), ("卖", "bid")]:
        px, size = q[field], depth[side]
        old = cache.get(side)
        if old and old["price"] == px:
            depth[side] = max(0, min(size, old["left"] + size - old["size"]))
        cache[side] = dict(price=px, size=size, left=depth[side])
    for o in orders:
        side = o["side"]
        px = q["ask" if side == "买" else "bid"]
        if (
            q["ms"] <= o["after"]
            or px <= 0
            or (px > o["price"] if side == "买" else px < o["price"])
        ):
            continue
        n = min(remaining(o), depth[side]) // 100 * 100
        if not n:
            continue
        gross = n * px
        cost = fee(a, side, o["gross"] + gross) - fee(a, side, o["gross"])
        p = a["positions"].setdefault(s, dict(qty=0, available=0))
        if side == "买":
            p["qty"] += n
            a["cash"] -= gross + cost
        else:
            p["qty"] -= n
            p["available"] -= n
            a["cash"] += gross - cost
        o["filled"] += n
        o["gross"] += gross
        depth[side] -= n
        cache[side]["left"] = depth[side]
        o["state"] = "全部成交" if not remaining(o) else "部分成交"
        a["trades"].append(
            dict(
                key=o["key"], symbol=s, side=side, qty=n, price=px, fee=cost, ms=q["ms"]
            )
        )
