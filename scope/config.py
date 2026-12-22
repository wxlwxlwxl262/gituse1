"""配置加载与字段表编译。"""

import json
from dataclasses import dataclass, field as dc_field
from typing import Dict, List, Optional


@dataclass
class Field:
    name: str
    offset: int
    size: int
    signed: bool
    endian: str
    scale: float
    bias: float
    unit: str
    label: str = ""
    fixed: Optional[int] = None
    crc: bool = False
    counter: bool = False


@dataclass
class Config:
    samplerate: int
    spi_freq: int
    ch_cs: int
    ch_clk: int
    ch_mosi: int
    cs_active_low: bool
    cpol: int
    cpha: int
    msb_first: bool
    min_pulse_ns: float
    fields: List[Field]
    packet_bytes: int
    display: List[str]
    exprs: Dict[str, object] = dc_field(default_factory=dict)
    counter_field: Optional[str] = None
    crc_check: bool = True
    protocol: str = "uart"
    i2c_scl: int = 1
    i2c_sda: int = 2
    i2c_samplerate: int = 100_000_000
    i2c_address: Optional[int] = None
    uart_rx: int = 2
    uart_baud: int = 115200
    uart_samplerate: int = 100_000_000

    @property
    def active_samplerate(self) -> int:
        if self.protocol == "i2c":
            return self.i2c_samplerate
        if self.protocol == "uart":
            return self.uart_samplerate
        return self.samplerate

    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(name)


def load(path: str) -> Config:
    with open(path, "r", encoding="utf-8") as fp:
        raw = json.load(fp)

    fields: List[Field] = []
    exprs: Dict[str, object] = {}
    counter_field: Optional[str] = None
    offset = 0
    for item in raw["fields"]:
        bits = int(item["bits"])
        if bits % 8 != 0:
            raise ValueError(f"字段 {item['name']} 的位数 {bits} 不是 8 的倍数")
        size = bits // 8
        fixed = item.get("fixed")
        if fixed is not None:
            fixed = int(fixed, 0) if isinstance(fixed, str) else int(fixed)
            if not 0 <= fixed < (1 << bits):
                raise ValueError(f"字段 {item['name']} 的固定值超出 {bits} 位范围")
        crc = bool(item.get("crc", False))
        if crc and bits != 16:
            raise ValueError(f"CRC 字段 {item['name']} 必须为 16 位")
        counter = bool(item.get("counter", False))
        if counter:
            if bits != 8:
                raise ValueError(f"包计数字段 {item['name']} 必须为 8 位")
            if counter_field is not None:
                raise ValueError("只能有一个包计数字段")
            counter_field = item["name"]
        fields.append(Field(
            name=item["name"], offset=offset, size=size,
            signed=item.get("type", "uint") == "int",
            endian=item.get("endian", "big"),
            scale=float(item.get("scale", 1.0)),
            bias=float(item.get("bias", 0.0)),
            unit=item.get("unit", ""),
            label=item.get("label", ""),
            fixed=fixed, crc=crc, counter=counter,
        ))
        expr = item.get("expr")
        if expr:
            exprs[item["name"]] = compile(expr, f"<{item['name']}>", "eval")
        offset += size

    ch = raw["channels"]
    i2c = raw.get("i2c", {})
    uart = raw.get("uart", {})
    address = i2c.get("address")
    return Config(
        samplerate=int(raw["samplerate"]),
        spi_freq=int(raw.get("spi_freq", 10000000)),
        ch_cs=int(ch["cs"]), ch_clk=int(ch["clk"]), ch_mosi=int(ch["mosi"]),
        cs_active_low=bool(raw.get("cs_active_low", True)),
        cpol=int(raw.get("cpol", 0)), cpha=int(raw.get("cpha", 0)),
        msb_first=bool(raw.get("msb_first", True)),
        min_pulse_ns=float(raw.get("min_pulse_ns", 40)),
        fields=fields, packet_bytes=offset,
        display=list(raw.get("display", [f.name for f in fields])),
        exprs=exprs, counter_field=counter_field,
        crc_check=bool(raw.get("crc_check", True)),
        protocol=str(raw.get("protocol", "uart")).lower(),
        i2c_scl=int(i2c.get("scl", 1)), i2c_sda=int(i2c.get("sda", 2)),
        i2c_samplerate=int(i2c.get("samplerate", 100_000_000)),
        i2c_address=None if address is None else int(address),
        uart_rx=int(uart.get("rx", 2)),
        uart_baud=int(uart.get("baud", 115200)),
        uart_samplerate=int(uart.get("samplerate", 100_000_000)),
    )
