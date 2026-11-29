"""Market-only miniQMT adapter; callbacks never touch Qt, trading state or SQLite."""

from datetime import timedelta
from queue import Queue, Empty, Full
from threading import Event
from quant.trading.paper import book, clock


class Market:
    def __init__(self):
        from qmt_service import ensure_xtquant_path

        ensure_xtquant_path()
        from xtquant import xtdata

        self.api = xtdata
        self.ids = {}
        self.events = Queue(maxsize=8192)
        self.overflow = Event()
        self.latest = {}
        self._days = {}
        self.candles = {}
        self.client = None

    def on_packet(self, packet):
        try:
            self.events.put_nowait(packet)
        except Full:
            self.overflow.set()

    def subscribe(self, symbols):
        if symbols and self.client is not None and not self.client.is_connected():
            raise RuntimeError("行情通道已断开，重新建立订阅")
        if symbols and self.client is None:
            self.client = self.api.get_client()
        for s in set(self.ids) - set(symbols):
            self.api.unsubscribe_quote(self.ids.pop(s))
            self.latest.pop(s, None)
        missing = sorted(set(symbols) - self.ids.keys())
        for s in missing:
            seq = self.api.subscribe_whole_quote([s], callback=self.on_packet)
            if seq is None or seq <= 0:
                raise RuntimeError(f"{s} 行情订阅失败")
            self.ids[s] = seq
        if missing:
            for s, r in (self.api.get_full_tick(missing) or {}).items():
                if r and r.get("time"):
                    self.latest[s] = book(
                        r
                    )  # snapshots are for display, never match against these

    def drain(self):
        if self.overflow.is_set():
            raise RuntimeError("行情积压溢出，放弃本批并重新订阅")
        while True:
            try:
                packet = self.events.get_nowait()
            except Empty:
                return
            for s, r in packet.items():
                if s not in self.ids or not r or not r.get("time"):
                    continue
                q = book(r)
                if q["ms"] <= self.latest.get(s, {}).get("ms", 0):
                    continue
                self.latest[s] = q
                yield s, q

    def days(self, now):
        day = now.strftime("%Y%m%d")
        if day not in self._days:
            raw = self.api.get_trading_dates(
                "SH", (now - timedelta(days=40)).strftime("%Y%m%d"), day
            )
            days = sorted({clock(int(i)).strftime("%Y%m%d") for i in raw})
            if not days or (now.date() - clock(int(raw[-1])).date()).days > 14:
                raise RuntimeError("近期交易日历不可用")
            self._days = {day: days}
        return self._days[day]

    def signals(self, symbols, params, day, strategy_id="S000006"):
        import pandas as pd
        from quant.trading.model_catalog import ADAPTERS

        strategy = ADAPTERS[strategy_id](params)
        fields = ["open", "high", "low", "close", "volume"]
        lookback = max(
            params["sell_ma_window"],
            params["ma_window"]
            + params.get("ma_slope_days", 0)
            + params.get("trend_lookback_days", 0),
            params.get("volume_window", 0),
            params.get("breakout_window", 0),
        )
        warm = (
            pd.Timestamp(str(params.get("state_start", day)))
            - pd.Timedelta(days=lookback * 2 + 60)
        ).strftime("%Y%m%d")
        data = self.api.get_market_data_ex(
            fields, symbols, "1d", warm, day, -1, "front", False
        )
        out = []
        for s in symbols:
            frame = data.get(s)
            if frame is None or frame.empty:
                raise ValueError(f"{s} 缺少日K，请更新本地行情")
            frame = frame.copy()
            frame["datetime"] = pd.to_datetime(frame.index.astype(str), format="%Y%m%d")
            frame["vt_symbol"] = s
            frame = frame[frame.datetime <= pd.Timestamp(day)].sort_values("datetime")
            if len(frame) < lookback + 1 or frame.iloc[-1].datetime != pd.Timestamp(
                day
            ):
                raise ValueError(f"{s} {day} 日K尚未完整或预热不足")
            self.candles[s] = [
                (
                    r.datetime.strftime("%Y-%m-%d"),
                    float(r.open),
                    float(r.high),
                    float(r.low),
                    float(r.close),
                )
                for r in frame.tail(40).itertuples()
                if all(pd.notna(v) and v > 0 for v in (r.open, r.high, r.low, r.close))
            ]
            last = strategy.prepare_features(frame).tail(1)
            if not last.iloc[0].get("data_valid", True) or not all(
                pd.notna(last.iloc[0][k]) and last.iloc[0][k] > 0 for k in fields
            ):
                raise ValueError(f"{s} 收盘数据无效")
            for r in strategy.generate_signals(last).records:
                out.append(
                    dict(
                        day=day,
                        symbol=s,
                        side="买" if r.signal.value == "LONG" else "卖",
                        reason=r.reason,
                    )
                )
        return out

    def close(self):
        self.subscribe([])
