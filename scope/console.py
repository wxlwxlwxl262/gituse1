"""串口主控台：功能完整的串口助手，管理收发并控制波形子窗口。"""

import sys
import time
import queue
import threading
import traceback
from collections import deque
from typing import Optional

import serial
import serial.tools.list_ports
from PySide6 import QtCore, QtGui, QtWidgets

try:
    from . import config as cfgmod
    from .source import SerialSource
    from .app import ScopeWindow
except ImportError as e:
    print(f"导入模块失败: {e}")
    print("请确保所有依赖模块已正确安装")
    sys.exit(1)

# --- 校验算法 ---
def calc_checksum(data: bytes) -> bytes:
    s = sum(data) & 0xFF
    return s.to_bytes(1, 'big')

def calc_xor8(data: bytes) -> bytes:
    xor_val = 0
    for b in data:
        xor_val ^= b
    return xor_val.to_bytes(1, 'big')

def calc_add16(data: bytes) -> bytes:
    s = sum(data) & 0xFFFF
    return s.to_bytes(2, 'big')

def calc_crc16_modbus(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc.to_bytes(2, 'little')

def calc_crc16_ccitt(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= (byte << 8)
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc <<= 1
            crc &= 0xFFFF
    return crc.to_bytes(2, 'big')

def calc_crc32(data: bytes) -> bytes:
    import binascii
    crc = binascii.crc32(data) & 0xFFFFFFFF
    return crc.to_bytes(4, 'big')

CHK_FUNCS = {
    "无校验": None,
    "ADD8(累加和)": calc_checksum,
    "XOR8(异或)": calc_xor8,
    "ADD16(累加和16)": calc_add16,
    "CRC16(Modbus)": calc_crc16_modbus,
    "CRC16(CCITT)": calc_crc16_ccitt,
    "CRC32": calc_crc32
}

class ConsoleWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg_path: str):
        try:
            super().__init__()
            print("初始化主窗口...")
            
            self.cfg_path = cfg_path
            self.cfg = cfgmod.load(cfg_path)
            self.settings = QtCore.QSettings("CodeGeeX", "SerialScope")
            
            self.source = None
            self.capturing = False
            self.raw_buffers = deque(maxlen=500000)
            self.recv_timestamps = deque(maxlen=500000)
            
            self.scope_window = None
            self.packet_queue = queue.Queue(maxsize=200000)

            self.resize(900, 700)
            self.setWindowTitle("串口数据主控台")
            
            self._init_ui()
            self._refresh_ports()
            
            self.timer = QtCore.QTimer(self)
            self.timer.timeout.connect(self._poll_data)
            self.timer.start(33)
            
            print("主窗口初始化完成")
        except Exception as e:
            print(f"窗口初始化失败: {e}")
            traceback.print_exc()
            raise

    def _init_ui(self):
        try:
            print("初始化UI...")
            central = QtWidgets.QWidget()
            self.setCentralWidget(central)
            layout = QtWidgets.QVBoxLayout(central)
            layout.setContentsMargins(4, 4, 4, 4)
            layout.setSpacing(4)

            # === 顶部串口配置工具栏 ===
            toolbar = QtWidgets.QHBoxLayout()
            toolbar.addWidget(QtWidgets.QLabel("端口:"))
            self.combo_port = QtWidgets.QComboBox()
            self.combo_port.setMinimumWidth(150)
            toolbar.addWidget(self.combo_port)
            
            self.btn_refresh = QtWidgets.QPushButton("刷新")
            self.btn_refresh.clicked.connect(self._refresh_ports)
            toolbar.addWidget(self.btn_refresh)
            
            toolbar.addSpacing(10)
            toolbar.addWidget(QtWidgets.QLabel("波特率:"))
            self.combo_baud = QtWidgets.QComboBox()
            self.combo_baud.setEditable(True)
            self.combo_baud.setMinimumWidth(100)
            standard_bauds = [300, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1000000, 2000000]
            for b in standard_bauds:
                self.combo_baud.addItem(str(b), b)
            self.combo_baud.addItem("手动输入...", -1)
            
            saved_baud = self.settings.value("baudrate", 115200, type=int)
            idx = self.combo_baud.findData(saved_baud)
            if idx >= 0:
                self.combo_baud.setCurrentIndex(idx)
            else:
                self.combo_baud.setEditText(str(saved_baud))
            toolbar.addWidget(self.combo_baud)
            
            toolbar.addSpacing(5)
            toolbar.addWidget(QtWidgets.QLabel("校验位:"))
            self.combo_parity = QtWidgets.QComboBox()
            self.combo_parity.addItems(["None", "Even", "Odd", "Mark", "Space"])
            toolbar.addWidget(self.combo_parity)
            
            toolbar.addWidget(QtWidgets.QLabel("数据位:"))
            self.combo_data = QtWidgets.QComboBox()
            self.combo_data.addItems(["8", "7", "6", "5"])
            toolbar.addWidget(self.combo_data)
            
            toolbar.addWidget(QtWidgets.QLabel("停止位:"))
            self.combo_stop = QtWidgets.QComboBox()
            self.combo_stop.addItems(["1", "1.5", "2"])
            toolbar.addWidget(self.combo_stop)
            
            toolbar.addSpacing(10)
            self.btn_connect = QtWidgets.QPushButton("打开串口")
            self.btn_connect.setMinimumWidth(100)
            self.btn_connect.clicked.connect(self._toggle_connection)
            toolbar.addWidget(self.btn_connect)
            
            toolbar.addStretch(1)
            
            self.chk_show_scope = QtWidgets.QCheckBox("显示波形窗口")
            self.chk_show_scope.toggled.connect(self._toggle_scope_window)
            toolbar.addWidget(self.chk_show_scope)
            layout.addLayout(toolbar)

            # === 接收区设置 ===
            recv_set_bar = QtWidgets.QHBoxLayout()
            self.chk_recv_hex = QtWidgets.QCheckBox("HEX接收")
            recv_set_bar.addWidget(self.chk_recv_hex)
            
            self.chk_recv_timestamp = QtWidgets.QCheckBox("显示时间戳")
            recv_set_bar.addWidget(self.chk_recv_timestamp)
            
            self.chk_recv_autoline = QtWidgets.QCheckBox("自动换行")
            self.chk_recv_autoline.setChecked(True)
            recv_set_bar.addWidget(self.chk_recv_autoline)
            
            self.chk_recv_pause = QtWidgets.QCheckBox("暂停显示")
            recv_set_bar.addWidget(self.chk_recv_pause)
            
            recv_set_bar.addStretch(1)
            
            self.btn_save_recv = QtWidgets.QPushButton("保存数据")
            self.btn_save_recv.clicked.connect(self._save_recv_data)
            recv_set_bar.addWidget(self.btn_save_recv)
            
            self.btn_load_recv = QtWidgets.QPushButton("打开文件")
            self.btn_load_recv.clicked.connect(self._load_recv_data)
            recv_set_bar.addWidget(self.btn_load_recv)
            
            self.btn_clear_recv = QtWidgets.QPushButton("清空接收区")
            self.btn_clear_recv.clicked.connect(self._clear_recv)
            recv_set_bar.addWidget(self.btn_clear_recv)
            layout.addLayout(recv_set_bar)

            # === 接收区文本框 ===
            self.txt_receive = QtWidgets.QPlainTextEdit()
            self.txt_receive.setReadOnly(True)
            self.txt_receive.setStyleSheet("background: #101418; color: #c8d0d8; font-family: Consolas, monospace;")
            layout.addWidget(self.txt_receive, 1)

            # === 发送区设置 ===
            send_set_bar = QtWidgets.QHBoxLayout()
            self.chk_send_hex = QtWidgets.QCheckBox("HEX发送")
            self.chk_send_hex.toggled.connect(self._on_send_hex_toggled)
            send_set_bar.addWidget(self.chk_send_hex)
            
            self.chk_send_newline = QtWidgets.QCheckBox("发送末尾加回车换行")
            self.chk_send_newline.setChecked(True)
            send_set_bar.addWidget(self.chk_send_newline)
            
            self.chk_show_send = QtWidgets.QCheckBox("发送显示到接收框")
            self.chk_show_send.setChecked(True)
            send_set_bar.addWidget(self.chk_show_send)
            
            send_set_bar.addSpacing(10)
            send_set_bar.addWidget(QtWidgets.QLabel("附加校验:"))
            self.combo_send_chk = QtWidgets.QComboBox()
            self.combo_send_chk.addItems(list(CHK_FUNCS.keys()))
            send_set_bar.addWidget(self.combo_send_chk)
            
            self.chk_range = QtWidgets.QCheckBox("校验范围:")
            send_set_bar.addWidget(self.chk_range)
            
            self.spin_start = QtWidgets.QSpinBox()
            self.spin_start.setRange(0, 999999)
            self.spin_start.setValue(0)
            send_set_bar.addWidget(self.spin_start)
            
            self.spin_end = QtWidgets.QSpinBox()
            self.spin_end.setRange(0, 999999)
            self.spin_end.setValue(0)
            send_set_bar.addWidget(self.spin_end)
            
            send_set_bar.addSpacing(10)
            self.chk_send_cycle = QtWidgets.QCheckBox("定时发送(ms):")
            self.chk_send_cycle.toggled.connect(self._toggle_cycle_send)
            send_set_bar.addWidget(self.chk_send_cycle)
            
            self.spin_cycle_time = QtWidgets.QSpinBox()
            self.spin_cycle_time.setRange(10, 999999)
            self.spin_cycle_time.setValue(1000)
            send_set_bar.addWidget(self.spin_cycle_time)
            
            send_set_bar.addStretch(1)
            
            self.lbl_send_count = QtWidgets.QLabel("已发送: 0 字节")
            send_set_bar.addWidget(self.lbl_send_count)
            layout.addLayout(send_set_bar)

            # === 发送区主体 (左右分栏) ===
            send_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
            
            # 左侧：单次发送区
            left_widget = QtWidgets.QWidget()
            left_layout = QtWidgets.QVBoxLayout(left_widget)
            left_layout.setContentsMargins(0, 0, 0, 0)
            
            send_btn_bar = QtWidgets.QHBoxLayout()
            send_btn_bar.addWidget(QtWidgets.QLabel("单次发送区:"))
            send_btn_bar.addStretch(1)
            
            self.btn_load_send = QtWidgets.QPushButton("打开文件")
            self.btn_load_send.clicked.connect(self._load_send_data)
            send_btn_bar.addWidget(self.btn_load_send)
            
            self.btn_clear_send = QtWidgets.QPushButton("清除")
            self.btn_clear_send.clicked.connect(self._clear_send)
            send_btn_bar.addWidget(self.btn_clear_send)
            left_layout.addLayout(send_btn_bar)
            
            self.txt_send = QtWidgets.QPlainTextEdit()
            self.txt_send.setStyleSheet("background: #101418; color: #c8d0d8; font-family: Consolas, monospace;")
            left_layout.addWidget(self.txt_send, 1)
            
            self.btn_send = QtWidgets.QPushButton("发送数据")
            self.btn_send.setMinimumHeight(30)
            self.btn_send.clicked.connect(self._send_data)
            left_layout.addWidget(self.btn_send)
            send_splitter.addWidget(left_widget)
            
            # 右侧：多行定时发送区
            right_widget = QtWidgets.QWidget()
            right_layout = QtWidgets.QVBoxLayout(right_widget)
            right_layout.setContentsMargins(0, 0, 0, 0)
            right_layout.addWidget(QtWidgets.QLabel("多行定时发送 (勾选行号启用):"))
            
            self.table_multi_send = QtWidgets.QTableWidget(10, 3)
            self.table_multi_send.setHorizontalHeaderLabels(["启用", "间隔", "发送数据"])
            self.table_multi_send.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeToContents)
            self.table_multi_send.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
            self.table_multi_send.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)
            self.table_multi_send.verticalHeader().setDefaultSectionSize(28)
            
            for i in range(10):
                chk_item = QtWidgets.QTableWidgetItem()
                chk_item.setFlags(QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsEnabled)
                chk_item.setCheckState(QtCore.Qt.Unchecked)
                self.table_multi_send.setItem(i, 0, chk_item)
                
                time_item = QtWidgets.QTableWidgetItem("1000")
                self.table_multi_send.setItem(i, 1, time_item)
                
                data_item = QtWidgets.QTableWidgetItem("")
                self.table_multi_send.setItem(i, 2, data_item)

            right_layout.addWidget(self.table_multi_send, 1)
            
            btn_clear_multi = QtWidgets.QPushButton("清除所有行")
            btn_clear_multi.clicked.connect(self._clear_multi_send)
            right_layout.addWidget(btn_clear_multi)
            
            self.btn_multi_send_start = QtWidgets.QPushButton("启动多行发送")
            self.btn_multi_send_start.setMinimumHeight(30)
            self.btn_multi_send_start.clicked.connect(self._toggle_multi_send)
            right_layout.addWidget(self.btn_multi_send_start)
            
            send_splitter.addWidget(right_widget)
            send_splitter.setSizes([400, 400])
            layout.addWidget(send_splitter)

            self._cycle_timer = QtCore.QTimer(self)
            self._cycle_timer.timeout.connect(self._send_data)
            
            self._multi_send_thread = None
            self._multi_send_stop = True
            print("UI初始化完成")
        except Exception as e:
            print(f"UI初始化失败: {e}")
            traceback.print_exc()
            raise

    def _on_send_hex_toggled(self, checked):
        self.chk_send_newline.setEnabled(not checked)
        if checked:
            self.chk_send_newline.setChecked(False)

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

    def _get_baud(self):
        data = self.combo_baud.currentData()
        if data == -1:
            try:
                return int(self.combo_baud.currentText())
            except ValueError:
                return 115200
        return int(data)

    def _get_serial_params(self):
        baud = self._get_baud()
        data_bits = int(self.combo_data.currentText())
        stop_bits_str = self.combo_stop.currentText()
        if stop_bits_str == "1": stop_bits = serial.STOPBITS_ONE
        elif stop_bits_str == "1.5": stop_bits = serial.STOPBITS_ONE_POINT_FIVE
        else: stop_bits = serial.STOPBITS_TWO
        
        parity_str = self.combo_parity.currentText()
        parity = serial.PARITY_NONE
        if parity_str == "Even": parity = serial.PARITY_EVEN
        elif parity_str == "Odd": parity = serial.PARITY_ODD
        elif parity_str == "Mark": parity = serial.PARITY_MARK
        elif parity_str == "Space": parity = serial.PARITY_SPACE
        return baud, data_bits, parity, stop_bits

    def _toggle_connection(self):
        if self.capturing:
            self._stop_capture()
        else:
            self._start_capture()

    def _start_capture(self):
        port = self.combo_port.currentData()
        if not port:
            QtWidgets.QMessageBox.warning(self, "错误", "请选择有效串口")
            return
        
        baud, data_bits, parity, stop_bits = self._get_serial_params()
        self.settings.setValue("baudrate", baud)
        
        self.raw_buffers.clear()
        self.recv_timestamps.clear()
        while not self.packet_queue.empty(): 
            try:
                self.packet_queue.get_nowait()
            except queue.Empty:
                break

        self.source = SerialSource(self.cfg, port, baud, data_bits, parity, stop_bits)

        self.capturing = True
        self.btn_connect.setText("关闭串口")
        
        if self.scope_window:
            self.scope_window._clear()
            self.scope_window.source = self

    def _stop_capture(self):
        if self.source:
            self.source.close()
            self.source = None
        self.capturing = False
        self.btn_connect.setText("打开串口")
        if self.scope_window:
            self.scope_window.source = None
        if not self._multi_send_stop:
            self._toggle_multi_send()

    def _poll_data(self):
        if not self.source:
            return
            
        if self.source.error:
            self.txt_receive.appendPlainText(f"\n[错误] {self.source.error}")
            self._stop_capture()
            return

        # 1) 原始字节直接显示到接收框（不依赖帧解析，环回/透传数据也能看到）
        added = 0
        while added < 5000:
            try:
                ts, raw = self.source.raw_queue.get_nowait()
            except queue.Empty:
                break

            self.raw_buffers.append(raw)
            self.recv_timestamps.append(ts)

            if not self.chk_recv_pause.isChecked():
                if self.chk_recv_hex.isChecked():
                    text_to_show = ' '.join(f'{b:02X}' for b in raw)
                else:
                    text_to_show = raw.decode('utf-8', errors='replace')

                if self.chk_recv_timestamp.isChecked():
                    t_str = time.strftime("%H:%M:%S", time.localtime(ts))
                    ms = int((ts * 1000) % 1000)
                    text_to_show = f"[{t_str}.{ms:03d}R←] {text_to_show}"

                if self.chk_recv_autoline.isChecked():
                    self.txt_receive.appendPlainText(text_to_show)
                else:
                    cursor = self.txt_receive.textCursor()
                    cursor.movePosition(QtGui.QTextCursor.End)
                    cursor.insertText(text_to_show + " ")
                    self.txt_receive.setTextCursor(cursor)
            added += 1

        # 2) 解码包只用于波形窗口，不再影响接收框显示
        while True:
            try:
                pkt = self.source.queue.get_nowait()
            except queue.Empty:
                break
            if self.scope_window and self.chk_show_scope.isChecked():
                try:
                    self.packet_queue.put(pkt)
                except queue.Full:
                    pass

        cursor = self.txt_receive.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        self.txt_receive.setTextCursor(cursor)

        if self.scope_window and self.capturing:
            self.scope_window._update_from_queue(self.packet_queue)

    def _format_send_data(self, text):
        if self.chk_send_hex.isChecked():
            hex_clean = text.replace(" ", "").replace("\n", "")
            try:
                data = bytes.fromhex(hex_clean)
            except ValueError:
                raise ValueError("HEX格式有误，请检查输入")
        else:
            data = text.encode('utf-8')
            
        if self.chk_send_newline.isChecked() and self.chk_send_newline.isEnabled():
            data += b'\r\n'
            
        if self.chk_range.isChecked():
            start = self.spin_start.value()
            end = self.spin_end.value()
            if start > 0 or end > 0:
                if start > len(data):
                    raise ValueError("起始位置超出数据长度")
                if end > len(data):
                    end = len(data)
                data_to_check = data[start:end]
            else:
                data_to_check = data
        else:
            data_to_check = data
            
        chk_type = self.combo_send_chk.currentText()
        chk_func = CHK_FUNCS.get(chk_type)
        if chk_func:
            data += chk_func(data_to_check)
        return data

    def _append_text_to_receive(self, text: str):
        """安全地在接收框追加文本 (仅主线程调用)"""
        if self.chk_recv_autoline.isChecked():
            self.txt_receive.appendPlainText(text)
        else:
            cursor = self.txt_receive.textCursor()
            cursor.movePosition(QtGui.QTextCursor.End)
            cursor.insertText(text + " ")
            self.txt_receive.setTextCursor(cursor)
        self.txt_receive.ensureCursorVisible()

    def _send_data(self):
        if not self.capturing or not self.source or not self.source.ready:
            if self.chk_send_cycle.isChecked():
                self._cycle_timer.stop()
                self.chk_send_cycle.setChecked(False)
            QtWidgets.QMessageBox.warning(self, "提示", "串口未打开")
            return
            
        text = self.txt_send.toPlainText().strip()
        if not text:
            return
            
        try:
            data = self._format_send_data(text)
            self.source.write(data)
            self.lbl_send_count.setText(f"已发送: {len(data)} 字节")
            
            if self.chk_show_send.isChecked():
                self.chk_recv_timestamp.setChecked(True)
                
                if self.chk_recv_hex.isChecked():
                    hex_str = ' '.join(f'{b:02X}' for b in data)
                    text_to_show = hex_str
                else:
                    try:
                        text_to_show = data.decode('utf-8', errors='replace')
                    except:
                        text_to_show = ' '.join(f'{b:02X}' for b in data)
                
                t_str = time.strftime("%H:%M:%S", time.localtime())
                ms = int((time.time() * 1000) % 1000)
                timestamp = f"[{t_str}.{ms:03d}S→] "
                
                self._append_text_to_receive(timestamp + text_to_show)
                
        except ValueError as e:
            QtWidgets.QMessageBox.warning(self, "格式错误", str(e))
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "发送失败", str(e))

    def _toggle_cycle_send(self, checked):
        if checked:
            if not self.capturing:
                QtWidgets.QMessageBox.warning(self, "提示", "请先打开串口")
                self.chk_send_cycle.setChecked(False)
                return
            self._cycle_timer.start(self.spin_cycle_time.value())
        else:
            self._cycle_timer.stop()

    def _toggle_multi_send(self):
        if self._multi_send_stop:
            if not self.capturing:
                QtWidgets.QMessageBox.warning(self, "提示", "请先打开串口")
                return
            self._multi_send_stop = False
            self.btn_multi_send_start.setText("停止多行发送")
            self._multi_send_thread = threading.Thread(target=self._multi_send_loop, daemon=True)
            self._multi_send_thread.start()
        else:
            self._multi_send_stop = True
            self.btn_multi_send_start.setText("启动多行发送")

    def _multi_send_loop(self):
        while not self._multi_send_stop and self.capturing:
            for i in range(self.table_multi_send.rowCount()):
                if self._multi_send_stop or not self.capturing:
                    break
                    
                chk_item = self.table_multi_send.item(i, 0)
                if chk_item.checkState() == QtCore.Qt.Checked:
                    time_item = self.table_multi_send.item(i, 1)
                    data_item = self.table_multi_send.item(i, 2)
                    try:
                        interval = int(time_item.text())
                    except ValueError:
                        interval = 1000
                        
                    text = data_item.text().strip()
                    if text:
                        try:
                            data = self._format_send_data(text)
                            self.source.write(data)
                            # 必须通过 invokeMethod 将UI更新抛回主线程，否则会阻塞接收
                            QtCore.QMetaObject.invokeMethod(self, '_update_send_ui', 
                                QtCore.Qt.QueuedConnection, 
                                QtCore.Q_ARG(int, len(data)), 
                                QtCore.Q_ARG(str, text))
                        except Exception as e:
                            print(f"多行发送内部错误: {e}")
                    time.sleep(interval / 1000.0)

    @QtCore.Slot(int, str)
    def _update_send_ui(self, length: int, text: str):
        """供多行发送线程安全更新UI的槽函数"""
        self.lbl_send_count.setText(f"已发送: {length} 字节")
        if self.chk_show_send.isChecked():
            self.chk_recv_timestamp.setChecked(True)
            try:
                data = self._format_send_data(text)
                if self.chk_recv_hex.isChecked():
                    hex_str = ' '.join(f'{b:02X}' for b in data)
                    text_to_show = hex_str
                else:
                    try:
                        text_to_show = data.decode('utf-8', errors='replace')
                    except:
                        text_to_show = ' '.join(f'{b:02X}' for b in data)
                
                t_str = time.strftime("%H:%M:%S", time.localtime())
                ms = int((time.time() * 1000) % 1000)
                timestamp = f"[{t_str}.{ms:03d}s] "
                self._append_text_to_receive(timestamp + text_to_show)
            except Exception as e:
                print(f"更新发送UI失败: {e}")

    def _clear_recv(self):
        self.txt_receive.clear()
        self.raw_buffers.clear()
        self.recv_timestamps.clear()

    def _save_recv_data(self):
        if not self.raw_buffers:
            QtWidgets.QMessageBox.information(self, "提示", "暂无数据可保存")
            return
            
        path, sel_filter = QtWidgets.QFileDialog.getSaveFileName(self, "保存接收数据", "recv_data", 
            "二进制文件 (*.bin);;HEX文本 (*.hex);;带时间戳TXT (*.txt)")
        if not path: return
        
        try:
            if sel_filter.startswith("二进制") or path.endswith('.bin'):
                with open(path, "wb") as f:
                    for chunk in self.raw_buffers:
                        f.write(chunk)
            elif sel_filter.startswith("HEX") or path.endswith('.hex'):
                with open(path, "w", encoding="utf-8") as f:
                    for chunk in self.raw_buffers:
                        f.write(' '.join(f'{b:02X}' for b in chunk) + '\n')
            else:
                with open(path, "w", encoding="utf-8") as f:
                    for chunk, ts in zip(self.raw_buffers, self.recv_timestamps):
                        t_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
                        ms = int((ts * 1000) % 1000)
                        hex_str = ' '.join(f'{b:02X}' for b in chunk)
                        txt_str = chunk.decode('utf-8', errors='replace')
                        f.write(f"[{t_str}.{ms:03d}] HEX: {hex_str} | TXT: {txt_str}\n")
            QtWidgets.QMessageBox.information(self, "成功", f"数据已保存至 {path}")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "失败", f"保存失败: {e}")

    def _load_recv_data(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "加载文件到接收区", "", 
            "支持的格式 (*.bin *.hex *.txt);;二进制 (*.bin);;HEX文本 (*.hex);;TXT文本 (*.txt)")
        if not path: return
        
        self._clear_recv()
        try:
            if path.endswith('.bin'):
                with open(path, "rb") as f:
                    data = f.read()
                self._display_recv_data(data)
            else:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
                if path.endswith('.hex'):
                    hex_clean = text.replace(" ", "").replace("\n", "")
                    data = bytes.fromhex(hex_clean)
                    self._display_recv_data(data)
                else:
                    self.txt_receive.setPlainText(text)
            QtWidgets.QMessageBox.information(self, "成功", "文件已加载")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "失败", f"加载失败: {e}")

    def _display_recv_data(self, data: bytes):
        self.raw_buffers.append(data)
        self.recv_timestamps.append(time.time())
        if self.chk_recv_hex.isChecked():
            self.txt_receive.setPlainText(' '.join(f'{b:02X}' for b in data))
        else:
            self.txt_receive.setPlainText(data.decode('utf-8', errors='replace'))

    def _load_send_data(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "加载发送文件", "", 
            "支持的格式 (*.bin *.hex *.txt);;二进制 (*.bin);;HEX文本 (*.hex);;TXT文本 (*.txt)")
        if not path: return
        
        try:
            if path.endswith('.bin'):
                with open(path, "rb") as f:
                    data = f.read()
                self.txt_send.setPlainText(' '.join(f'{b:02X}' for b in data))
                self.chk_send_hex.setChecked(True)
            elif path.endswith('.hex'):
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
                hex_clean = text.replace(" ", "").replace("\n", "")
                data = bytes.fromhex(hex_clean)
                self.txt_send.setPlainText(' '.join(f'{b:02X}' for b in data))
                self.chk_send_hex.setChecked(True)
            else:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
                self.txt_send.setPlainText(text.strip())
                self.chk_send_hex.setChecked(False)
            QtWidgets.QMessageBox.information(self, "成功", "文件已加载到发送区")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "失败", f"加载失败: {e}")

    def _clear_send(self):
        self.txt_send.clear()

    def _clear_multi_send(self):
        for i in range(self.table_multi_send.rowCount()):
            data_item = self.table_multi_send.item(i, 2)
            if data_item:
                data_item.setText("")

    def _toggle_scope_window(self, checked):
        if checked:
            if not self.scope_window:
                self.scope_window = ScopeWindow(self.cfg_path)
                self.scope_window.setWindowTitle("波形显示 (附属)")
                self.scope_window.closeEvent = self._on_scope_close_requested
            if self.capturing:
                self.scope_window.source = self
            self.scope_window.show()
            self.scope_window.raise_()
        else:
            if self.scope_window:
                self.scope_window.hide()

    def _on_scope_close_requested(self, event):
        if self.scope_window and self.scope_window.times:
            reply = QtWidgets.QMessageBox.question(self.scope_window, "保存数据", 
                "是否保存当前波形数据为 CSV 文件？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if reply == QtWidgets.QMessageBox.Yes:
                self.scope_window._export_csv()
        self.scope_window.hide()
        self.chk_show_scope.setChecked(False)
        event.ignore()

    def closeEvent(self, event):
        if self.scope_window and self.scope_window.isVisible() and self.scope_window.times:
            reply = QtWidgets.QMessageBox.question(self, "保存波形", 
                "是否保存当前波形数据为 CSV 文件？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if reply == QtWidgets.QMessageBox.Yes:
                self.scope_window._export_csv()

        if self.raw_buffers:
            reply = QtWidgets.QMessageBox.question(self, "保存原始数据", 
                "是否保存串口接收到的原始数据？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if reply == QtWidgets.QMessageBox.Yes:
                self._save_recv_data()

        self._multi_send_stop = True
        if self._cycle_timer.isActive():
            self._cycle_timer.stop()
        if self.source:
            self.source.close()
        if self.scope_window:
            self.scope_window.deleteLater()
        super().closeEvent(event)

def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setFont(QtGui.QFont("Microsoft YaHei", 9))
    path = sys.argv[1] if len(sys.argv) > 1 else "config.json"
    win = ConsoleWindow(path)
    win.show()
    win.raise_()
    win.activateWindow()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
