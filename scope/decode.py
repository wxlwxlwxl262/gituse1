"""解码器：字节流重组 -> 字段取值 -> 表达式变换。"""

import math
from dataclasses import dataclass
from typing import Dict, List, Optional

from .config import Config, Field

_EXPR_ENV = {
    name: getattr(math, name) for name in dir(math) if not name.startswith("_")
}
_EXPR_ENV.update({"abs": abs, "min": min, "max": max, "round": round,
                  "int": int, "float": float})

_CRC_POLY = 0x1021
_CRC_INIT = 0xA1EC

def _build_crc_table() -> List[int]:
    table = []
    for byte in range(256):
        rem = byte << 8
        for _ in range(8):
            rem = ((rem << 1) ^ _CRC_POLY) & 0xFFFF if rem & 0x8000 else (rem << 1) & 0xFFFF
        table.append(rem)
    return table

_CRC_TABLE = _build_crc_table()

def crc16(data) -> int:
    rem = _CRC_INIT
    for b in data:
        rem = ((rem << 8) ^ _CRC_TABLE[(rem >> 8) ^ b]) & 0xFFFF
    return rem

@dataclass
class Packet:
    index: int
    t_ns: float
    raw: bytes
    values: Dict[str, float]

@dataclass
class DecodeStats:
    packets_total: int = 0
    packets_good: int = 0
    packets_bad: int = 0
    bits_bad: int = 0

def _apply_exprs(exprs: Dict[str, object], values: Dict[str, float]) -> Dict[str, float]:
    env = {"__builtins__": {}}
    env.update(_EXPR_ENV)
    env.update(values)
    out = dict(values)
    for name, code in exprs.items():
        out[name] = float(eval(code, env))
    return out

def _parse_fields(raw: bytes, fields: List[Field],
                  exprs: Optional[Dict[str, object]] = None,
                  crc_check: bool = True) -> Optional[Dict[str, float]]:
    values = {}
    for f in fields:
        chunk = raw[f.offset:f.offset + f.size]
        code = int.from_bytes(chunk, f.endian, signed=f.signed)
        if f.fixed is not None and code != f.fixed:
            return None
        if f.crc and crc_check and crc16(raw[:f.offset]) != code:
            return None
        values[f.name] = code * f.scale + f.bias
    if exprs:
        values = _apply_exprs(exprs, values)
    return values

def parse_packet(cfg: Config, raw: bytes) -> Optional[Dict[str, float]]:
    if len(raw) != cfg.packet_bytes:
        return None
    return _parse_fields(raw, cfg.fields, cfg.exprs, cfg.crc_check)

def packet_error(cfg: Config, raw: bytes) -> str:
    if len(raw) != cfg.packet_bytes:
        return "包长不符"
    for f in cfg.fields:
        code = int.from_bytes(raw[f.offset:f.offset + f.size], f.endian, signed=f.signed)
        if f.fixed is not None and code != f.fixed:
            return "帧头错误"
        if f.crc and cfg.crc_check and crc16(raw[:f.offset]) != code:
            return "CRC 校验失败"
    return ""

class FrameAssembler:
    def __init__(self, cfg: Config, max_bytes: int = 8192):
        self.cfg = cfg
        self.buf = bytearray()
        self.ts: List[float] = []
        self.max_bytes = max_bytes
        self.last_error = ""

    def feed(self, events) -> tuple:
        for t_ns, byte in events:
            self.buf.append(byte)
            self.ts.append(t_ns)

        packets: List[Packet] = []
        bad = 0
        n = self.cfg.packet_bytes
        while True:
            i = self.buf.find(0x5A)
            if i < 0:
                if len(self.buf) > self.max_bytes:
                    cut = len(self.buf) - 1
                    del self.buf[:cut]
                    del self.ts[:cut]
                break
            if len(self.buf) - i < n:
                if i:
                    del self.buf[:i]
                    del self.ts[:i]
                break
            raw = bytes(self.buf[i:i + n])
            values = _parse_fields(raw, self.cfg.fields, self.cfg.exprs, self.cfg.crc_check)
            if values is None:
                bad += 1
                self.last_error = packet_error(self.cfg, raw)
                del self.buf[:i + 1]
                del self.ts[:i + 1]
                continue
            packets.append(Packet(index=len(packets), t_ns=self.ts[i], raw=raw, values=values))
            del self.buf[:i + n]
            del self.ts[:i + n]
        return packets, bad
