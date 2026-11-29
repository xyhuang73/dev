"""Model trading workbench. The background service owns all SDK calls and ledger writes."""

import json
import re
from datetime import datetime
from pathlib import Path
from queue import Queue, Empty
from threading import Event, Thread
from time import monotonic
from PySide6 import QtCore as C, QtWidgets as W
from quant.trading import paper as p
from quant.trading.model_catalog import PAPER, LIVE, available

ROOT = Path(__file__).resolve().parents[1] / "Config" / "model_trading"


class Worker(C.QObject):
    view = C.Signal(object)
    notice = C.Signal(str)

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.commands = Queue()
        self.end = Event()
        self.thread = Thread(target=self.run, daemon=True, name="model-trading")

    def run(self):
        import sqlite3
        from quant.engine.model_runtime import Runtime

        runtime = None
        lock = None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            lock = C.QLockFile(str(self.root / "runtime.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise RuntimeError("另一个模型交易工作台已占用此账本")
            runtime = Runtime(self.root)
            publish = 0
            while not self.end.is_set():
                try:
                    command = self.commands.get(timeout=0.2)
                except Empty:
                    command = None
                if command:
                    try:
                        runtime.command(*command)
                    except sqlite3.Error:
                        raise
                    except Exception as err:
                        self.notice.emit(str(err))
                runtime.step()
                if command or monotonic() >= publish:
                    from copy import deepcopy

                    self.view.emit(
                        deepcopy(
                            (
                                runtime.rows,
                                runtime.status,
                                runtime.market.latest if runtime.market else {},
                                runtime.snapshots,
                                runtime.message,
                                set(runtime.active),
                                runtime.market.candles if runtime.market else {},
                            )
                        )
                    )
                    publish = monotonic() + 1
        except Exception as err:
            self.notice.emit(f"交易服务停止：{err}")
        finally:
            if runtime:
                runtime.close()
            if lock and lock.isLocked():
                lock.unlock()


def table(cols):
    t = W.QTableWidget(0, len(cols))
    t.setHorizontalHeaderLabels(cols)
    t.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(W.QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(W.QAbstractItemView.SelectionMode.SingleSelection)
    t.setAlternatingRowColors(True)
    t.horizontalHeader().setStretchLastSection(True)
    return t


def populate(t, rows):
    t.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, v in enumerate(row):
            text = str(v) if v is not None else "—"
            old = t.item(i, j)
            if old is None or old.text() != text:
                t.setItem(i, j, W.QTableWidgetItem(text))


def setup_dialog(parent):
    specs = {s.strategy_id: s for s in available()}

    d = W.QDialog(parent)
    d.setWindowTitle("新建策略交易")
    f = W.QFormLayout(d)
    strategy = W.QComboBox()
    strategy.setObjectName("strategySelector")
    for spec in specs.values():
        strategy.addItem(f"{spec.strategy_id} · {spec.display_name}", spec.strategy_id)
    strategy.setCurrentIndex(max(0, strategy.findData("S000006")))
    name = W.QLineEdit()
    pool = W.QLineEdit("600000.SH")
    mode = W.QComboBox()
    mode.addItems([PAPER, LIVE])
    mode.setObjectName("modeSelector")
    account = W.QLineEdit()
    account.setPlaceholderText("只读模式须显式输入资金账号")
    account.setEnabled(False)
    capital = W.QDoubleSpinBox()
    cap = W.QDoubleSpinBox()
    for w, v in [(capital, 1000000), (cap, 100000)]:
        w.setRange(1, 1000000000)
        w.setValue(v)
        w.setGroupSeparatorShown(True)
    params = W.QPlainTextEdit()
    drafts = {}
    last = []

    def choose_strategy():
        sid = strategy.currentData()
        if last:
            drafts[last[0]] = params.toPlainText()
        if not name.isModified():
            name.setText(f"S{int(sid[1:])} 日线")
        params.setPlainText(
            drafts.get(
                sid,
                json.dumps(
                    specs[sid].parameter_schema.validate(), ensure_ascii=False, indent=2
                ),
            )
        )
        last[:] = [sid]

    strategy.currentIndexChanged.connect(choose_strategy)
    choose_strategy()
    params.setMaximumHeight(130)
    for label, widget in [
        ("策略", strategy),
        ("实例名称", name),
        ("模式", mode),
        ("交易股票池（逗号分隔）", pool),
        ("资金账号", account),
        ("模拟初始资金（元）", capital),
        ("单笔买入上限（元）", cap),
        ("冻结策略参数（JSON）", params),
    ]:
        f.addRow(label, widget)
    hint = W.QLabel()
    f.addRow(hint)

    def choose_mode():
        paper = mode.currentText() == PAPER
        f.setRowVisible(account, not paper)
        account.setEnabled(not paper)
        f.setRowVisible(capital, paper)
        f.setRowVisible(cap, paper)
        hint.setText(
            "模拟：实时行情，本地账户撮合，不访问券商账户。"
            if paper
            else "实盘：绑定真实账户，目前仅查询与观察信号，未开放真实报撤单。"
        )

    mode.currentIndexChanged.connect(choose_mode)
    choose_mode()
    buttons = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
    f.addRow(buttons)
    buttons.accepted.connect(d.accept)
    buttons.rejected.connect(d.reject)
    if d.exec() != W.QDialog.Accepted:
        return
    return (
        name.text(),
        re.split(r"[,，;；\s]+", pool.text().upper().strip()),
        mode.currentText(),
        capital.value(),
        account.text().strip(),
        json.loads(params.toPlainText()),
        cap.value(),
        strategy.currentData(),
    )


COLS = {
    "资金": ["现金余额", "冻结资金", "持仓市值", "总资产"],
    "持仓": ["证券代码", "持仓数量", "可卖数量", "市值"],
    "委托": ["证券代码", "委托标识", "状态", "委托量", "已成交", "限价"],
    "成交": ["证券代码", "成交时间 / 编号", "委托标识", "成交量", "成交价"],
    "策略信号": ["信号日", "标的", "方向", "原因", "处理结果"],
    "策略日志": ["记录"],
    "策略统计": ["项目", "值"],
    "实时盘口": [
        "证券代码",
        "市场时间",
        "最新价",
        "买一",
        "卖一",
        "买一量（股）",
        "卖一量（股）",
    ],
}


class Workbench(W.QDialog):
    def __init__(self, parent=None, root=ROOT):
        super().__init__(parent)
        self.setWindowTitle("TigerTrade · 模型交易")
        self.resize(1160, 690)
        self.rows = {}
        self.ids = []
        self.data = None
        self.service_failed = False
        outer = W.QVBoxLayout(self)
        bar = W.QHBoxLayout()
        outer.addLayout(bar)
        self.actions = {}
        for label, cb in [
            ("新建策略交易", self.create),
            ("启动", lambda: self.cmd("start")),
            ("停止出单", lambda: self.cmd("stop")),
            ("结束实例", lambda: self.lifecycle("end")),
            ("删除实例", lambda: self.lifecycle("delete")),
            ("撤模拟委托", self.cancel),
            ("核对实盘账户", self.snapshot),
            ("配置详情", self.details),
        ]:
            b = W.QPushButton(label)
            bar.addWidget(b)
            b.clicked.connect(cb)
            self.actions[label] = b
        self.search = W.QLineEdit()
        self.search.setPlaceholderText("搜索策略名称 / 代码")
        bar.addWidget(self.search)
        self.banner = W.QLabel("等待服务启动 · 实盘报撤单已锁定")
        outer.addWidget(self.banner)
        split = W.QSplitter(C.Qt.Vertical)
        outer.addWidget(split)
        top = W.QSplitter(C.Qt.Horizontal)
        split.addWidget(top)
        self.grid = table(
            [
                "策略名称",
                "主图 / 股票池",
                "周期",
                "资金账户",
                "运行模式",
                "策略状态",
                "最新市场时间",
            ]
        )
        top.addWidget(self.grid)
        from Trading.candles import Candles

        side = W.QWidget()
        box = W.QVBoxLayout(side)
        self.symbol = W.QComboBox()
        self.chart = Candles()
        self.chart_quotes = W.QLabel()
        box.addWidget(self.symbol)
        box.addWidget(self.chart_quotes)
        box.addWidget(W.QLabel("日K · 前复权 · 已完成交易日"))
        box.addWidget(self.chart)
        top.addWidget(side)
        top.setSizes([860, 240])
        self.symbol.currentIndexChanged.connect(self.show_chart)
        self.tabs = W.QTabWidget()
        split.addWidget(self.tabs)
        self.tables = {}
        for k, cols in COLS.items():
            self.tables[k] = table(cols)
            self.tabs.addTab(self.tables[k], k)
        split.setSizes([280, 310])
        self.grid.horizontalHeader().setSectionResizeMode(
            W.QHeaderView.ResizeMode.Stretch
        )
        self.setStyleSheet(
            "QHeaderView::section {background:#e8f2fb;color:#234864;padding:5px;border:1px solid #c5d9e6} QTabBar::tab:selected{color:#075c99} QTableWidget{alternate-background-color:#f5f9fc;gridline-color:#dbe7ed}"
        )
        self.grid.itemSelectionChanged.connect(self.render_detail)
        self.search.textChanged.connect(self.render)
        self.worker = Worker(Path(root))
        self.worker.view.connect(self.update_view)
        self.worker.notice.connect(self.error)
        self.worker.thread.start()
        W.QApplication.instance().aboutToQuit.connect(self.shutdown)

    def shutdown(self):
        self.worker.end.set()
        self.worker.thread.join(timeout=5)

    def error(self, text):
        self.banner.setText(text)
        if text.startswith("交易服务停止"):
            self.service_failed = True
            for b in self.actions.values():
                b.setEnabled(False)
        W.QMessageBox.warning(self, "模型交易", text)

    def create(self):
        try:
            data = setup_dialog(self)
        except ValueError as err:
            self.error(str(err))
            return
        if data:
            self.worker.commands.put(("create", *data))

    def current(self):
        row = self.grid.currentRow()
        return self.ids[row] if 0 <= row < len(self.ids) else None

    def show_chart(self):
        s = self.symbol.currentText()
        q = self.data[2].get(s, {}) if self.data else {}
        self.chart.bars = self.data[6].get(s, []) if self.data else []
        self.chart.update()
        self.chart_quotes.setText(
            f"最新 {q['last']/100:.2f}  ｜  {p.clock(q['ms']):%H:%M:%S}"
            if q
            else "无实时行情"
        )

    def cmd(self, cmd, *args):
        i = self.current()
        if i:
            self.worker.commands.put((cmd, i, *args))

    def lifecycle(self, cmd):
        i = self.current()
        if not i:
            return
        c, a = self.rows[i]
        if cmd == "end":
            title = "结束实例"
            msg = (
                "将撤销该实例未成交的模拟委托，保留持仓与流水，不清仓。"
                if c["mode"] == PAPER
                else "仅停止本地观察，不撤销券商委托，不改变真实持仓。"
            ) + "结束后不能重新启动。"
        else:
            title = "删除实例"
            msg = "从工作台移除该实例，历史配置和流水保留归档。"
        if (
            W.QMessageBox.question(
                self,
                title,
                f"{c['name']}（{i[:8]}，{c['mode']}）\n{msg}",
                W.QMessageBox.Yes | W.QMessageBox.No,
                W.QMessageBox.No,
            )
            == W.QMessageBox.Yes
        ):
            self.worker.commands.put((cmd, i))

    def cancel(self):
        t = self.tables["委托"]
        row = t.currentRow()
        if self.tabs.currentWidget() != t or row < 0:
            self.banner.setText("请在委托页选择要撤销的模拟委托")
            return
        instance, key = self.current(), t.item(row, 1).text()
        if (
            W.QMessageBox.question(self, "撤模拟委托", f"确认撤销 {key} 的未成交部分？")
            == W.QMessageBox.Yes
        ):
            self.worker.commands.put(("cancel", instance, key))

    def snapshot(self):
        if (
            W.QMessageBox.question(
                self,
                "只读核对",
                "读取所选真实账户的资金、持仓、当日委托与成交？不会报单或撤单。",
            )
            == W.QMessageBox.Yes
        ):
            self.cmd("snapshot")

    def details(self):
        i = self.current()
        if i:
            c = self.rows[i][0]
            W.QMessageBox.information(
                self,
                "实例配置",
                c["version"]
                + "\n"
                + ", ".join(c["symbols"])
                + "\n"
                + json.dumps(c["params"], indent=2, ensure_ascii=False),
            )

    def update_view(self, data):
        self.data = data
        self.rows = data[0]
        self.render()

    def render(self):
        if self.data is None:
            return
        rows, status, quotes, snaps, msg, active, candles = self.data
        previous = self.current()
        text = self.search.text().lower()
        self.grid.blockSignals(True)
        self.ids = [
            i
            for i, (c, _) in rows.items()
            if text
            in (
                c["name"] + " " + c["strategy_id"] + " " + ",".join(c["symbols"])
            ).lower()
        ]
        vals = []
        for i in self.ids:
            c, _ = rows[i]
            ms = max((quotes.get(s, {}).get("ms", 0) for s in c["symbols"]), default=0)
            vals.append(
                [
                    c["name"],
                    ",".join(c["symbols"]),
                    "日线",
                    (
                        ("****" + c["account"][-4:])
                        if c["mode"] == LIVE
                        else c["account"]
                    ),
                    c["mode"],
                    "已结束" if rows[i][1].get("ended_at") else status.get(i, "已停止"),
                    p.clock(ms).strftime("%m-%d %H:%M:%S") if ms else "—",
                ]
            )
        populate(self.grid, vals)
        if self.ids:
            self.grid.selectRow(self.ids.index(previous) if previous in self.ids else 0)
        self.grid.blockSignals(False)
        self.render_detail()

    def render_detail(self):
        if self.data is None:
            return
        rows, status, quotes, snaps, msg, active, candles = self.data
        i = self.current()
        details = {k: [] for k in COLS}
        self.banner.setText(f"{msg}  ｜  运行实例 {len(active)}  ｜  实盘报撤单已锁定")
        paper = False
        if i:
            c, a = rows[i]
            paper = c["mode"] == PAPER
            quotes = {s: q for s, q in quotes.items() if s in c["symbols"]}
            for s, q in quotes.items():
                details["实时盘口"].append(
                    [
                        s,
                        p.clock(q["ms"]).isoformat(timespec="seconds"),
                        q["last"] / 100,
                        q["bid"] / 100,
                        q["ask"] / 100,
                        q["bid_qty"],
                        q["ask_qty"],
                    ]
                )
            if paper:
                val = 0
                complete = True
                for s, pos in a["positions"].items():
                    if not pos["qty"]:
                        continue
                    price = quotes.get(s, {}).get("last", 0)
                    v = price * pos["qty"] / 100
                    val += v
                    complete = complete and price > 0
                    details["持仓"].append(
                        [s, pos["qty"], p.sellable(a, s), v if price else "待行情"]
                    )
                details["资金"] = [
                    [
                        a["cash"] / 100,
                        p.frozen(a) / 100,
                        val if complete else "待行情",
                        round(val + a["cash"] / 100, 2) if complete else "待行情",
                    ]
                ]
                details["委托"] = [
                    [
                        o["symbol"],
                        o["key"],
                        o["state"] + " / " + o["side"],
                        o["qty"],
                        o["filled"],
                        o["price"] / 100,
                    ]
                    for o in reversed(a["orders"])
                ]
                details["成交"] = [
                    [
                        o["symbol"],
                        p.clock(o["ms"]).strftime("%m-%d %H:%M:%S"),
                        o["key"],
                        o["qty"],
                        o["price"] / 100,
                    ]
                    for o in reversed(a["trades"])
                ]
                details["策略统计"] = [
                    ["成交来源", "本地盘口估算"],
                    ["可用资金", (a["cash"] - p.frozen(a)) / 100],
                    ["成交笔数", len(a["trades"])],
                ]
            elif i in snaps:
                stamp, values = snaps[i]
                details.update(values)
                details["策略统计"] = [["券商快照时间", stamp], ["写入权限", "无"]]
            else:
                details["策略统计"] = [["账户", "待手动只读核对，不显示虚拟余额"]]
            details["策略信号"] = [
                [
                    x["day"],
                    x["symbol"],
                    x["side"],
                    x["reason"],
                    x.get("result", "仅观察" if not paper else "待执行"),
                ]
                for x in reversed(a["signals"])
            ]
            details["策略日志"] = [[x] for x in reversed(a["log"])]
        symbols = rows[i][0]["symbols"] if i else []
        if [self.symbol.itemText(j) for j in range(self.symbol.count())] != symbols:
            self.symbol.clear()
            self.symbol.addItems(symbols)
        self.show_chart()
        for k, items in details.items():
            populate(self.tables[k], items)
        ended = bool(i and rows[i][1].get("ended_at"))
        for k, v in [
            ("结束实例", i and not ended),
            ("删除实例", ended),
            ("启动", i and i not in active and not ended),
            ("停止出单", i in active),
            ("配置详情", i),
            ("撤模拟委托", paper and not ended),
            ("核对实盘账户", i and not paper and not ended),
        ]:
            self.actions[k].setEnabled(bool(v) and not self.service_failed)


def attach_model_trading(owner):
    btn = owner.findChild(W.QPushButton, "modelTradingButton")
    dialog = None

    def show():
        nonlocal dialog
        if dialog is None:
            dialog = Workbench(owner)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    class ExitGuard(C.QObject):
        def eventFilter(self, watched, event):
            if event.type() == C.QEvent.Close and dialog is not None and dialog.data:
                active = dialog.data[5]
                rows = dialog.data[0]
                pending = sum(
                    o["state"] in p.OPEN_STATES
                    for _, a in rows.values()
                    for o in a["orders"]
                )
                if active or pending:
                    reply = W.QMessageBox.question(
                        owner,
                        "退出 TigerTrade",
                        f"运行实例 {len(active)} 个，未完成模拟委托 {pending} 笔。退出将停止行情监控，离线期间不撮合。确认退出？",
                        W.QMessageBox.Yes | W.QMessageBox.No,
                        W.QMessageBox.No,
                    )
                    if reply != W.QMessageBox.Yes:
                        event.ignore()
                        return True
            return False

    owner._model_exit_guard = ExitGuard(owner)
    owner.installEventFilter(owner._model_exit_guard)
    btn.clicked.connect(show)
