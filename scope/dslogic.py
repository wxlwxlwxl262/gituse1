"""DSLogic USB2 设备驱动：按照 libsigrok dreamsourcelab-dslogic 协议实现。

流程：打开设备 -> 校验固件版本 -> 下发 FPGA bitstream -> 配置电压阈值
      -> 停止 / 配置 FPGA / 启动采集 -> 读取 64 位轮询数据并解交织。
"""

import hashlib
import struct
import time
from typing import List, Optional

import numpy as np
import usb.core
import usb.util

try:
    import libusb_package
    _BACKEND = libusb_package.get_libusb1_backend()
except ImportError:  # 系统已安装 libusb 时可用默认后端
    _BACKEND = None

VID = 0x2A0E
PID_DSLOGIC_BASIC = 0x0021

CMD_GET_FW_VERSION = 0xB0
CMD_GET_REVID = 0xB1
CMD_START = 0xB2
CMD_CONFIG = 0xB3
CMD_SETTING = 0xB4
CMD_WR_REG = 0xB8

DS_ADDR_VTH = 0x78

DS_MODE_LA = 1 << 4
DS_MODE_SAMPLE_WIDE = 1 << 5
DS_MODE_STREAM = 1 << 12
DS_MODE_STOP = 1 << 7

DS_CFG_START = 0xF5A5F5A5
DS_CFG_END = 0xFA5AFA5A
DS_CFG_MODE = (0 << 8) | 1
DS_CFG_DIVIDER = (1 << 8) | 2
DS_CFG_COUNT = (3 << 8) | 2
DS_CFG_TRIG_POS = (5 << 8) | 2
DS_CFG_TRIG_GLB = (7 << 8) | 1
DS_CFG_CH_EN = (8 << 8) | 1
DS_CFG_TRIG = (64 << 8) | 160

MAX_LOGIC_SAMPLERATE = 100_000_000
FPGA_UPLOAD_DELAY = 0.01
TRIGGER_POS_SIZE = 512
EP_OUT = 0x02
EP_IN = 0x86

# DSView 2.0 控制协议，仅用于退出时交接设备。
DSL_CMD_CTL_WR = 0xB0
DSL_CMD_CTL_RD_PRE = 0xB1
DSL_CMD_CTL_RD = 0xB2
DSL_CTL_FW_VERSION = 0
DSL_CTL_HW_STATUS = 2
DSL_CTL_PROG_B = 3
DSL_BM_FPGA_DONE = 1 << 6
DSL_BM_FPGA_INIT_B = 1 << 5
DSL_BM_WR_PROG_B = 1 << 2
# DreamSourceLab/DSView 官方提交 f17c612cb1d600a50ca4cdf804967770364b4f08。
DSVIEW_FIRMWARE_SHA256 = "211e502f3dc149880b114f4c6ee2092b7d5447e3bdcfe237b0aaadce6622021a"


class DsLogicError(RuntimeError):
    pass


class DsLogic:
    """DSLogic Basic 采集设备。"""

    def __init__(self, bitstream_path: str, pid: int = PID_DSLOGIC_BASIC,
                 firmware_path: Optional[str] = None,
                 dsview_firmware_path: Optional[str] = None):
        self.bitstream_path = bitstream_path
        self.firmware_path = firmware_path
        self.dsview_firmware_path = dsview_firmware_path
        self.pid = pid
        self.dev = None
        self.channels: List[int] = [0, 1, 2]
        self.samplerate = 100_000_000
        self.continuous = True
        self.limit_samples = 0
        self.firmware = None
        self._rx_buffer = bytearray()

    # ---------- 设备控制 ----------
    def _find(self):
        return usb.core.find(idVendor=VID, idProduct=self.pid, backend=_BACKEND)

    def open(self) -> None:
        dev = self._find()
        if dev is None:
            raise DsLogicError("未找到 DSLogic 设备")
        self.dev = dev
        self._claim(dev)

        version = self._read_fw_version()
        if version is None or version[0] != 1:
            if not self.firmware_path:
                raise DsLogicError("设备固件不兼容，且未提供本上位机固件")
            self._upload_fx2(dev, self.firmware_path)
            dev = self._wait_for_device(6.0)
            self.dev = dev
            self._claim(dev)
            version = self._read_fw_version()
            if version is None:
                raise DsLogicError("固件上传后仍无法读取版本")

        self.firmware = version
        if version[0] != 1:
            raise DsLogicError(f"固件版本不兼容: {version}")
        self._upload_fpga()

    def _claim(self, dev) -> None:
        try:
            dev.set_configuration()
        except usb.core.USBError:
            pass
        usb.util.claim_interface(dev, 0)

    def _read_fw_version(self) -> Optional[tuple]:
        try:
            raw = self._ctrl_in(CMD_GET_FW_VERSION, 2)
        except usb.core.USBError:
            return None
        if len(raw) < 2:
            return None
        return (raw[0], raw[1])

    def _upload_fx2(self, dev, firmware_path: str,
                    expected_sha256: Optional[str] = None) -> None:
        with open(firmware_path, "rb") as fp:
            blob = fp.read()
        if expected_sha256 is not None:
            digest = hashlib.sha256(blob).hexdigest()
            if digest != expected_sha256:
                raise DsLogicError("DSView 固件哈希校验失败")
        dev.ctrl_transfer(0x40, 0xA0, 0xE600, 0, b"\x01", timeout=200)
        for offset in range(0, len(blob), 4096):
            dev.ctrl_transfer(0x40, 0xA0, offset, 0, blob[offset:offset + 4096], timeout=500)
        dev.ctrl_transfer(0x40, 0xA0, 0xE600, 0, b"\x00", timeout=200)
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass

    def _wait_for_device(self, timeout: float):
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.2)
            dev = self._find()
            if dev is not None:
                time.sleep(0.3)
                return dev
        raise DsLogicError("固件上传后设备未重新枚举")

    def _dsl_write(self, dest: int, data: bytes, offset: int = 0) -> None:
        header = struct.pack("<BHB", dest, offset, len(data))
        self.dev.ctrl_transfer(0x40, DSL_CMD_CTL_WR, 0, 0,
                               header + data, timeout=3000)

    def _dsl_read(self, dest: int, size: int, offset: int = 0) -> bytes:
        header = struct.pack("<BHB", dest, offset, size)
        self.dev.ctrl_transfer(0x40, DSL_CMD_CTL_RD_PRE, 0, 0,
                               header, timeout=3000)
        time.sleep(0.01)
        return bytes(self.dev.ctrl_transfer(0xC0, DSL_CMD_CTL_RD, 0, 0,
                                            size, timeout=3000))

    def handoff_to_dsview(self) -> None:
        """恢复 DSView 2.0 固件，并让其下次启动时重新配置 FPGA。"""
        if not self.dsview_firmware_path:
            raise DsLogicError("未提供 DSView 2.0 固件")
        if self.dev is None:
            raise DsLogicError("设备未打开")

        self.stop()
        self.firmware = None
        self._upload_fx2(self.dev, self.dsview_firmware_path,
                         DSVIEW_FIRMWARE_SHA256)
        self.dev = self._wait_for_device(6.0)
        self._claim(self.dev)

        raw = self._dsl_read(DSL_CTL_FW_VERSION, 2)
        if len(raw) != 2 or raw[0] != 2:
            raise DsLogicError(f"DSView 固件版本不正确: {bytes(raw).hex()}")
        self.firmware = (raw[0], raw[1])

        # 只清除 FPGA；DSView 启动时会加载其安装目录中的 Basic bitstream。
        self._dsl_write(DSL_CTL_PROG_B, bytes([~DSL_BM_WR_PROG_B & 0xFF]))
        self._dsl_write(DSL_CTL_PROG_B, bytes([DSL_BM_WR_PROG_B]))
        deadline = time.time() + 2.0
        while time.time() < deadline:
            status = self._dsl_read(DSL_CTL_HW_STATUS, 1)[0]
            if status & DSL_BM_FPGA_INIT_B and not status & DSL_BM_FPGA_DONE:
                return
            time.sleep(0.01)
        raise DsLogicError("清除旧 FPGA 配置超时")

    def close(self) -> None:
        if self.dev is not None:
            if self.firmware is not None and self.firmware[0] == 1:
                try:
                    self.stop()
                except Exception:
                    pass
            try:
                usb.util.release_interface(self.dev, 0)
                usb.util.dispose_resources(self.dev)
            except Exception:
                pass
            self.dev = None

    def _ctrl_out(self, request: int, data: bytes) -> None:
        self.dev.ctrl_transfer(0x40, request, 0, 0, data, timeout=3000)

    def _ctrl_in(self, request: int, size: int) -> bytes:
        return bytes(self.dev.ctrl_transfer(0xC0, request, 0, 0, size, timeout=3000))

    def _get_fw_version(self) -> tuple:
        raw = self._ctrl_in(CMD_GET_FW_VERSION, 2)
        return (raw[0], raw[1])

    def _upload_fpga(self) -> None:
        with open(self.bitstream_path, "rb") as fp:
            blob = fp.read()
        self._ctrl_out(CMD_CONFIG, b"\x00\x00\x00")
        time.sleep(FPGA_UPLOAD_DELAY)
        sent = self.dev.write(EP_OUT, blob, timeout=5000)
        if sent != len(blob):
            raise DsLogicError(f"FPGA bitstream 下发不完整: {sent}/{len(blob)}")

    def set_threshold(self, volts: float = 2.5) -> None:
        value = int((volts / 5.0) * 255)
        cmd = (value | (DS_ADDR_VTH << 8)).to_bytes(2, "little")
        self._ctrl_out(CMD_WR_REG, cmd)

    # ---------- 配置 ----------
    def _fpga_config(self) -> bytes:
        divider = int(np.ceil(MAX_LOGIC_SAMPLERATE / self.samplerate))
        mode = 0
        if self.continuous:
            mode |= DS_MODE_STREAM
        ch_en = 0
        for ch in self.channels:
            ch_en |= 1 << ch
        trig_glb = (len(self.channels) << 4) | 0

        def u16(values) -> bytes:
            return struct.pack("<16H", *values)

        blob = b"".join([
            struct.pack("<I", DS_CFG_START),
            struct.pack("<HH", DS_CFG_MODE, mode),
            struct.pack("<HI", DS_CFG_DIVIDER, divider),
            struct.pack("<HI", DS_CFG_COUNT, self.limit_samples // 16),
            struct.pack("<HI", DS_CFG_TRIG_POS, 0),
            struct.pack("<HH", DS_CFG_TRIG_GLB, trig_glb),
            struct.pack("<HH", DS_CFG_CH_EN, ch_en),
            struct.pack("<H", DS_CFG_TRIG),
            u16([0xFFFF] * 16),
            u16([0xFFFF] * 16),
            u16([0] * 16),
            u16([0] * 16),
            u16([0] * 16),
            u16([0] * 16),
            u16([2] * 16),
            u16([2] * 16),
            struct.pack("<16I", *([0] * 16)),
            struct.pack("<I", DS_CFG_END),
        ])
        if len(blob) != 360:
            raise DsLogicError(f"配置结构长度错误: {len(blob)}")
        return blob

    def start(self) -> None:
        self._rx_buffer.clear()
        self._ctrl_out(CMD_START, bytes([DS_MODE_STOP, 0, 0]))

        # 清除上一次采集残留的 USB 数据，避免与本批采样混合。
        deadline = time.time() + 0.2
        while time.time() < deadline:
            try:
                self.dev.read(EP_IN, 65536, timeout=10)
            except usb.core.USBTimeoutError:
                break

        blob = self._fpga_config()
        length = len(blob) // 2
        self._ctrl_out(CMD_SETTING, bytes([length & 0xFF, (length >> 8) & 0xFF, 0]))
        sent = self.dev.write(EP_OUT, blob, timeout=3000)
        if sent != len(blob):
            raise DsLogicError(f"FPGA 配置下发不完整: {sent}/{len(blob)}")

        self._ctrl_out(CMD_START, bytes([DS_MODE_LA | DS_MODE_SAMPLE_WIDE, 0, 0]))

        try:
            self.dev.read(EP_IN, TRIGGER_POS_SIZE, timeout=50)
        except usb.core.USBError:
            pass

    def stop(self) -> None:
        if self.dev is not None:
            try:
                self._ctrl_out(CMD_START, bytes([DS_MODE_STOP, 0, 0]))
            except Exception:
                pass

    # ---------- 数据 ----------
    def read_samples(self, nbytes: int = 65536, timeout: int = 1000) -> Optional[tuple]:
        """读取一块数据，返回 (cs, clk, mosi) 三路采样。"""
        try:
            raw = self.dev.read(EP_IN, nbytes, timeout=timeout)
        except usb.core.USBTimeoutError:
            return None
        self._rx_buffer.extend(raw)
        count = len(self.channels)
        group_bytes = count * 8
        size = len(self._rx_buffer) // group_bytes * group_bytes
        if size == 0:
            return None
        data = np.frombuffer(bytes(self._rx_buffer[:size]), dtype="<u8")
        del self._rx_buffer[:size]
        words = data.reshape(-1, count)
        bits = ((words[:, :, None] >> np.arange(64, dtype="<u8")) & 1).astype(np.uint8)
        bits = bits.transpose(0, 2, 1).reshape(-1, count)
        return bits[:, 0], bits[:, 1], bits[:, 2]
