"""DSLogic 2.0（DSView 固件）流式采集设备层。

与旧的 1.x 缓冲快照方式不同，这里让 FPGA 进入 STREAM 模式后连续输出数据。
USB 读取使用 python-libusb1 的异步多传输（与 DSView 相同的做法），
因此可以持续吃下 100 MSa/s 下 3 通道约 37.5 MB/s 的流量。
"""

import hashlib
import os
import queue
import struct
import threading
import time
from typing import List, Optional

import numpy as np
import usb1

try:
    import libusb_package
    _pkg_backend = libusb_package.get_libusb1_backend()
except ImportError:
    _pkg_backend = None

VID = 0x2A0E
PID_DSLOGIC_BASIC = 0x0021

EP_OUT = 0x02
EP_IN = 0x86

CMD_CTL_WR = 0xB0
CMD_CTL_RD_PRE = 0xB1
CMD_CTL_RD = 0xB2

CTL_FW_VERSION = 0
CTL_HW_STATUS = 2
CTL_PROG_B = 3
CTL_LED = 5
CTL_INTRDY = 6
CTL_WORDWIDE = 7
CTL_START = 8
CTL_STOP = 9
CTL_BULK_WR = 10
CTL_REG = 11
CTL_I2C_REG = 14
CTL_I2C_STATUS = 15

BM_GPIF_DONE = 0x80
BM_FPGA_DONE = 0x40
BM_FPGA_INIT_B = 0x20
BM_SYS_OVERFLOW = 0x10
BM_SYS_CLR = 0x08
BM_WR_PROG_B = 0x04
BM_WR_INTRDY = 0x80
BM_FORCE_RDY = 0x02
BM_LED_GREEN = 0x01
CTR0_ADDR = 0x70

HW_MAX_SAMPLERATE = 100_000_000
SETTING_SIZE = 372
ARM_WORDS = SETTING_SIZE // 2
TRIGGER_POS = 64
SAMPLES_ALIGN = 1023

DSVIEW_FIRMWARE_SHA256 = (
    "211e502f3dc149880b114f4c6ee2092b7d5447e3bdcfe237b0aaadce6622021a"
)

# 24 字节采样组内的通道排列：第 0/1/2 个字分别对应物理 CH1/CH2/CH0。
_CH_WORD = {0: 2, 1: 0, 2: 1}


class DslError(RuntimeError):
    pass


class DslStream:
    """DSView 2.0 固件下的流式逻辑分析仪。"""

    def __init__(self, bitstream_path: str, firmware_path: Optional[str] = None,
                 pid: int = PID_DSLOGIC_BASIC):
        self.bitstream_path = bitstream_path
        self.firmware_path = firmware_path
        self.pid = pid
        self.ctx = None
        self.handle = None
        self.samplerate = 50_000_000
        self.channels: List[int] = [0, 1, 2]
        self.firmware = None
        self.trigger_header = b""
        self._rx_buffer = bytearray()
        self._streaming = False
        self._raw_queue: queue.Queue = queue.Queue(maxsize=1024)
        self._transfers: List[usb1.USBTransfer] = []
        self._event_thread = None
        self._setting = b""
        self._actual_samples = 0
        self.reader_threads = 12
        self.reader_chunk = 262144
        self._window_buf = bytearray()
        self._base_group = 0
        self.carry_groups = 96

    # ---------- USB 基础 ----------
    def _open_handle(self):
        if self.ctx is None:
            self.ctx = usb1.USBContext()
        return self.ctx.openByVendorIDAndProductID(VID, self.pid, 0)

    def _claim(self, handle) -> None:
        try:
            handle.setConfiguration(1)
        except usb1.USBError:
            pass
        handle.claimInterface(0)

    def _release(self, handle) -> None:
        try:
            handle.releaseInterface(0)
        except Exception:
            pass
        try:
            handle.close()
        except Exception:
            pass

    def _ctl_write(self, dest: int, data: bytes = b"", offset: int = 0) -> None:
        header = struct.pack("<BHB", dest, offset, len(data))
        self.handle.controlWrite(0x40, CMD_CTL_WR, 0, 0, header + data,
                                 timeout=3000)

    def _ctl_read(self, dest: int, size: int, offset: int = 0) -> bytes:
        header = struct.pack("<BHB", dest, offset, size)
        self.handle.controlWrite(0x40, CMD_CTL_RD_PRE, 0, 0, header, timeout=3000)
        time.sleep(0.002)
        return bytes(self.handle.controlRead(0xC0, CMD_CTL_RD, 0, 0, size,
                                             timeout=3000))

    def _hw_status(self) -> int:
        raw = self._ctl_read(CTL_HW_STATUS, 1)
        return raw[0] if raw else 0

    def _wait_status(self, mask: int, timeout: float, invert: bool = False) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = self._hw_status()
            if bool(status & mask) != invert:
                return
            time.sleep(0.005)
        raise DslError(f"等待 HW_STATUS 0x{mask:02X} 超时")

    # ---------- 打开与固件 ----------
    def open(self) -> None:
        handle = self._open_handle()
        if handle is None:
            raise DslError("未找到 DSLogic 设备")
        self.handle = handle
        self._claim(handle)

        version = self._read_version()
        if version is None or version[0] != 2:
            if not self.firmware_path:
                raise DslError("设备不是 DSView 2.0 固件，且未提供固件文件")
            self._upload_fx2(handle, self.firmware_path, DSVIEW_FIRMWARE_SHA256)
            self._release(handle)
            self.handle = self._wait_for_device(6.0)
            self._claim(self.handle)
            version = self._read_version()
            if version is None or version[0] != 2:
                raise DslError("固件切换失败，未检测到 2.0 固件")

        self.firmware = version
        self._ensure_fpga()

    def _read_version(self) -> Optional[tuple]:
        try:
            raw = self._ctl_read(CTL_FW_VERSION, 2)
        except usb1.USBError:
            return None
        if len(raw) < 2:
            return None
        return (raw[0], raw[1])

    def _upload_fx2(self, handle, path: str,
                    expected_sha256: Optional[str] = None) -> None:
        with open(path, "rb") as fp:
            blob = fp.read()
        if expected_sha256 is not None:
            if hashlib.sha256(blob).hexdigest() != expected_sha256:
                raise DslError("DSView 固件哈希校验失败")
        handle.controlWrite(0x40, 0xA0, 0xE600, 0, b"\x01", timeout=200)
        for offset in range(0, len(blob), 4096):
            handle.controlWrite(0x40, 0xA0, offset, 0,
                                blob[offset:offset + 4096], timeout=500)
        handle.controlWrite(0x40, 0xA0, 0xE600, 0, b"\x00", timeout=200)

    def _wait_for_device(self, timeout: float):
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.2)
            handle = self._open_handle()
            if handle is not None:
                time.sleep(0.3)
                return handle
        raise DslError("固件上传后设备未重新枚举")

    def _ensure_fpga(self) -> None:
        if self._hw_status() & BM_FPGA_DONE:
            return
        if not os.path.exists(self.bitstream_path):
            raise DslError(f"找不到 FPGA bitstream: {self.bitstream_path}")
        with open(self.bitstream_path, "rb") as fp:
            blob = fp.read()

        self._ctl_write(CTL_PROG_B, bytes([~BM_WR_PROG_B & 0xFF]))
        self._ctl_write(CTL_LED, bytes([~BM_LED_GREEN & 0xFF]))
        self._ctl_write(CTL_PROG_B, bytes([BM_WR_PROG_B]))
        self._wait_status(BM_FPGA_INIT_B, 2.0)

        self._ctl_write(CTL_INTRDY, bytes([~BM_WR_INTRDY & 0xFF]))
        size = len(blob)
        self._ctl_write(CTL_BULK_WR,
                        bytes([size & 0xFF, (size >> 8) & 0xFF, (size >> 16) & 0xFF]))
        sent = self.handle.bulkWrite(EP_OUT, blob, timeout=3000)
        if sent != len(blob):
            raise DslError(f"FPGA bitstream 下发不完整: {sent}/{len(blob)}")

        self._ctl_write(CTL_INTRDY, bytes([BM_WR_INTRDY]))
        self._wait_status(BM_GPIF_DONE, 3.0)
        self._ctl_write(CTL_INTRDY, bytes([~BM_WR_INTRDY & 0xFF]))
        self._wait_status(BM_FPGA_DONE, 3.0)
        self._ctl_write(CTL_LED, bytes([BM_LED_GREEN]))
        self._ctl_write(CTL_WORDWIDE, bytes([0x01]))

    # ---------- 采集 ----------
    def _build_setting(self, actual_samples: int) -> bytes:
        count = len(self.channels)
        ch_en = 0
        for ch in self.channels:
            ch_en |= 1 << ch

        divider = int(np.ceil(HW_MAX_SAMPLERATE / self.samplerate))
        mode = 1 << 12  # STREAM_MODE_BIT

        buf = bytearray(SETTING_SIZE)
        struct.pack_into("<I", buf, 0, 0xF5A5F5A5)
        struct.pack_into("<HH", buf, 4, 0x0001, mode)
        struct.pack_into("<HHH", buf, 8, 0x0102, divider, 0)
        cnt = actual_samples >> 4
        struct.pack_into("<HHH", buf, 14, 0x0302, cnt & 0xFFFF, (cnt >> 16) & 0xFFFF)
        struct.pack_into("<HHH", buf, 20, 0x0502, TRIGGER_POS, 0)
        struct.pack_into("<HH", buf, 26, 0x0701, (count << 8) & 0xFFFF)
        struct.pack_into("<HHH", buf, 30, 0x0802,
                         actual_samples & 0xFFFF, (actual_samples >> 16) & 0xFFFF)
        struct.pack_into("<HHH", buf, 36, 0x0A02, ch_en & 0xFFFF, 0)
        struct.pack_into("<HH", buf, 42, 0x0C01, 0)
        struct.pack_into("<H", buf, 46, 0x40A0)
        for i in range(16):
            struct.pack_into("<H", buf, 48 + i * 2, 0xFFFF)
            struct.pack_into("<H", buf, 80 + i * 2, 0xFFFF)
            struct.pack_into("<H", buf, 112 + i * 2, 0)
            struct.pack_into("<H", buf, 144 + i * 2, 0)
            struct.pack_into("<H", buf, 176 + i * 2, 0)
            struct.pack_into("<H", buf, 208 + i * 2, 0)
            struct.pack_into("<H", buf, 240 + i * 2, 2)
            struct.pack_into("<H", buf, 272 + i * 2, 2)
            struct.pack_into("<I", buf, 304 + i * 4, 0)
        struct.pack_into("<I", buf, 368, 0xFA5A5A5A)
        return bytes(buf)

    def configure(self, seconds: float = 0.0) -> None:
        # STREAM 模式的样本上限为 0 表示连续采集；非零上限到时会输出无效数据。
        if seconds > 0:
            limit = int(self.samplerate * seconds)
            actual = (limit + SAMPLES_ALIGN) & ~SAMPLES_ALIGN
        else:
            actual = 0
        self._setting = self._build_setting(actual)
        self._actual_samples = actual

    def start(self) -> None:
        self._ctl_write(CTL_STOP)
        self._ctl_write(CTL_WORDWIDE, bytes([0x01]))
        self._ctl_write(CTL_BULK_WR,
                        bytes([ARM_WORDS & 0xFF, (ARM_WORDS >> 8) & 0xFF, 0]))
        self._wait_status(BM_SYS_CLR, 2.0)

        sent = self.handle.bulkWrite(EP_OUT, self._setting, timeout=3000)
        if sent != len(self._setting):
            raise DslError(f"配置下发不完整: {sent}/{len(self._setting)}")

        self._ctl_write(CTL_INTRDY, bytes([BM_WR_INTRDY]))
        self._wait_status(BM_GPIF_DONE, 2.0)

        self._rx_buffer.clear()
        self._window_buf.clear()
        self._base_group = 0
        self._drain_raw()
        self._streaming = True
        self._submit_transfers()
        self._ctl_write(CTL_START)

        # 首个 512 字节为触发头。无数据时持续等待，停止采集会退出等待。
        while len(self._rx_buffer) < 512 and self._streaming:
            try:
                self._rx_buffer.extend(self._raw_queue.get(timeout=0.2))
            except queue.Empty:
                continue
        if len(self._rx_buffer) < 512:
            return
        self.trigger_header = bytes(self._rx_buffer[:512])
        del self._rx_buffer[:512]

    def _submit_transfers(self) -> None:
        self._transfers = []
        for _ in range(self.reader_threads):
            transfer = self.handle.getTransfer()
            transfer.setBulk(EP_IN, self.reader_chunk,
                             callback=self._on_transfer, user_data=None)
            transfer.submit()
            self._transfers.append(transfer)
        self._event_thread = threading.Thread(target=self._event_loop, daemon=True)
        self._event_thread.start()

    def _on_transfer(self, transfer) -> None:
        if transfer.getStatus() == usb1.TRANSFER_COMPLETED:
            length = transfer.getActualLength()
            if length:
                try:
                    self._raw_queue.put_nowait(bytes(transfer.getBuffer()[:length]))
                except queue.Full:
                    pass
        if self._streaming:
            try:
                transfer.submit()
            except usb1.USBError:
                pass

    def _event_loop(self) -> None:
        while self._streaming:
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError:
                break

    def _drain_raw(self) -> None:
        while True:
            try:
                self._raw_queue.get_nowait()
            except queue.Empty:
                return

    def read_samples(self, size: int = 65536, timeout: int = 200):
        """读取连续数据，返回 (cs, clk, mosi) 三路采样。"""
        if not self._streaming:
            return None
        try:
            self._rx_buffer.extend(self._raw_queue.get(timeout=timeout / 1000.0))
        except queue.Empty:
            return None
        for _ in range(31):
            try:
                self._rx_buffer.extend(self._raw_queue.get_nowait())
            except queue.Empty:
                break

        count = len(self.channels)
        group = count * 8
        usable = len(self._rx_buffer) // group * group
        if usable == 0:
            return None
        arr = np.frombuffer(bytes(self._rx_buffer[:usable]), dtype=np.uint8)
        del self._rx_buffer[:usable]
        bits = np.unpackbits(arr.reshape(-1, group), axis=1, bitorder="little")
        bits = bits.reshape(-1, count, 64).transpose(0, 2, 1).reshape(-1, count)
        return bits[:, 0], bits[:, 1], bits[:, 2]

    def read_windows(self, timeout: int = 200):
        """只解析 CS 有效窗口，返回 [(t_ns, clk_bits, mosi_bits), ...]。

        每 24 字节对应 3 通道各 64 个采样。先只展开 CS 找窗口，
        再对窗口内的 CLK/MOSI 展开，避免逐点解码全部采样。
        """
        if not self._streaming:
            return []
        try:
            self._window_buf.extend(self._raw_queue.get(timeout=timeout / 1000.0))
        except queue.Empty:
            return []
        for _ in range(31):
            try:
                self._window_buf.extend(self._raw_queue.get_nowait())
            except queue.Empty:
                break
        return self._scan_windows()

    def read_bits(self, timeout: int = 200, max_bytes: int = 262144):
        """读取一段原始采样并按通道展开，返回 (起始时间 ns, {通道: 位数组})。

        供 I2C/UART 使用：这两类协议没有 CS 窗口，需要完整位流。
        100 MSa/s 下每次只取一小块，避免一次展开过多采样造成积压。
        """
        if not self._streaming:
            return None
        try:
            self._window_buf.extend(self._raw_queue.get(timeout=timeout / 1000.0))
        except queue.Empty:
            return None
        for _ in range(2):
            if len(self._window_buf) >= max_bytes:
                break
            try:
                self._window_buf.extend(self._raw_queue.get_nowait())
            except queue.Empty:
                break

        count = len(self.channels)
        group_bytes = count * 8
        total = len(self._window_buf) // group_bytes
        if total == 0:
            return None

        arr = np.frombuffer(bytes(self._window_buf[:total * group_bytes]),
                            dtype=np.uint8).reshape(-1, group_bytes)
        t_ns = self._base_group * 64 * 1e9 / self.samplerate
        bits = {}
        for ch in self.channels:
            word = _CH_WORD.get(ch)
            if word is None or (word + 1) * 8 > group_bytes:
                continue
            bits[ch] = np.unpackbits(
                arr[:, word * 8:(word + 1) * 8], axis=1,
                bitorder="little").reshape(-1)

        del self._window_buf[:total * group_bytes]
        self._base_group += total
        return t_ns, bits

    def _scan_windows(self):
        count = len(self.channels)
        group_bytes = count * 8
        total = len(self._window_buf) // group_bytes
        if total == 0:
            return []
        arr = np.frombuffer(bytes(self._window_buf), dtype=np.uint8)
        arr = arr[:total * group_bytes].reshape(-1, group_bytes)
        # DSView 2.0 流按通道号倒序打包：最后一个字是编号最小的通道。
        cs = np.unpackbits(arr[:, group_bytes - 8:group_bytes], axis=1,
                           bitorder="little").reshape(-1)
        active = (cs == 0).astype(np.int8)

        diff = active[1:] - active[:-1]
        starts = np.flatnonzero(diff == 1) + 1
        ends = np.flatnonzero(diff == -1) + 1
        if active[0]:
            starts = np.concatenate(([0], starts))

        n = min(starts.size, ends.size)
        if n == 0:
            # 没有完整窗口时消费空闲前缀。CS 也可能一直保持有效电平，
            # 此时仅保留末尾足够覆盖一包的采样，避免未闭合窗口无限增长。
            if starts.size:
                idle_groups = max(int(starts[0]) // 64,
                                  total - self.carry_groups)
            else:
                idle_groups = total
            if idle_groups:
                del self._window_buf[:idle_groups * group_bytes]
                self._base_group += idle_groups
            return []
        starts = starts[:n]
        ends = ends[:n]

        windows = []
        last_end = 0
        for start, end in zip(starts, ends):
            if end >= active.size:
                break  # 窗口尚未闭合，留到下一批
            g0, b0 = divmod(int(start), 64)
            g1, b1 = divmod(int(end) - 1, 64)
            seg = arr[g0:g1 + 1]
            clk = np.unpackbits(seg[:, 0:8], axis=1, bitorder="little").reshape(-1)
            mosi = np.unpackbits(seg[:, 8:16], axis=1, bitorder="little").reshape(-1)
            length = (g1 - g0) * 64 + b1 + 1 - b0
            t_ns = (self._base_group * 64 + int(start)) * 1e9 / self.samplerate
            windows.append((t_ns, clk[b0:b0 + length], mosi[b0:b0 + length]))
            last_end = int(end)

        if last_end == 0:
            return []
        # 按组向上取整，保证剩余数据从窗口结束之后开始，不会产生半个窗口。
        cut_groups = (last_end + 63) // 64
        if cut_groups <= 0:
            return []
        del self._window_buf[:cut_groups * group_bytes]
        self._base_group += cut_groups
        return windows

    def overflowed(self) -> bool:
        try:
            return bool(self._hw_status() & BM_SYS_OVERFLOW)
        except usb1.USBError:
            return False

    def set_threshold(self, volts: float = 2.5) -> None:
        value = int(volts / 5.0 * 255)
        self._ctl_write(CTL_REG, bytes([value]), 0x78)

    def stop(self) -> None:
        if self.handle is None:
            return
        self._streaming = False
        try:
            self._ctl_write(CTL_I2C_REG, bytes([BM_FORCE_RDY]), CTR0_ADDR)
        except Exception:
            pass
        for transfer in self._transfers:
            try:
                transfer.cancel()
            except Exception:
                pass
        if self._event_thread is not None:
            self._event_thread.join(timeout=0.5)
            self._event_thread = None
        self._transfers = []
        try:
            self._ctl_write(CTL_STOP)
        except Exception:
            pass
        self._drain_raw()

    def close(self) -> None:
        if self.handle is not None:
            try:
                self.stop()
            except Exception:
                pass
            self._release(self.handle)
            self.handle = None
