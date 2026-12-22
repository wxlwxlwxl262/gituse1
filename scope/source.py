"""数据源：真实串口采集与模拟数据源。"""

import threading
import time
import queue
from typing import Optional, List

import serial
import serial.tools.list_ports

from . import decode
from .config import Config
from .decode import Packet


class PacketSource:
    """所有数据源的基类，解码结果放进 queue。"""
    def __init__(self, cfg: Config, maxsize: int = 200000):
        self.cfg = cfg
        self.queue: queue.Queue = queue.Queue(maxsize=maxsize)
        # 原始接收字节流 (时间戳, bytes)，与解码后的包队列分开，供串口助手显示/保存
        self.raw_queue: queue.Queue = queue.Queue(maxsize=100000)
        self._stop_event = threading.Event()
        self.error: Optional[str] = None
        self.bad = 0
        self.dropped = 0
        self.last_error = ""
        self.error_time = 0.0

    def stop(self) -> None:
        self._stop_event.set()

    @property
    def stopped(self) -> bool:
        return self._stop_event.is_set()


class SerialSource(PacketSource):
    """串口真实采集源：独立线程安全读取，支持热插拔感知与异常隔离。"""
    def __init__(self, cfg: Config, port: str, baud: int,
                 bytesize: int = 8, parity: str = serial.PARITY_NONE,
                 stopbits: float = serial.STOPBITS_ONE):
        super().__init__(cfg)
        self.port = port
        self.baud = baud
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.ser = None
        self.ready = False
        # 写操作锁：主线程单次发送、定时发送和多行发送线程可能同时写，pyserial 不保证并发写安全
        self._write_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run_wrapper, daemon=True)
        self._thread.start()

    def write(self, data: bytes) -> int:
        """线程安全地发送数据，返回实际写入字节数。"""
        with self._write_lock:
            ser = self.ser
            if ser is None or not ser.is_open:
                raise OSError("串口未打开")
            return ser.write(data)

    def _run_wrapper(self):
        """线程外层保护，防止任何异常导致线程静默崩溃。"""
        try:
            self.run()
        except Exception as e:
            self.error = f"采集线程崩溃: {e}"
        finally:
            self.ready = False
            self._safe_close()

    def _safe_close(self):
        """安全关闭串口，忽略一切关闭时的错误。"""
        if self.ser:
            try:
                if self.ser.is_open:
                    self.ser.close()
            except Exception:
                pass
            finally:
                self.ser = None

    def run(self) -> None:
        # 每次开始前，确保旧串口已完全关闭
        self._safe_close()
        self.error = None
        self.ready = False

        try:
            # 动态打开串口（数据位/校验/停止位在打开时一次性生效，避免与读线程竞争）
            self.ser = serial.Serial(self.port, self.baud, bytesize=self.bytesize,
                                     parity=self.parity, stopbits=self.stopbits,
                                     timeout=0.05, write_timeout=1.0)
            self.ready = True
        except Exception as exc:
            self.error = f"打开串口失败: {exc}"
            return

        assembler = decode.FrameAssembler(self.cfg)
        index = 0

        # 核心采集循环
        while not self.stopped:
            try:
                # 1. 检测底层设备是否物理断开 (热拔出)
                if not self.ser.is_open:
                    raise OSError("串口已物理断开")

                # 2. 非阻塞安全读取
                raw = self.ser.read(self.ser.in_waiting or 64)
                
                # 3. 处理数据：原始字节单独入队，供接收框直接显示（不经帧解析）
                if raw:
                    now = time.time()
                    try:
                        self.raw_queue.put_nowait((now, raw))
                    except queue.Full:
                        self.dropped += 1

                    t_ns = now * 1e9
                    events = [(t_ns + i * 1e6 / self.baud, b) for i, b in enumerate(raw)]
                    packets, bad = assembler.feed(events)
                    self.bad += bad
                    if bad:
                        self.last_error = assembler.last_error
                        self.error_time = time.time()
                    for pkt in packets:
                        pkt.index = index
                        try:
                            self.queue.put_nowait(pkt)
                        except queue.Full:
                            self.dropped += 1
                        index += 1
                        
            except OSError as exc:
                # 捕获设备拔出、读写错误等，退出循环，线程结束
                self.error = f"串口异常: {exc}"
                break

    def close(self):
        self.stop()
        # 先等读线程自行退出，再关闭句柄，避免在 read() 进行中 close 造成异常/卡死
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._safe_close()


class MockSource(PacketSource):
    """模拟源"""
    def __init__(self, cfg: Config, packet_rate: float = 2000.0):
        super().__init__(cfg)
        self.packet_rate = packet_rate
        self._thread = threading.Thread(target=self.run, daemon=True)
        self._thread.start()

    def run(self):
        import math
        interval = 1.0 / self.packet_rate
        t = 0.0
        idx = 0
        next_t = time.perf_counter()
        while not self.stopped:
            values = {}
            for k, f in enumerate(self.cfg.fields):
                if f.signed:
                    amp = 2.0 if f.unit == "V" else 1000.0
                    eng = amp * math.sin(2 * math.pi * t * 2.0 + k * 0.7)
                else:
                    eng = float(int(t * 1000 * (k + 1)) % 50000)
                values[f.name] = eng
            try:
                self.queue.put_nowait(Packet(idx, t * 1e9, b"", values))
            except queue.Full:
                pass
            idx += 1
            t += interval
            next_t += interval
            delay = next_t - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.perf_counter()

    def close(self):
        self.stop()
