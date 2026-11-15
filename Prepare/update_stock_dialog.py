# -*- coding: utf-8 -*-
"""
UpdateStock 子窗口：日期与 Config 同步、触发 QMT 数据下载（支持多周期）。
"""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot, QTimer
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (QCheckBox, QDateEdit, QFileDialog,
                               QLineEdit, QPushButton, QWidget)

from qmt_service import get_local_datadir, get_update_stock_date_range, save_update_stock_date_range

from .main_window_log import append_main_log, set_main_log_text
from .qmt_history_download import QmtHistoryDownloadWorker
from quant.data.localdata_config import load_localdata_ui_config, save_localdata_ui_config


class _StockCountController(QObject):
    """Read the small stock master in a worker; never mutate the user's N."""

    def __init__(self, sub, start, end, path, label):
        super().__init__(sub)
        self.start, self.end, self.path, self.label = start, end, path, label
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.future = None
        self.request = None
        self.timer = QTimer(self)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        self.destroyed.connect(lambda: self.executor.shutdown(wait=False, cancel_futures=True))

    @Slot()
    def poll(self):
        from quant.data.stock_list_summary import stock_symbols_in_range
        key = (self.path.text().strip(), self.start.date().toString("yyyyMMdd"),
               self.end.date().toString("yyyyMMdd"))
        if self.future is not None:
            if not self.future.done():
                return
            if self.request == key:
                try:
                    count = len(self.future.result())
                    self.label.setText(f"区间股票总数：{count:,} 只")
                    self.label.setToolTip("按股票列表上市/退市日期统计并去重；不代表行情文件完整。")
                except Exception as exc:
                    self.label.setText("区间股票总数：统计失败（查看提示）")
                    self.label.setToolTip(str(exc))
            self.future = None
        if self.request != key:
            self.request = key
            self.label.setText("区间股票总数：统计中…")
            self.future = self.executor.submit(stock_symbols_in_range, *key)


class _LocalDataImportWorker(QObject):
    progress = Signal(str)
    stock_progress = Signal(int, int)
    finished = Signal(bool, str)

    def __init__(self, jobs: list[dict[str, str]], start: str, end: str,
                 max_symbols: int | None, force_overwrite: bool = False) -> None:
        super().__init__()
        self.jobs, self.start, self.end = jobs, start, end
        self.max_symbols = max_symbols
        self.force_overwrite = force_overwrite
        self.cancel_event = threading.Event()

    @Slot()
    def run(self) -> None:
        from quant.data.localdata_import import _cancel_context, ImportCancelled
        _cancel_context.event = self.cancel_event
        try:
            from quant.data.localdata_import import (import_q_daily, import_t_daily,
                import_t_minute, import_t_non_equity_minute, import_t_stock_master,
                import_t_trading_calendar, discover_t_minute_years, publish_import_batches)
            skip_existing = not self.force_overwrite
            totals = {"rows_written": 0, "files": 0, "skipped_existing": 0}
            batch_ids: list[str] = []
            errors: list[str] = []
            successful_jobs = 0
            for job in self.jobs:
                if self.cancel_event.is_set():
                    raise ImportCancelled()
                kind, path = job["kind"], Path(job["path"])
                self.progress.emit(f"开始导入 {job['label']}：{path}")
                try:
                    if kind == "q_daily":
                        result = import_q_daily(path, self.start, self.end, progress=self.progress.emit,
                                                max_symbols=self.max_symbols,
                                                stock_progress=self.stock_progress.emit,
                                                skip_existing=skip_existing)
                    elif kind == "t_daily":
                        result = import_t_daily(self.start, self.end, root=path, progress=self.progress.emit,
                                                max_symbols=self.max_symbols,
                                                stock_progress=self.stock_progress.emit,
                                                skip_existing=skip_existing,
                                                import_master=False, import_calendar=False)
                    elif kind == "stock_master":
                        result = import_t_stock_master(path)
                    elif kind == "calendar":
                        result = import_t_trading_calendar(path)
                    elif kind == "t_equity_minute":
                        if re.fullmatch(r"\d{4}_1min", path.name):
                            years = [int(path.name[:4])]
                            annual_root = path.parent
                        else:
                            annual_root = path
                            years = [year for year in discover_t_minute_years(path)
                                     if int(self.start[:4]) <= year <= int(self.end[:4])]
                        if not years:
                            raise FileNotFoundError(f"没有找到覆盖所选日期的年度分钟目录：{path}")
                        selected: set[str] = set()
                        parts = [import_t_minute(year, self.start, self.end, root=annual_root,
                                                 progress=self.progress.emit, max_symbols=self.max_symbols,
                                                 selected_symbols=selected, stock_progress=self.stock_progress.emit,
                                                 skip_existing=skip_existing)
                                 for year in years]
                        result = {"rows_written": sum(p.get("rows_written", 0) for p in parts),
                                  "files": sum(p.get("files", 0) for p in parts),
                                  "skipped_existing": sum(p.get("skipped_existing", 0) for p in parts),
                                  "batches": [p["batch"] for p in parts if p.get("batch")],
                                  "database": parts[-1].get("database", ""),
                                  "status": "completed" if all(p.get("status") == "completed" for p in parts)
                                  else "completed_with_rejects"}
                    elif kind in {"t_index_minute", "market_stat", "sector"}:
                        asset_type = {"t_index_minute": "index", "market_stat": "market_stat",
                                      "sector": "sector"}[kind]
                        result = import_t_non_equity_minute(self.start, self.end, asset_type,
                            root=path, progress=self.progress.emit, max_symbols=self.max_symbols,
                            stock_progress=self.stock_progress.emit, skip_existing=skip_existing)
                    else:
                        raise ValueError(f"未知数据类型：{kind}")
                    totals["rows_written"] += int(result.get("rows_written", 0))
                    totals["files"] += int(result.get("files", 0))
                    totals["skipped_existing"] += int(result.get("skipped_existing", 0))
                    batch_ids.extend(result.get("batches") or ([result["batch"]] if result.get("batch") else []))
                    if result.get("status", "completed") != "completed":
                        errors.append(f"{job['label']} 状态：{result.get('status')}")
                    else:
                        successful_jobs += 1
                except Exception as exc:
                    errors.append(f"{job['label']}：{type(exc).__name__}: {exc}")

            partition_paths: list[str] = []
            if batch_ids:
                published = publish_import_batches(batch_ids, progress=self.progress.emit)
                partition_paths = published["paths"]
            status = "completed" if not errors else "completed_with_errors"
            ok = not errors and successful_jobs > 0
            summary = (
                f"LocalData 导入{'完成' if ok else '结束，但存在错误或没有可导入内容'}："
                f"{totals['rows_written']:,} 行，处理 {totals['files']:,} 个源文件，"
                f"跳过已覆盖 {totals['skipped_existing']:,} 个标的文件。\n"
                f"数据库：E:/03_back_test_data/LocalData/market.duckdb\n"
                f"日期分片文件：{', '.join(partition_paths) or '没有生成'}\n"
                f"状态：{status}"
                + ("\n错误：\n" + "\n".join(errors) if errors else "")
            )
            self.finished.emit(ok, summary)
        except ImportCancelled:
            self.finished.emit(False, "已停止解析；已提交数据保留，未完成部分可重新导入。")
        except Exception as exc:
            self.finished.emit(False, f"{type(exc).__name__}: {exc}")
        finally:
            _cancel_context.event = None


class _DownloadLogRelay(QObject):
    """在工作线程与主线程之间传递日志行；任务结束后恢复「更新」按钮。"""

    progress = Signal(str)  # 转发 worker 的 progress

    def __init__(self, main_window: QWidget, update_btn: QPushButton, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._main_window = main_window
        self._update_btn = update_btn
        self._pending_lines: list[str] = []
        self._update_timer = QTimer()
        self._update_timer.setInterval(500)  # 每 500ms 批量更新一次 UI
        self._update_timer.timeout.connect(self._flush_log)
        self._update_timer.start()

    @Slot()
    def _flush_log(self) -> None:
        """从待处理队列批量写入日志，防止高频 emit 淹没事件循环。"""
        if not self._pending_lines:
            return
        lines = self._pending_lines
        self._pending_lines = []
        for line in lines:
            append_main_log(self._main_window, line)

    @Slot(str)
    def on_progress(self, line: str) -> None:
        # 追加到队列，由定时器批量写入（避免 Qt 事件循环被高频信号阻塞）
        self._pending_lines.append(line)

    @Slot(bool, str)
    def on_finished(self, ok: bool, summary: str) -> None:
        self._update_timer.stop()
        # 先刷新剩余的 pending 日志
        self._flush_log()
        text = summary if ok else f"下载失败:\n{summary}"
        append_main_log(self._main_window, text)
        self._update_btn.setEnabled(True)


class _LocalImportLogRelay(_DownloadLogRelay):
    def __init__(self, main_window: QWidget, update_btn: QPushButton, progress_label: QWidget,
                 parent: QObject | None = None) -> None:
        super().__init__(main_window, update_btn, parent)
        self._progress_label = progress_label
        self._stock_progress_text = ""

    @Slot(str)
    def on_progress(self, line: str) -> None:
        super().on_progress(line)
        if self._progress_label is None:
            return
        phase = ""
        if line.startswith("开始导入 "):
            phase = line
        elif line.startswith("Parquet 分片 "):
            phase = f"正在写入 LocalData：{line}"
        elif "文件 " in line and ("写入" in line or "读取" in line):
            phase = f"正在转换：{line}"
        if phase:
            suffix = f"；{self._stock_progress_text}" if self._stock_progress_text else ""
            self._progress_label.setText(f"转换进度：{phase}{suffix}")

    @Slot(int, int)
    def on_stock_progress(self, done: int, total: int) -> None:
        remaining = max(0, total - done)
        self._stock_progress_text = (
            f"标的数据文件 {done:,}/{total:,}，剩余 {remaining:,} 个"
        )
        current = self._progress_label.text() if self._progress_label is not None else ""
        if self._progress_label is None:
            return
        if "正在转换：" in current or "正在写入 LocalData：" in current:
            self._progress_label.setText(current.split("；", 1)[0] + "；" + self._stock_progress_text)
        else:
            self._progress_label.setText(f"转换进度：{self._stock_progress_text}")

    @Slot(bool, str)
    def on_finished(self, ok: bool, summary: str) -> None:
        self._update_timer.stop()
        self._flush_log()
        append_main_log(self._main_window, summary if ok else f"LocalData 导入失败:\n{summary}")
        self._progress_label.setText("转换进度：已完成，剩余 0 个" if ok else ("转换进度：已停止" if "已停止解析" in summary else "转换进度：导入失败"))
        self._update_btn.setEnabled(True)


class _LocalDataReportWorker(QObject):
    finished = Signal(str)

    @Slot()
    def run(self) -> None:
        try:
            from quant.data.localdata_import import build_localdata_stock_quarter_report
            report = build_localdata_stock_quarter_report()
        except Exception as exc:
            report = f"LocalData 股票信息统计失败：{type(exc).__name__}: {exc}"
        self.finished.emit(report)


def _read_dates_from_ui(sub: QWidget) -> tuple[str, str] | None:
    """从子窗体读取起止日 YYYYMMDD；控件缺失时返回 None。"""
    d0 = sub.findChild(QDateEdit, "dateEdit_start_day")
    d1 = sub.findChild(QDateEdit, "dateEdit_end_day")
    if d0 is None or d1 is None:
        return None
    return d0.date().toString("yyyyMMdd"), d1.date().toString("yyyyMMdd")


def _read_periods_from_ui(sub: QWidget) -> list[str]:
    """
    从子窗体读取用户选择的下载周期。

    Returns:
        周期列表，如 ["1d", "5m"]。空列表表示未选择任何周期。
    """
    periods: list[str] = []

    # 日线
    cb_daily = sub.findChild(QCheckBox, "checkBox")
    if cb_daily is not None and cb_daily.isChecked():
        periods.append("1d")

    # 分钟线
    cb_min = sub.findChild(QCheckBox, "checkBox_2")
    le_min = sub.findChild(QLineEdit, "lineEdit_min")
    if cb_min is not None and cb_min.isChecked() and le_min is not None:
        min_text = le_min.text().strip()
        if min_text.isdigit() and int(min_text) > 0:
            minutes = int(min_text)
            periods.append(f"{minutes}m")

    return periods


def refresh_update_stock_dates(sub: QWidget) -> None:
    """Restore QMT dates and the remembered LocalData paths/options."""
    from PySide6.QtCore import QDate
    from quant.data.localdata_import import (T_DAILY_ROOT, T_DAILY_BASE, T_MINUTE_ROOT,
        T_INDEX_MINUTE_ROOT, T_MARKET_STAT_MINUTE_ROOT, T_SECTOR_MINUTE_ROOT)

    start_s, end_s = get_update_stock_date_range()
    d0 = sub.findChild(QDateEdit, "dateEdit_start_day")
    d1 = sub.findChild(QDateEdit, "dateEdit_end_day")
    if d0 is None or d1 is None:
        return
    qs, qe = QDate.fromString(start_s, "yyyyMMdd"), QDate.fromString(end_s, "yyyyMMdd")
    if not qs.isValid(): qs = QDate(2023, 1, 1)
    if not qe.isValid(): qe = QDate(2023, 12, 31)
    d0.blockSignals(True); d1.blockSignals(True)
    d0.setDate(qs); d1.setDate(qe)
    d0.blockSignals(False); d1.blockSignals(False)

    cfg = load_localdata_ui_config()
    convert_start = sub.findChild(QDateEdit, "dateEdit_convert_start")
    convert_end = sub.findChild(QDateEdit, "dateEdit_convert_end")
    if convert_start is not None and convert_end is not None:
        c0 = QDate.fromString(str(cfg.get("convert_start", "")), "yyyyMMdd")
        c1 = QDate.fromString(str(cfg.get("convert_end", "")), "yyyyMMdd")
        convert_start.setDate(c0 if c0.isValid() else qs)
        convert_end.setDate(c1 if c1.isValid() else qe)

    defaults = {
        "q_daily": str(get_local_datadir()),
        "t_daily": str(T_DAILY_ROOT),
        "stock_master": str(T_DAILY_BASE / "股票列表.csv"),
        "calendar": str(T_DAILY_BASE / "交易日历.csv"),
        "t_equity_minute": str(T_MINUTE_ROOT),
        "t_index_minute": str(T_INDEX_MINUTE_ROOT),
        "market_stat": str(T_MARKET_STAT_MINUTE_ROOT),
        "sector": str(T_SECTOR_MINUTE_ROOT),
    }
    paths = cfg.get("paths", {}) if isinstance(cfg.get("paths", {}), dict) else {}
    selected = cfg.get("selected", {}) if isinstance(cfg.get("selected", {}), dict) else {}
    for key, default in defaults.items():
        field = sub.findChild(QLineEdit, f"lineEdit_path_{key}")
        check = sub.findChild(QCheckBox, f"checkBox_import_{key}")
        if field is not None:
            field.setText(str(paths.get(key) or default))
        if check is not None:
            check.setChecked(bool(selected.get(key, False)))
    max_edit = sub.findChild(QLineEdit, "lineEdit_max_symbols")
    if max_edit is not None:
        saved_max = cfg.get("max_symbols", 0)
        max_edit.setText(str(saved_max if isinstance(saved_max, int) and saved_max >= 0 else 0))
    overwrite = sub.findChild(QCheckBox, "checkBox_force_overwrite")
    if overwrite is not None:
        overwrite.setChecked(bool(cfg.get("force_overwrite", False)))

def _persist_dates_from_ui(sub: QWidget) -> None:
    """将当前界面日期写回 Config。"""
    pair = _read_dates_from_ui(sub)
    if pair is None:
        return
    save_update_stock_date_range(pair[0], pair[1])


def wire_update_stock_dialog(sub: QWidget, main_window: QWidget) -> None:
    """
    绑定 UpdateStock 子窗体控件（仅执行一次）；主窗口用于追加日志。

    约定控件名：
    - dateEdit_start_day, dateEdit_end_day：日期选择
    - checkBox：日线复选框
    - checkBox_2：分钟线复选框
    - lineEdit_min：分钟数输入框
    - pushButton：更新按钮
    """
    if getattr(sub, "_prepare_dialog_wired", False):
        return

    btn = sub.findChild(QPushButton, "pushButton")
    d0 = sub.findChild(QDateEdit, "dateEdit_start_day")
    d1 = sub.findChild(QDateEdit, "dateEdit_end_day")
    cb_daily = sub.findChild(QCheckBox, "checkBox")
    cb_min = sub.findChild(QCheckBox, "checkBox_2")
    le_min = sub.findChild(QLineEdit, "lineEdit_min")

    if btn is None or d0 is None or d1 is None:
        sub._prepare_dialog_wired = True
        return

    def on_date_changed() -> None:
        _persist_dates_from_ui(sub)

    d0.dateChanged.connect(on_date_changed)
    d1.dateChanged.connect(on_date_changed)

    def _periods_summary(periods: list[str]) -> str:
        labels = []
        for p in periods:
            if p == "1d":
                labels.append("日线")
            elif p.endswith("m"):
                labels.append(f"{p[:-1]}分钟")
        return " + ".join(labels) if labels else "无"

    def on_download_clicked() -> None:
        pair = _read_dates_from_ui(sub)
        if pair is None:
            return
        start_s, end_s = pair
        if start_s > end_s:
            append_main_log(main_window, "起始日期不能晚于结束日期，请修改。")
            return

        periods = _read_periods_from_ui(sub)
        if not periods:
            append_main_log(main_window, "未选择下载周期，请勾选「日线」或填写「分钟数」并勾选「分钟线」。")
            return

        save_update_stock_date_range(start_s, end_s)
        btn.setEnabled(False)

        periods_str = _periods_summary(periods)
        append_main_log(
            main_window,
            f"—— 准备从 QMT 拉取数据 —— {periods_str}\n"
            f"  日期区间: {start_s} ~ {end_s}",
        )

        worker = QmtHistoryDownloadWorker(start_s, end_s, periods)
        thread = QThread(sub)
        worker.moveToThread(thread)
        relay = _DownloadLogRelay(main_window, btn, main_window)

        thread.started.connect(worker.run)
        worker.progress.connect(relay.on_progress, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(relay.on_finished, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)

        setattr(sub, "_prepare_download_thread", thread)
        setattr(sub, "_prepare_download_worker", worker)
        setattr(sub, "_prepare_download_relay", relay)

        thread.start()

    btn.clicked.connect(on_download_clicked)

    local_info_btn = sub.findChild(QPushButton, "pushButton_local_stock_info")
    if local_info_btn is not None:
        def on_local_stock_info_clicked() -> None:
            local_info_btn.setEnabled(False)
            set_main_log_text(main_window, "正在统计 LocalData 各季度股票数量，请稍候…")
            worker = _LocalDataReportWorker()
            thread = QThread(sub)
            worker.moveToThread(thread)

            def show_report(report: str) -> None:
                set_main_log_text(main_window, report)
                local_info_btn.setEnabled(True)

            worker.finished.connect(show_report, Qt.ConnectionType.QueuedConnection)
            thread.started.connect(worker.run)
            worker.finished.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(thread.deleteLater)
            setattr(sub, "_localdata_info_thread", thread)
            setattr(sub, "_localdata_info_worker", worker)
            thread.start()

        local_info_btn.clicked.connect(on_local_stock_info_clicked)

    import_btn = sub.findChild(QPushButton, "pushButton_local_import")
    convert_start = sub.findChild(QDateEdit, "dateEdit_convert_start")
    convert_end = sub.findChild(QDateEdit, "dateEdit_convert_end")
    max_symbols_edit = sub.findChild(QLineEdit, "lineEdit_max_symbols")
    overwrite_checkbox = sub.findChild(QCheckBox, "checkBox_force_overwrite")
    path_rows = [
        ("q_daily", "QMT日线", "folder"),
        ("t_daily", "T每日指标", "folder"),
        ("stock_master", "股票列表", "file"),
        ("calendar", "交易日历", "file"),
        ("t_equity_minute", "T股票分钟", "folder"),
        ("t_index_minute", "T指数分钟", "folder"),
        ("market_stat", "市场统计分钟", "folder"),
        ("sector", "行业板块分钟", "folder"),
    ]
    if (import_btn is not None and convert_start is not None and convert_end is not None
            and max_symbols_edit is not None and overwrite_checkbox is not None):
        from quant.data.localdata_import import (T_DAILY_ROOT, T_DAILY_BASE, T_MINUTE_ROOT,
            T_INDEX_MINUTE_ROOT, T_MARKET_STAT_MINUTE_ROOT, T_SECTOR_MINUTE_ROOT)
        defaults = {
            "q_daily": str(get_local_datadir()),
            "t_daily": str(T_DAILY_ROOT),
            "stock_master": str(T_DAILY_BASE / "股票列表.csv"),
            "calendar": str(T_DAILY_BASE / "交易日历.csv"),
            "t_equity_minute": str(T_MINUTE_ROOT),
            "t_index_minute": str(T_INDEX_MINUTE_ROOT),
            "market_stat": str(T_MARKET_STAT_MINUTE_ROOT),
            "sector": str(T_SECTOR_MINUTE_ROOT),
        }
        max_symbols_edit.setValidator(QIntValidator(0, 100_000, max_symbols_edit))

        def persist_localdata_preferences(*_args) -> None:
            cfg = load_localdata_ui_config()
            cfg.update({
                "paths": {key: (sub.findChild(QLineEdit, f"lineEdit_path_{key}").text().strip()
                                 if sub.findChild(QLineEdit, f"lineEdit_path_{key}") else defaults[key])
                          for key, _, _ in path_rows},
                "selected": {key: bool(sub.findChild(QCheckBox, f"checkBox_import_{key}")
                                        and sub.findChild(QCheckBox, f"checkBox_import_{key}").isChecked())
                              for key, _, _ in path_rows},
                "convert_start": convert_start.date().toString("yyyyMMdd"),
                "convert_end": convert_end.date().toString("yyyyMMdd"),
                "max_symbols": (int(max_symbols_edit.text()) if max_symbols_edit.text().isdigit()
                                else cfg.get("max_symbols", 0)),
                "force_overwrite": overwrite_checkbox.isChecked(),
            })
            save_localdata_ui_config(cfg)

        # Populate defaults in case the dialog is wired before the refresh helper.
        cfg = load_localdata_ui_config()
        saved_paths = cfg.get("paths", {}) if isinstance(cfg.get("paths", {}), dict) else {}
        saved_selected = cfg.get("selected", {}) if isinstance(cfg.get("selected", {}), dict) else {}
        for key, label, picker in path_rows:
            path_edit = sub.findChild(QLineEdit, f"lineEdit_path_{key}")
            check = sub.findChild(QCheckBox, f"checkBox_import_{key}")
            browse = sub.findChild(QPushButton, f"pushButton_browse_{key}")
            if path_edit is None or check is None or browse is None:
                continue
            if not path_edit.text().strip():
                path_edit.setText(str(saved_paths.get(key) or defaults[key]))
            check.setChecked(bool(saved_selected.get(key, False)))
            path_edit.textEdited.connect(persist_localdata_preferences)
            check.toggled.connect(persist_localdata_preferences)

            def choose_path(_checked=False, *, field=path_edit, mode=picker, title=label):
                current = field.text().strip()
                if mode == "file":
                    value, _ = QFileDialog.getOpenFileName(sub, f"选择{title}文件", current,
                                                           "表格文件 (*.csv *.xls *.xlsx *.xlsm)")
                else:
                    value = QFileDialog.getExistingDirectory(sub, f"选择{title}文件夹", current)
                if value:
                    field.setText(value)
                    persist_localdata_preferences()

            browse.clicked.connect(choose_path)
        max_symbols_edit.textEdited.connect(persist_localdata_preferences)
        max_symbols_edit.editingFinished.connect(persist_localdata_preferences)
        overwrite_checkbox.toggled.connect(persist_localdata_preferences)
        convert_start.dateChanged.connect(persist_localdata_preferences)
        convert_end.dateChanged.connect(persist_localdata_preferences)

        count_label = sub.findChild(QWidget, "label_available_symbols")
        master_path = sub.findChild(QLineEdit, "lineEdit_path_stock_master")
        if count_label is not None and master_path is not None:
            sub._stock_count_controller = _StockCountController(
                sub, convert_start, convert_end, master_path, count_label)

        def on_local_import_clicked() -> None:
            start_s = convert_start.date().toString("yyyyMMdd")
            end_s = convert_end.date().toString("yyyyMMdd")
            if start_s > end_s:
                append_main_log(main_window, "转换起始日期不能晚于转换终止日期，请修改。")
                return
            jobs = []
            for key, label, mode in path_rows:
                checkbox = sub.findChild(QCheckBox, f"checkBox_import_{key}")
                if checkbox is None or not checkbox.isChecked():
                    continue
                edit = sub.findChild(QLineEdit, f"lineEdit_path_{key}")
                value = Path(edit.text().strip()) if edit and edit.text().strip() else None
                if value is None or not value.exists() or (mode == "file" and not value.is_file()) \
                        or (mode == "folder" and not value.is_dir()):
                    append_main_log(main_window, f"{label}路径无效，请重新选择：{value or '(空)'}")
                    return
                jobs.append({"kind": key, "label": label, "path": str(value)})
            if not jobs:
                append_main_log(main_window, "请先勾选至少一项要导入的数据，并检查对应路径。")
                return
            count_text = max_symbols_edit.text().strip()
            if not count_text.isdigit():
                append_main_log(main_window, "最大标的数请输入非负整数，0表示不限制。")
                return
            max_symbols = int(count_text) or None
            force_overwrite = overwrite_checkbox.isChecked()
            persist_localdata_preferences()
            import_btn.setEnabled(False)
            progress_label = sub.findChild(QWidget, "label_import_progress")
            if progress_label is not None:
                progress_label.setText(f"转换进度：准备导入 {len(jobs)} 类数据")
            labels = "、".join(job["label"] for job in jobs)
            append_main_log(main_window,
                f"—— 导入到 LocalData ——\n数据项：{labels}\n"
                f"转换区间：{start_s} ~ {end_s}\n最大标的数：{max_symbols or '不限制'}\n"
                f"模式：{'强制覆盖' if force_overwrite else '跳过已完整覆盖月份'}")

            worker = _LocalDataImportWorker(jobs, start_s, end_s, max_symbols, force_overwrite)
            thread = QThread(sub)
            worker.moveToThread(thread)
            relay = _LocalImportLogRelay(main_window, import_btn, progress_label, main_window)
            thread.started.connect(worker.run)
            worker.progress.connect(relay.on_progress, Qt.ConnectionType.QueuedConnection)
            worker.finished.connect(relay.on_finished, Qt.ConnectionType.QueuedConnection)
            worker.stock_progress.connect(relay.on_stock_progress, Qt.ConnectionType.QueuedConnection)
            worker.finished.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(thread.deleteLater)
            setattr(sub, "_localdata_import_thread", thread)
            setattr(sub, "_localdata_import_worker", worker)
            setattr(sub, "_localdata_import_relay", relay)
            stop = sub.findChild(QPushButton, "pushButton_stop_import")
            if stop is not None:
                stop.setEnabled(True)
                worker.finished.connect(lambda *_: stop.setEnabled(False))
            thread.start()

        stop_btn = sub.findChild(QPushButton, "pushButton_stop_import")
        if stop_btn is not None:
            stop_btn.setEnabled(False)
            def stop_import():
                worker = getattr(sub, "_localdata_import_worker", None)
                if worker is not None:
                    worker.cancel_event.set()
                    label = sub.findChild(QWidget, "label_import_progress")
                    label.setText("正在停止：等待当前数据库操作完成…")
            stop_btn.clicked.connect(stop_import)
        import_btn.clicked.connect(on_local_import_clicked)
    sub._prepare_dialog_wired = True
