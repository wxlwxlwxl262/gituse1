"""模拟数据源：生成正弦/斜坡数据用于无硬件时测试。"""

import math
import time
from typing import Dict, List

from .config import Config
from .decode import Packet, crc16

def _encode_fields(cfg: Config, values: Dict[str, float]) -> bytes:
    buf = bytearray()
    for f in cfg.fields:
        if f.crc:
            buf += crc16(bytes(buf)).to_bytes(f.size, f.endian)
            continue
        eng = values[f.name]
        code = int(round((eng - f.bias) / f.scale))
        lo = -(1 << (f.size * 8 - 1)) if f.signed else 0
        hi = (1 << (f.size * 8 - (1 if f.signed else 0))) - 1
        if not (lo <= code <= hi):
            raise ValueError(f"{f.name} 的值 {eng} 超出 {f.size * 8} 位范围")
        buf += code.to_bytes(f.size, f.endian, signed=f.signed)
    return bytes(buf)

class MockSource:
    def __init__(self, cfg: Config, packet_rate: float = 2000.0):
        self.cfg = cfg
        self.packet_rate = packet_rate
        self.queue = []
        self._stop = False

    def start(self): pass
    def stop(self): self._stop = True
    def start_capture(self): pass
    def pause(self): pass
    def close(self): pass

    def read_data(self):
        if self._stop: return []
        out = []
        interval = 1.0 / self.packet_rate
        t = time.time() % 100
        for i in range(10):
            values = {}
            for k, f in enumerate(self.cfg.fields):
                if f.fixed is not None:
                    values[f.name] = f.fixed * f.scale + f.bias
                elif f.counter:
                    values[f.name] = float(i % 256)
                elif f.crc:
                    values[f.name] = 0.0
                elif f.signed:
                    amp = 2.0 if f.unit == "V" else 1000.0
                    values[f.name] = amp * math.sin(2 * math.pi * (t + i*interval) * 2.0 + k * 0.7)
                else:
                    values[f.name] = float(int((t + i*interval) * 1000 * (k + 1)) % 50000)
            raw = _encode_fields(self.cfg, values)
            out.append(Packet(i, (t + i*interval) * 1e9, raw, values))
        time.sleep(interval * 10)
        return out
