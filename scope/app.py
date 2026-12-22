"""主窗口：每个字段一个子图，共享时间轴的实时波形显示。"""

import csv
import sys
import time
from collections import deque
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets
import serial.tools.list_ports

from . import config as cfgmod
from .source import SerialSource, MockSource

COLORS = ["#4c9aff", "#ff9f43", "#2ecc71", "#e74c3c", "#9b59b6", "#1abc9c"]
CURSOR_COLORS = ("#ffd166", "#06d6a0")
INFO_NORMAL = "background: #101418; color: #c8d0d8; padding: 3px 6px;"
INFO_ERROR = "background: #101418; color: #ff5555; padding: 3px 6px;"

class AxisOnlyWheelViewBox(pg.ViewBox):
    def wheelEvent(self, ev, axis=None):
        super().wheelEvent(ev, 1 if axis is None else axis)

class ScopeWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg_path: str):
        super().__init__()
        self.cfg_path = cfg_path
        self.cfg = cfgmod.load(cfg_path)
        self.source = None
        self.capturing = False
        self._ready_notified = False
        self.plots = {}
        self.curves = {}
        self.buffers = {}
        self.times = deque(maxlen=300000)
        self.lost = 0
        self._last_count = None
        self._info_err = False
        self._lost_points = {}  # 记录每个通道的丢包位置 (x_idx)

        self.resize(1100, 640)
        pg.setConfigOptions(antialias=False, background="#101418", foreground="#c8d0d8")

        central = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addLayout(self._build_toolbar())

        self.splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(7)
        layout.addWidget(self.splitter, 1)

        self.lbl_info = QtWidgets.QLabel("")
        self.lbl_info.setStyleSheet(INFO_NORMAL)
        layout.addWidget(self.lbl_info)

        self.setCentralWidget(central)
        self.status = self.statusBar()
        self.lbl_cursor = QtWidgets.QLabel()
        self.status.addPermanentWidget(self.lbl_cursor)
        self.visible = {name: True for name in self.cfg.display}
        
        self._build_curves()
        self._init_hover()
        self._update_title()

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._update)
        self.timer.start(33)
        
        self._port_timer = QtCore.QTimer(self)
        self._port_timer.timeout.connect(self._check_port_changes)
        self._port_timer.start(1000)

    def _build_toolbar(self):
        bar = QtWidgets.QHBoxLayout()

        self.btn_start = QtWidgets.QPushButton("开始采集")
        self.btn_start.setMinimumWidth(100)
        self.btn_start.clicked.connect(self._toggle)
        bar.addWidget(self.btn_start)

        self.btn_clear = QtWidgets.QPushButton("清空")
        self.btn_clear.clicked.connect(self._clear)
        bar.addWidget(self.btn_clear)

        self.btn_export = QtWidgets.QPushButton("导出 CSV")
        self.btn_export.clicked.connect(self._export_csv)
        bar.addWidget(self.btn_export)

        self.btn_load = QtWidgets.QPushButton("加载 CSV")
        self.btn_load.setStyleSheet("color: #2ecc71;")
        self.btn_load.clicked.connect(self._load_csv)
        bar.addWidget(self.btn_load)

        bar.addSpacing(12)
        bar.addWidget(QtWidgets.QLabel("数据源"))
        self.combo_source = QtWidgets.QComboBox()
        self.combo_source.addItems(["串口设备", "模拟数据"])
        self.combo_source.currentIndexChanged.connect(self._on_source_changed)
        bar.addWidget(self.combo_source)

        bar.addSpacing(6)
        bar.addWidget(QtWidgets.QLabel("端口"))
        self.combo_port = QtWidgets.QComboBox()
        self._refresh_ports()
        bar.addWidget(self.combo_port)

        self.btn_refresh = QtWidgets.QPushButton("刷新")
        self.btn_refresh.clicked.connect(self._refresh_ports)
        bar.addWidget(self.btn_refresh)

        bar.addSpacing(6)
        bar.addWidget(QtWidgets.QLabel("波特率"))
        self.spin_baud = QtWidgets.QSpinBox()
        self.spin_baud.setRange(300, 25_000_000)
        self.spin_baud.setSingleStep(1000)
        self.spin_baud.setMinimumWidth(96)
        self.spin_baud.setValue(int(self.cfg.uart_baud))
        bar.addWidget(self.spin_baud)

        bar.addSpacing(12)
        self.chk_crc = QtWidgets.QCheckBox("CRC 校验")
        self.chk_crc.setChecked(bool(self.cfg.crc_check))
        self.chk_crc.setVisible(any(f.crc for f in self.cfg.fields))
        self.chk_crc.toggled.connect(self._on_crc_toggled)
        bar.addWidget(self.chk_crc)

        bar.addSpacing(12)
        bar.addWidget(QtWidgets.QLabel("波形"))
        self.combo_trace = QtWidgets.QComboBox()
        self.combo_trace.addItem("点+线", "both")
        self.combo_trace.addItem("仅点", "points")
        self.combo_trace.addItem("仅线", "lines")
        self.combo_trace.currentIndexChanged.connect(self._apply_trace_style)
        bar.addWidget(self.combo_trace)

        bar.addSpacing(12)
        bar.addWidget(QtWidgets.QLabel("显示窗口"))
        self.spin_window = QtWidgets.QDoubleSpinBox()
        self.spin_window.setRange(0.5, 120.0)
        self.spin_window.setValue(5.0)
        self.spin_window.setSuffix(" s")
        bar.addWidget(self.spin_window)

        self.chk_scroll = QtWidgets.QCheckBox("自动滚屏")
        self.chk_scroll.setChecked(True)
        bar.addWidget(self.chk_scroll)

        bar.addSpacing(12)
        self.chk_time_cursor = QtWidgets.QCheckBox("时间游标")
        self.chk_time_cursor.toggled.connect(self._apply_cursors)
        bar.addWidget(self.chk_time_cursor)

        self.chk_amp_cursor = QtWidgets.QCheckBox("幅度游标")
        self.chk_amp_cursor.toggled.connect(self._apply_cursors)
        bar.addWidget(self.chk_amp_cursor)

        bar.addSpacing(12)
        self.btn_channels = QtWidgets.QToolButton()
        self.btn_channels.setText("显示通道")
        self.btn_channels.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu_channels = QtWidgets.QMenu(self.btn_channels)
        self.btn_channels.setMenu(self.menu_channels)
        bar.addWidget(self.btn_channels)

        bar.addStretch(1)
        return bar

    def _refresh_ports(self):
        current_port = self.combo_port.currentData()
        self.combo_port.clear()
        ports = serial.tools.list_ports.comports()
        for p in sorted(ports, key=lambda x: x.device):
            self.combo_port.addItem(f"{p.device} - {p.description}", p.device)
        if current_port:
            idx = self.combo_port.findData(current_port)
            if idx >= 0:
                self.combo_port.setCurrentIndex(idx)

    def _check_port_changes(self):
        current_items = [self.combo_port.itemText(i) for i in range(self.combo_port.count())]
        ports = serial.tools.list_ports.comports()
        latest_items = [f"{p.device} - {p.description}" for p in sorted(ports, key=lambda x: x.device)]
        if current_items != latest_items:
            self._refresh_ports()
            self.status.showMessage("检测到串口设备变化，已更新列表", 3000)

    def _build_curves(self):
        while self.splitter.count():
            widget = self.splitter.widget(0)
            widget.setParent(None)
            widget.deleteLater()
        self.plots = {}
        self.plot_widgets = {}
        self.curves = {}
        self.lost_marks = {}
        self.buffers = {}
        self._vlines = {}
        self._hover_dots = {}
        self._time_lines = {}
        self._amp_lines = {}
        self._hover_proxies = []
        self._time_placed = False
        self._amp_placed = set()
        self._syncing = False
        self._active_name = self.cfg.display[0] if self.cfg.display else None
        self.times.clear()

        root = None
        for i, name in enumerate(self.cfg.display):
            field = self.cfg.field(name)
            widget = pg.GraphicsLayoutWidget()
            widget.setMinimumHeight(38)
            plot = widget.addPlot(viewBox=AxisOnlyWheelViewBox())
            plot.showGrid(x=True, y=True, alpha=0.25)
            title = field.label or name
            if field.unit:
                title = f"{title} ({field.unit})"
            plot.setLabel("left", title)
            plot.getAxis("left").setWidth(72)
            plot.setMenuEnabled(False)

            if root is None:
                root = plot
                plot.setLabel("bottom", "时间", units="s")
            else:
                plot.setXLink(root)
                plot.getAxis("bottom").setStyle(showValues=False)

            color = COLORS[i % len(COLORS)]
            curve = plot.plot(pen=pg.mkPen(color, width=1.6))
            vline = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#7a8898", width=1, style=QtCore.Qt.DashLine))
            vline.setVisible(False)
            plot.addItem(vline, ignoreBounds=True)
            
            # 丢包标记 (红色 X)
            lost_item = pg.ScatterPlotItem(size=12, pen=pg.mkPen('#ff0033', width=2), brush=pg.mkBrush('#ff0033'), symbol='x')
            plot.addItem(lost_item, ignoreBounds=True)

            self.plots[name] = plot
            self.plot_widgets[name] = widget
            self.curves[name] = curve
            self.lost_marks[name] = lost_item
            self.buffers[name] = deque(maxlen=300000)
            self._vlines[name] = vline

            dot = pg.ScatterPlotItem(size=9, pen=pg.mkPen("#0b0f13", width=1.4), brush=pg.mkBrush(color))
            dot.setVisible(False)
            plot.addItem(dot, ignoreBounds=True)
            self._hover_dots[name] = dot

            time_lines = []
            for c in CURSOR_COLORS:
                line = pg.InfiniteLine(angle=90, movable=True, pen=pg.mkPen(c, width=1.2), hoverPen=pg.mkPen(c, width=2.6))
                line.setVisible(False)
                line.sigPositionChanged.connect(self._on_time_cursor_moved)
                line.sigPositionChangeFinished.connect(self._on_time_cursor_finished)
                plot.addItem(line, ignoreBounds=True)
                time_lines.append(line)
            self._time_lines[name] = time_lines

            amp_lines = []
            for c in CURSOR_COLORS:
                line = pg.InfiniteLine(angle=0, movable=True, pen=pg.mkPen(c, width=1.2), hoverPen=pg.mkPen(c, width=2.6))
                line.setVisible(False)
                line.sigPositionChanged.connect(self._on_amp_cursor_moved)
                line.sigPositionChangeFinished.connect(self._on_amp_cursor_finished)
                plot.addItem(line, ignoreBounds=True)
                amp_lines.append(line)
            self._amp_lines[name] = amp_lines

            self._hover_proxies.append(pg.SignalProxy(widget.scene().sigMouseMoved, rateLimit=60, slot=lambda evt, n=name: self._on_mouse_moved(evt, n)))
            self.splitter.addWidget(widget)

        self._fill_channel_menu()
        self._apply_visibility()
        if self.splitter.count() > 0:
            self.splitter.setSizes([100] * self.splitter.count())
        self._apply_trace_style()

    def _fill_channel_menu(self):
        self.menu_channels.clear()
        for name in self.cfg.display:
            field = self.cfg.field(name)
            action = self.menu_channels.addAction(field.label or name)
            action.setCheckable(True)
            action.setChecked(self.visible.get(name, True))
            action.toggled.connect(lambda checked, n=name: self._set_channel_visible(n, checked))

    def _set_channel_visible(self, name, checked):
        self.visible[name] = checked
        self._apply_visibility()
        self._hide_hover()

    def _apply_visibility(self):
        for name, widget in self.plot_widgets.items():
            widget.setVisible(self.visible.get(name, True))
        self._relink_axes()

    def _visible_names(self):
        return [n for n in self.cfg.display if self.visible.get(n, True)]

    def _first_visible_plot(self):
        names = self._visible_names()
        if names:
            return self.plots[names[0]]
        return next(iter(self.plots.values()))

    def _relink_axes(self):
        names = self._visible_names()
        if not names:
            return
        root = self.plots[names[0]]
        root.setLabel("bottom", "时间", units="s")
        root.getAxis("bottom").setStyle(showValues=True)
        for name in names[1:]:
            plot = self.plots[name]
            plot.setXLink(root)
            plot.setLabel("bottom", None)
            plot.getAxis("bottom").setStyle(showValues=False)
        for name in self.cfg.display:
            if name not in names:
                self.plots[name].setXLink(None)
        if self._active_name not in names:
            self._active_name = names[0]
        self._apply_cursors()

    def _apply_trace_style(self):
        mode = self.combo_trace.currentData()
        for i, curve in enumerate(self.curves.values()):
            color = COLORS[i % len(COLORS)]
            curve.setPen(pg.mkPen(color, width=1.6) if mode in ("both", "lines") else None)
            curve.setSymbol("o" if mode in ("both", "points") else None)
            curve.setSymbolSize(5)
            curve.setSymbolBrush(pg.mkBrush(color))
            curve.setSymbolPen(None)

    def _init_hover(self):
        self._x_cache = np.empty(0)
        self._y_cache = {name: np.empty(0) for name in self.cfg.display}
        self._hover_name = None
        self._hover_idx = None
        self._tip = QtWidgets.QLabel(self)
        self._tip.setStyleSheet("background: rgba(16,20,24,235); color: #e6edf3; border: 1px solid #3a4652; border-radius: 3px; padding: 3px 7px;")
        self._tip.hide()

    def _on_mouse_moved(self, evt, name):
        pos = evt[0]
        if not self.times or self._x_cache.size == 0:
            self._hide_hover()
            return
        plot = self.plots.get(name)
        if plot is None or not plot.vb.sceneBoundingRect().contains(pos):
            self._hide_hover()
            return
        xv = plot.vb.mapSceneToView(pos).x()
        idx = self._nearest_index(self._x_cache, xv, True)
        self._set_active_plot(name)
        if (self._tip.isVisible() and name == self._hover_name and idx == self._hover_idx):
            return
        self._hover_name = name
        self._hover_idx = idx
        self._show_hover()

    def _show_hover(self):
        name, idx = self._hover_name, self._hover_idx
        if name is None or idx is None or idx < 0:
            return
        x = self._x_cache
        y = self._y_cache.get(name)
        if y is None or idx >= x.size or idx >= y.size:
            self._hide_hover()
            return
        xv, yv = float(x[idx]), float(y[idx])
        for line in self._vlines.values():
            line.setPos(xv)
            line.setVisible(True)
        for key, dot in self._hover_dots.items():
            if key == name:
                dot.setData([xv], [yv])
                dot.setVisible(True)
            else:
                dot.setVisible(False)
        field = self.cfg.field(name)
        title = field.label or name
        unit = f" {field.unit}" if field.unit else ""
        self._tip.setText(f"序号 {idx}    t={xv:.6f} s\n{title} = {yv:.6g}{unit}")
        self._tip.adjustSize()
        self._move_tip_to_point(xv, yv)

    def _move_tip_to_point(self, xv, yv):
        name = self._hover_name
        widget = self.plot_widgets[name]
        plot = self.plots[name]
        local = widget.mapFromScene(plot.vb.mapViewToScene(QtCore.QPointF(xv, yv)))
        anchor = widget.mapTo(self, local)
        tw, th = self._tip.width(), self._tip.height()
        margin = 14
        tx = anchor.x() + margin
        ty = anchor.y() - th - margin
        if tx + tw > self.width():
            tx = anchor.x() - tw - margin
        if ty < 0:
            ty = anchor.y() + margin
        if ty + th > self.height():
            ty = self.height() - th - 2
        self._tip.move(max(0, tx), max(0, ty))
        self._tip.raise_()
        self._tip.show()

    def _hide_hover(self):
        if self._tip.isVisible():
            self._tip.hide()
        for line in self._vlines.values():
            line.setVisible(False)
        for dot in self._hover_dots.values():
            if dot.isVisible():
                dot.setVisible(False)
        self._hover_name = None
        self._hover_idx = None

    def _set_active_plot(self, name):
        if name == self._active_name or name not in self._amp_lines:
            return
        if self.chk_amp_cursor.isChecked():
            for line in self._amp_lines.get(self._active_name, ()):
                line.setVisible(False)
        self._active_name = name
        self._apply_cursors()

    def _apply_cursors(self, *_args):
        show_time = self.chk_time_cursor.isChecked()
        show_amp = self.chk_amp_cursor.isChecked()
        if show_time and not self._time_placed:
            self._place_time_cursors()
        for lines in self._time_lines.values():
            for line in lines:
                line.setVisible(show_time)
        if show_amp and self._active_name not in self._amp_placed:
            self._place_amp_cursors()
        for name, lines in self._amp_lines.items():
            visible = show_amp and name == self._active_name
            for line in lines:
                line.setVisible(visible)
        self._update_cursor_label()

    def _place_time_cursors(self):
        if not self._time_lines:
            return False
        first = self._first_visible_plot()
        (x0, x1), _ = first.vb.viewRange()
        if x1 - x0 <= 0:
            return False
        x = self._x_cache
        snapped = x.size >= 2
        if snapped:
            i1 = self._nearest_index(x, x0 + (x1 - x0) / 3.0, True)
            i2 = self._nearest_index(x, x0 + (x1 - x0) * 2.0 / 3.0, True)
            values = (float(x[i1]), float(x[i2]))
        else:
            values = (x0 + (x1 - x0) / 3.0, x0 + (x1 - x0) * 2.0 / 3.0)
        self._syncing = True
        for lines in self._time_lines.values():
            lines[0].setValue(values[0])
            lines[1].setValue(values[1])
        self._syncing = False
        self._time_placed = snapped
        return True

    def _place_amp_cursors(self):
        name = self._active_name
        if name not in self._amp_lines:
            return False
        _, (y0, y1) = self.plots[name].vb.viewRange()
        if y1 - y0 <= 0:
            return False
        y = self._y_cache.get(name, np.empty(0))
        snapped = y.size > 0
        if snapped:
            i1 = self._nearest_index(y, y0 + (y1 - y0) / 3.0)
            i2 = self._nearest_index(y, y0 + (y1 - y0) * 2.0 / 3.0)
            values = (float(y[i1]), float(y[i2]))
        else:
            values = (y0 + (y1 - y0) / 3.0, y0 + (y1 - y0) * 2.0 / 3.0)
        lines = self._amp_lines[name]
        self._syncing = True
        lines[0].setValue(values[0])
        lines[1].setValue(values[1])
        self._syncing = False
        if snapped:
            self._amp_placed.add(name)
        return True

    def _time_cursor_index(self, line):
        for lines in self._time_lines.values():
            if line is lines[0]: return 0
            if line is lines[1]: return 1
        return None

    def _set_time_cursor(self, which, value):
        self._syncing = True
        for lines in self._time_lines.values():
            lines[which].setValue(value)
        self._syncing = False

    def _on_time_cursor_moved(self, line):
        if self._syncing: return
        which = self._time_cursor_index(line)
        if which is None: return
        self._set_time_cursor(which, line.value())
        self._update_cursor_label()

    def _on_time_cursor_finished(self, line):
        if self._syncing: return
        which = self._time_cursor_index(line)
        if which is None: return
        if self._x_cache.size:
            idx = self._nearest_index(self._x_cache, line.value(), True)
            self._set_time_cursor(which, float(self._x_cache[idx]))
            self._time_placed = True
        self._update_cursor_label()

    def _on_amp_cursor_moved(self, _line):
        if not self._syncing:
            self._update_cursor_label()

    def _on_amp_cursor_finished(self, line):
        if self._syncing: return
        name = self._active_name
        y = self._y_cache.get(name)
        if y is not None and y.size:
            idx = self._nearest_index(y, line.value())
            self._syncing = True
            line.setValue(float(y[idx]))
            self._syncing = False
            self._amp_placed.add(name)
        self._update_cursor_label()

    @staticmethod
    def _nearest_index(values, target, ordered=False):
        if values.size == 0: return -1
        if ordered:
            idx = int(np.searchsorted(values, target))
            if idx >= values.size: return values.size - 1
            if idx > 0 and abs(values[idx - 1] - target) < abs(values[idx] - target): return idx - 1
            return idx
        return int(np.abs(values - target).argmin())

    @staticmethod
    def _fmt_span(dt):
        if dt < 1e-6: return f"{dt * 1e9:.2f} ns"
        if dt < 1e-3: return f"{dt * 1e6:.3f} us"
        if dt < 1.0: return f"{dt * 1e3:.4f} ms"
        return f"{dt:.6f} s"

    def _update_cursor_label(self):
        parts = []
        if self.chk_time_cursor.isChecked() and self._time_lines:
            lines = next(iter(self._time_lines.values()))
            t1, t2 = lines[0].value(), lines[1].value()
            span = self._fmt_span(abs(t2 - t1))
            if self._x_cache.size:
                i1 = self._nearest_index(self._x_cache, t1, True)
                i2 = self._nearest_index(self._x_cache, t2, True)
                parts.append(f"时间 #{i1} {t1:.6f}s  #{i2} {t2:.6f}s  dt={span}")
            else:
                parts.append(f"时间 t1={t1:.6f}s  t2={t2:.6f}s  dt={span}")
        if self.chk_amp_cursor.isChecked() and self._active_name in self._amp_lines:
            lines = self._amp_lines[self._active_name]
            y1, y2 = lines[0].value(), lines[1].value()
            field = self.cfg.field(self._active_name)
            unit = f" {field.unit}" if field.unit else ""
            parts.append(f"{field.label or self._active_name}: y1={y1:.6g}  y2={y2:.6g}  dy={abs(y2 - y1):.6g}{unit}")
        self.lbl_cursor.setText("    ".join(parts))

    def _update_title(self):
        self.setWindowTitle(f"串口波形采集工具")

    def _on_crc_toggled(self, checked):
        self.cfg.crc_check = bool(checked)
        self.status.showMessage("CRC 校验已开启" if checked else "CRC 校验已关闭（只校验帧头）", 3000)

    def _on_source_changed(self):
        if self.source is not None:
            self._stop_capture()
            self.source.close()
            self.source = None

    def _toggle(self):
        if self.capturing:
            self._stop_capture()
            return

        self._clear()
        self.lost = 0
        self._last_count = None
        self._info_err = False
        self.lbl_info.setStyleSheet(INFO_NORMAL)

        if self.combo_source.currentIndex() == 0:
            port = self.combo_port.currentData()
            if not port:
                self.status.showMessage("未选择有效串口", 3000)
                return
            baud = self.spin_baud.value()
            if self.source is not None:
                self.source.close()
            self.source = SerialSource(self.cfg, port, baud)
        else:
            if self.source is not None:
                self.source.close()
            self.source = MockSource(self.cfg, packet_rate=2000.0)

        self.capturing = True
        self.status.clearMessage()
        self.btn_start.setText("停止采集")

    def _stop_capture(self):
        source = self.source
        if source is None:
            self.capturing = False
            self.btn_start.setText("开始采集")
            return True
        
        source.close()
        self.source = None
        
        self.capturing = False
        self.btn_start.setText("开始采集")
        self.status.showMessage("已停止采集", 3000)
        return True

    def _clear(self):
        self.times.clear()
        self._lost_points.clear()
        for buf in self.buffers.values():
            buf.clear()
        for curve in self.curves.values():
            curve.setData([], [])
        for mark in self.lost_marks.values():
            mark.setData([], [])
        self._x_cache = np.empty(0)
        for name in self._y_cache:
            self._y_cache[name] = np.empty(0)
        self._time_placed = False
        self._amp_placed.clear()
        self._hide_hover()
        self.lost = 0
        self._last_count = None
        if self.source:
            self.source.bad = 0
            self.source.dropped = 0
            self.source.last_error = ""
        self._info_err = False
        self.lbl_info.setStyleSheet(INFO_NORMAL)
        self.lbl_info.setText("")

    def _export_csv(self):
        if not self.times:
            self.status.showMessage("暂无数据可导出", 3000)
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出 CSV", "capture.csv", "CSV 文件 (*.csv)")
        if not path: return
        names = list(self.cfg.display)
        times = list(self.times)
        columns = [list(self.buffers[name]) for name in names]
        rows = min([len(times)] + [len(col) for col in columns])
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as fp:
                writer = csv.writer(fp)
                writer.writerow(["time_s"] + [self.cfg.field(n).label or n for n in names])
                for i in range(rows):
                    writer.writerow([f"{times[i]:.9f}"] + [columns[j][i] for j in range(len(names))])
        except OSError as exc:
            self.status.showMessage(f"导出失败: {exc}", 0)
            return
        self.status.showMessage(f"已导出 {rows} 行到 {path}", 5000)

    def _load_csv(self):
        """加载本地 CSV 文件"""
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "加载 CSV 文件", "", "CSV 文件 (*.csv)")
        if not path: return

        try:
            with open(path, "r", newline="", encoding="utf-8-sig") as fp:
                reader = csv.reader(fp)
                header = next(reader)
                if len(header) < 2 or header[0] != "time_s":
                    raise ValueError("CSV 文件格式不正确或缺少 time_s 列。")
                
                names = list(self.cfg.display)
                col_map = {}
                for n in names:
                    label = self.cfg.field(n).label or n
                    if label in header:
                        col_map[n] = header.index(label)
                    else:
                        raise ValueError(f"CSV 文件中找不到通道: {label}")

                self._stop_capture()
                self._clear()

                count = 0
                for row in reader:
                    if not row: continue
                    try:
                        t = float(row[0])
                        self.times.append(t)
                        for n in names:
                            idx = col_map[n]
                            val = float(row[idx])
                            self.buffers[n].append(val)
                        count += 1
                    except (ValueError, IndexError):
                        continue # 跳过损坏的行

                if count == 0:
                    raise ValueError("CSV 文件中没有可用的有效数据行。")

                self.status.showMessage(f"成功加载 {count} 行数据", 5000)
                self.lbl_info.setText(f"已加载 CSV: {count} 行")

        except Exception as e:
            self._clear()
            QtWidgets.QMessageBox.critical(self, "加载失败", f"读取 CSV 文件时出错:\n{str(e)}")

    def _update(self):
        source = self.source
        if source is None: return

        added = 0
        while added < 50000:
            try:
                pkt = source.queue.get_nowait()
            except Exception:
                break
            
            # 固定 1ms 间隔排列
            t_s = len(self.times) * 0.001
            self.times.append(t_s)

            if self.cfg.counter_field:
                count = int(pkt.values[self.cfg.counter_field]) & 0xFF
                if self._last_count is not None:
                    step = (count - self._last_count) & 0xFF
                    if step > 1:
                        self.lost += step - 1
                        # 在当前包位置标记丢包
                        for name in self.cfg.display:
                            if name not in self._lost_points:
                                self._lost_points[name] = []
                            self._lost_points[name].append(t_s)
                self._last_count = count

            for name in self.cfg.display:
                self.buffers[name].append(pkt.values[name])
            added += 1

        if source.error:
            self._info_err = True
            self.lbl_info.setStyleSheet(INFO_ERROR)
            if self.capturing:
                self._stop_capture()
            return

        self._update_info(source)

        if not self.times: return

        x = np.fromiter(self.times, dtype=np.float64, count=len(self.times))
        self._x_cache = x
        
        for name, curve in self.curves.items():
            y = np.fromiter(self.buffers[name], dtype=np.float64, count=len(self.buffers[name]))
            self._y_cache[name] = y
            curve.setData(x, y)
            
            # 更新丢包标记
            lost_x = self._lost_points.get(name, [])
            if lost_x:
                idx = np.searchsorted(x, np.array(lost_x))
                idx = np.clip(idx, 0, len(y)-1)
                self.lost_marks[name].setData(x[idx], y[idx])
            else:
                self.lost_marks[name].setData([], [])

        if self._tip.isVisible() and self._hover_idx is not None:
            self._show_hover()

        placed = False
        if self.chk_time_cursor.isChecked() and not self._time_placed:
            placed = self._place_time_cursors()
        if self.chk_amp_cursor.isChecked() and self._active_name not in self._amp_placed:
            placed = self._place_amp_cursors() or placed
        if placed:
            self._update_cursor_label()

        root = self._first_visible_plot()
        if self.chk_scroll.isChecked() and self.capturing:
            span = self.spin_window.value()
            root.setXRange(max(x[0], x[-1] - span), x[-1], padding=0)

    def _update_info(self, source):
        info = f"包: {len(self.times)}   丢包: {self.lost}"
        if hasattr(source, 'bad'):
            info += f"   坏帧: {source.bad}   丢弃: {source.dropped}"
            if source.bad and source.last_error:
                info += f"   包错误: {source.last_error}"
        err = bool(getattr(source, "bad", 0) or getattr(source, "dropped", 0) or self.lost)
        if err != self._info_err:
            self._info_err = err
            self.lbl_info.setStyleSheet(INFO_ERROR if err else INFO_NORMAL)
        self.lbl_info.setText(info)

    def closeEvent(self, event):
        if self.source is not None:
            self.source.close()
        super().closeEvent(event)

def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setFont(QtGui.QFont("Microsoft YaHei", 9))
    path = sys.argv[1] if len(sys.argv) > 1 else "config.json"
    win = ScopeWindow(path)
    win.show()
    sys.exit(app.exec())
