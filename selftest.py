"""离线自测：编码 -> 生成波形 -> 解码 -> 比对。"""

import sys

from scope import config, decode, mock


def run(cfg_path: str) -> bool:
    cfg = config.load(cfg_path)
    print(f"包长: {cfg.packet_bytes} 字节 / {cfg.packet_bytes * 8} 位")
    print(f"采样率: {cfg.samplerate / 1e6:g} MSa/s, SPI: {cfg.spi_freq / 1e6:g} MHz, "
          f"模式: CPOL={cfg.cpol} CPHA={cfg.cpha}, {'MSB' if cfg.msb_first else 'LSB'} first")

    sent = mock.make_values(cfg, 8)
    cs, clk, mosi = mock.make_waveform(cfg, sent, gap_us=100)
    print(f"波形长度: {len(cs)} 采样点 ({len(cs) / cfg.samplerate * 1e3:.2f} ms)")

    packets, stats = decode.decode(cfg, cs, clk, mosi)
    print(f"分包: 总 {stats.packets_total}, 有效 {stats.packets_good}, "
          f"丢弃 {stats.packets_bad}, 残缺位 {stats.bits_bad}")

    if stats.packets_good != len(sent):
        print("失败: 包数不匹配")
        return False

    ok = True
    for idx, (pkt, expect) in enumerate(zip(packets, sent)):
        for f in cfg.fields:
            if f.crc:
                continue
            got = pkt.values[f.name]
            want = expect[f.name]
            if abs(got - want) > max(1e-9, abs(want) * 1e-9 + f.scale):
                print(f"失败: 包{idx} 字段 {f.name} 得到 {got} 期望 {want}")
                ok = False
    if ok:
        print("通过: 全部字段与原始值一致")
        p = packets[0]
        print(f"示例包0 @ {p.t_ns / 1000:.1f} us: "
              + ", ".join(f"{k}={v:.3f}{cfg.field(k).unit}" for k, v in p.values.items()))
    return ok


if __name__ == "__main__":
    sys.exit(0 if run(sys.argv[1] if len(sys.argv) > 1 else "config.json") else 1)
