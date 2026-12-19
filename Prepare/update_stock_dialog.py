# -*- coding: utf-8 -*-
"""
UpdateStock 子窗口：本地数据转换、导入进度与库存统计。
"""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QDate, QObject, QThread, Qt, Signal, Slot, QTimer
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateEdit, QFileDialog,
                               QLineEdit, QPushButton, QWidget)

from qmt_service import get_local_datadir

from quant.data.sw_index_pack import ROOT as PACK_ROOT
from .main_window_log import append_main_log, set_main_log_text
from quant.data.localdata_config import load_localdata_ui_config, save_localdata_ui_config


# Existing local snapshots can still be imported without the retired downloader.
INDEX_MEMBERS_ROOT = Path(r"E:\01_StockOrignData\A股分钟数据\A股_分时数据_指数\指数股票列表")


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
                 max_symbols: int | None, force_overwrite: bool = False, fast_minutes: bool = False) -> None:
        super().__init__()
        self.jobs, self.start, self.end = jobs, start, end
        self.max_symbols = max_symbols
        self.fast_minutes = fast_minutes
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
            partition_paths: list[str] = []
            batch_ids: list[str] = []
            errors: list[str] = []
            notes = []
            successful_jobs = 0
            daily_symbols = []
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
                        daily_symbols = result.get('symbols', [])
                    elif kind == "t_adj_factor":
                        from quant.data.localdata_adj_factors import import_factors, standalone_factor_symbols
                        if job.get("scope") == "standalone":
                            daily_symbols = standalone_factor_symbols(path, self.max_symbols)
                        if not daily_symbols:
                            raise ValueError('没有成功导入或已覆盖的日线标的可补因子')
                        result = import_factors(path, daily_symbols, self.start, self.end,
                                                self.force_overwrite, self.progress.emit)
                    elif kind == "trade_basics":
                        from quant.data.trade_basics import import_trade_basics
                        result = import_trade_basics(path, self.start, self.end, self.max_symbols,
                                                     self.force_overwrite, self.progress.emit)
                    elif kind == "sw_pack":
                        from quant.data.sw_index_pack import import_package
                        result = import_package(path, full=job.get("scope") == "all", progress=self.progress.emit)
                    elif kind == "index_members":
                        from quant.data.localdata_import import import_index_member_snapshots
                        result = import_index_member_snapshots(path, progress=self.progress.emit)
                    elif kind == "stock_master":
                        result = import_t_stock_master(path)
                    elif kind == "calendar":
                        result = import_t_trading_calendar(path)
                    elif kind == "t_delisted_minute":
                        from quant.data.localdata_import import import_t_delisted_minutes
                        if batch_ids:
                            partition_paths.extend(publish_import_batches(batch_ids, progress=self.progress.emit)["paths"])
                            batch_ids.clear()
                        result = import_t_delisted_minutes(self.start, self.end, path, self.progress.emit,
                                                          self.max_symbols, self.stock_progress.emit)
                        partition_paths.extend(result["published"]["paths"])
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
                                                 engine="cpu" if self.fast_minutes else "legacy",
                                                 progress=self.progress.emit, max_symbols=self.max_symbols,
                                                 selected_symbols=selected, stock_progress=self.stock_progress.emit,
                                                 skip_existing=skip_existing)
                                 for year in years]
                        result = {"rows_written": sum(p.get("rows_written", 0) for p in parts),
                                  "files": sum(p.get("files", 0) for p in parts),
                                  "skipped_existing": sum(p.get("skipped_existing", 0) for p in parts),
                                  "batches": [p["batch"] for p in parts if p.get("batch") and "published" not in p],
                                  "paths": [f for p in parts for f in p.get("published", {}).get("paths", [])],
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
                    partition_paths.extend(result.get("paths", []))
                    if "published" not in result:
                        batch_ids.extend(result.get("batches") or ([result["batch"]] if result.get("batch") else []))
                    if result.get("status") == "partial_success":
                        notes.append(f"{job['label']}：{result['message']}")
                        successful_jobs += 1
                    elif result.get("status", "completed") != "completed":
                        errors.append(f"{job['label']} 状态：{result.get('status')}")
                    else:
                        successful_jobs += 1
                except Exception as exc:
                    errors.append(f"{job['label']}：{type(exc).__name__}: {exc}")

            if batch_ids:
                published = publish_import_batches(batch_ids, progress=self.progress.emit)
                partition_paths.extend(published["paths"])
            status = "completed" if not errors else "completed_with_errors"
            partial = bool(notes or errors) and successful_jobs > 0
            if partial: status = 'partial_success'
            ok = not errors and not partial and successful_jobs > 0
            summary = (
                f"LocalData 导入{'部分成功' if partial else '完成' if ok else '结束，但存在错误或没有可导入内容'}："
                f"{totals['rows_written']:,} 行，处理 {totals['files']:,} 个源文件，"
                f"跳过已覆盖 {totals['skipped_existing']:,} 个标的文件。\n"
                f"数据库：E:/03_back_test_data/LocalData/market.duckdb\n"
                f"日期分片文件：{', '.join(partition_paths) or '没有生成'}\n"
                f"状态：{status}"
                + ("\n" + "\n".join(notes) if notes else "")
                + ("\n错误：\n" + "\n".join(errors) if errors else "")
            )
            self.finished.emit(ok, summary)
        except ImportCancelled:
            self.finished.emit(False, "已停止解析；已提交数据保留，未完成部分可重新导入。")
        except Exception as exc:
            self.finished.emit(False, f"{type(exc).__name__}: {exc}")
        finally:
            _cancel_context.event = None


class _LocalImportLogRelay(QObject):
    def __init__(self, main_window: QWidget, update_btn: QPushButton, progress_label: QWidget,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._main_window = main_window
        self._update_btn = update_btn
        self._progress_label = progress_label
        self._stock_progress_text = ""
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
        self._pending_lines.append(line)
        if self._progress_label is None:
            return
        phase = ""
        if line.startswith("开始导入 "):
            phase = line
        elif line.startswith(("Parquet 分片 ", "Parquet 发布：")):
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
        partial = summary.startswith("LocalData 导入部分成功")
        append_main_log(self._main_window, summary if ok or partial else f"LocalData 导入失败:\n{summary}")
        self._progress_label.setText("转换进度：部分成功，详情见主窗口日志" if partial else "转换进度：已完成，剩余 0 个" if ok else ("转换进度：已停止" if "已停止解析" in summary else "转换进度：导入失败"))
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


def wire_update_stock_dialog(sub: QWidget, main_window: QWidget) -> None:
    """Initialize the LocalData controls and connect their actions once."""
    if getattr(sub, "_prepare_dialog_wired", False):
        if hasattr(sub, "_coverage_panel") and not sub.isVisible():
            sub._coverage_panel.reload()
        return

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
    fast_minutes = sub.findChild(QCheckBox, "checkBox_fast_equity_minutes")
    overwrite_checkbox = sub.findChild(QCheckBox, "checkBox_force_overwrite")
    path_rows = [
        ("q_daily", "QMT日线", "folder"),
        ("t_daily", "T每日指标", "folder"),
        ("stock_master", "股票列表", "file"),
        ("calendar", "交易日历", "file"),
        ("t_equity_minute", "T股票分钟", "folder"),
        ("t_delisted_minute", "T退市股票分钟补缺", "folder"),
        ("t_index_minute", "T指数分钟", "folder"),
        ("market_stat", "市场统计分钟", "folder"),
        ("sector", "行业概念板块分钟", "folder"),
        ("index_members", "指数股票列表", "folder"),
        ("trade_basics", "T停复牌 / 涨跌停价", "folder"),
        ("sw_pack", "申万行业 / 大盘指数资料包", "folder"),
    ]
    if (import_btn is not None and convert_start is not None and convert_end is not None
            and max_symbols_edit is not None and overwrite_checkbox is not None):
        from quant.data.localdata_import import (T_DAILY_ROOT, T_DAILY_BASE, T_MINUTE_ROOT, T_DELISTED_MINUTE_ROOT,
            T_INDEX_MINUTE_ROOT, T_MARKET_STAT_MINUTE_ROOT, T_SECTOR_MINUTE_ROOT)
        defaults = {
            "q_daily": str(get_local_datadir()),
            "t_daily": str(T_DAILY_ROOT),
            "stock_master": str(T_DAILY_BASE / "股票列表.csv"),
            "calendar": str(T_DAILY_BASE / "交易日历.csv"),
            "t_equity_minute": str(T_MINUTE_ROOT),
            "t_delisted_minute": str(T_DELISTED_MINUTE_ROOT),
            "t_index_minute": str(T_INDEX_MINUTE_ROOT),
            "market_stat": str(T_MARKET_STAT_MINUTE_ROOT),
            "sector": str(T_SECTOR_MINUTE_ROOT),
            "index_members": str(INDEX_MEMBERS_ROOT),
            "sw_pack": str(PACK_ROOT),
            "trade_basics": str(PACK_ROOT.parent / "A股交易基础数据"),
        }
        max_symbols_edit.setValidator(QIntValidator(0, 100_000, max_symbols_edit))

        pack_scope = sub.findChild(QComboBox, "combo_pack_scope")
        pack_scope.setCurrentIndex(int(bool(load_localdata_ui_config().get('pack_full', False))))
        preview_button = sub.findChild(QPushButton, 'button_pack_preview')
        def start_pack_preview():
            from quant.data.sw_index_pack import preview
            field = sub.findChild(QLineEdit, 'lineEdit_path_sw_pack')
            executor = ThreadPoolExecutor(max_workers=1)
            future = executor.submit(preview, field.text().strip(), pack_scope.currentIndex()==1)
            preview_button.setEnabled(False)
            timer = QTimer(sub)
            def poll():
                if not future.done(): return
                timer.stop(); timer.deleteLater(); executor.shutdown(wait=False)
                preview_button.setEnabled(True)
                try: text = future.result()
                except Exception as exc: text = f'扫描失败：{exc}'
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.information(sub,'申万行业 / 大盘指数资料包',text)
            timer.timeout.connect(poll); timer.start(200)
        preview_button.clicked.connect(start_pack_preview)

        adj_checkbox = sub.findChild(QCheckBox, "checkBox_daily_adj_factor")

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
                "daily_adj_factor": adj_checkbox.isChecked(),
                "force_overwrite": overwrite_checkbox.isChecked(),
                "pack_full": pack_scope.currentIndex()==1,
                "fast_equity_minutes": bool(fast_minutes and fast_minutes.isChecked()),
            })
            save_localdata_ui_config(cfg)

        cfg = load_localdata_ui_config()
        for field, key, fallback in ((convert_start, "convert_start", QDate(2023, 1, 1)),
                                     (convert_end, "convert_end", QDate(2023, 12, 31))):
            saved = QDate.fromString(str(cfg.get(key, "")), "yyyyMMdd")
            field.setDate(saved if saved.isValid() else fallback)
        adj_checkbox.setChecked(bool(cfg.get("daily_adj_factor", False)))
        saved_max = cfg.get("max_symbols", 0)
        max_symbols_edit.setText(str(saved_max if isinstance(saved_max, int) and saved_max >= 0 else 0))
        overwrite_checkbox.setChecked(bool(cfg.get("force_overwrite", False)))
        pack_scope.currentIndexChanged.connect(persist_localdata_preferences)
        if fast_minutes is not None:
            fast_minutes.setChecked(bool(cfg.get("fast_equity_minutes", False)))
            fast_minutes.toggled.connect(persist_localdata_preferences)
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

            def mark_mismatch(value, field=path_edit, kind=key):
                from quant.data.localdata_import import validate_minute_path
                try:
                    validate_minute_path(kind, value)
                except ValueError as exc:
                    field.setStyleSheet("background:#ffe3df;color:#942217")
                    field.setToolTip(str(exc))
                else:
                    field.setStyleSheet("")
                    field.setToolTip("")

            path_edit.textChanged.connect(mark_mismatch)
            mark_mismatch(path_edit.text())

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
        adj_checkbox.toggled.connect(persist_localdata_preferences)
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

        from .coverage_panel import CoveragePanel
        sub._coverage_panel = CoveragePanel(sub, convert_start)

        def on_local_import_clicked() -> None:
            start_s = convert_start.date().toString("yyyyMMdd")
            end_s = convert_end.date().toString("yyyyMMdd")
            jobs = []
            for key, label, mode in path_rows:
                checkbox = sub.findChild(QCheckBox, f"checkBox_import_{key}")
                selected = checkbox is not None and checkbox.isChecked()
                with_factor = key == "t_daily" and adj_checkbox.isChecked()
                if not (selected or with_factor):
                    continue
                edit = sub.findChild(QLineEdit, f"lineEdit_path_{key}")
                value = Path(edit.text().strip()) if edit and edit.text().strip() else None
                if value is None or not value.exists() or (mode == "file" and not value.is_file()) \
                        or (mode == "folder" and not value.is_dir()):
                    append_main_log(main_window, f"{label}路径无效，请重新选择：{value or '(空)'}")
                    return
                from quant.data.localdata_import import validate_minute_path
                try:
                    validate_minute_path(key, value, start_s, end_s)
                except ValueError as exc:
                    from PySide6.QtWidgets import QMessageBox
                    QMessageBox.warning(sub, "请检查导入目录", str(exc))
                    return
                if selected:
                    jobs.append({"kind": key, "label": label, "path": str(value),
                                 "scope": "all" if key == "sw_pack" and pack_scope.currentIndex()==1 else "essential"})
                if with_factor:
                    from quant.data.localdata_adj_factors import factor_root
                    try:
                        factor_root(value)
                    except FileNotFoundError as exc:
                        append_main_log(main_window, str(exc)); return
                    jobs.append({'kind':'t_adj_factor', 'path':str(value), 'label':'前复权因子',
                                 'scope':'with_daily' if selected else 'standalone'})
            if not jobs:
                append_main_log(main_window, "请先勾选至少一项要导入的数据，并检查对应路径。")
                return
            if start_s > end_s and any(job["kind"] not in ("index_members", "sw_pack") for job in jobs):
                append_main_log(main_window, "转换起始日期不能晚于转换终止日期，请修改。")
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
            mode_label = '强制覆盖' if force_overwrite else '跳过已完整覆盖月份'
            if [job['kind'] for job in jobs] == ['t_adj_factor']:
                mode_label = ('更新已有因子' if force_overwrite else '只补缺少的因子') + '，不写入日线行情'
            append_main_log(main_window,
                f"—— 导入到 LocalData ——\n数据项：{labels}\n"
                f"转换区间：{start_s} ~ {end_s}\n最大标的数：{max_symbols or '不限制'}\n"
                f"模式：{mode_label}")

            worker = _LocalDataImportWorker(jobs, start_s, end_s, max_symbols, force_overwrite,
                                            bool(fast_minutes and fast_minutes.isChecked()))
            thread = QThread(sub)
            worker.moveToThread(thread)
            relay = _LocalImportLogRelay(main_window, import_btn, progress_label, main_window)
            thread.started.connect(worker.run)
            worker.progress.connect(relay.on_progress, Qt.ConnectionType.QueuedConnection)
            worker.finished.connect(relay.on_finished, Qt.ConnectionType.QueuedConnection)
            thread.finished.connect(sub._coverage_panel.reload)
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
