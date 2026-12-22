# DSLogic SPI 采集上位机 使用说明

用 DSLogic Basic（USB2）采集单片机 SPI 上的自定义数据包，实时解析成 6 路数值曲线。
区别于示波器的数字波形显示：这里直接给出每条通道的**数值曲线**。

---

## 1. 环境准备

需要 Python 3.9+，并安装以下依赖：

```powershell
pip install numpy pyside6 pyqtgraph pyusb libusb1
```

> `libusb1` 用于高速异步读取，`pyusb` 用于设备枚举和固件加载，两者都需要。

设备接线（与 DSView 相同）：`CH0 = CS`、`CH1 = CLK`、`CH2 = MOSI`。

---

## 2. 启动

```powershell
cd C:\Users\小新\Documents\Trae-CN\default
python main.py
```

启动后会自动初始化 DSLogic（加载固件、配置 FPGA），状态栏显示“DSLogic 已就绪”即可采集。

---

## 3. 界面操作

| 控件 | 作用 |
|---|---|
| 开始采集 / 停止采集 | 开始时会清空旧数据；停止时设备保持连接，再次开始立即出数 |
| 清空 | 清空当前曲线和临时数据 |
| 导出 CSV | 把当前缓冲区数据保存为 CSV（不点就不写任何文件） |
| 切换到 DSView | 把设备交还给 DSView 使用 |
| 数据源 | “DSLogic 设备”为真实采集，“模拟数据”用于无硬件时看界面效果 |
| 显示窗口 | 曲线保留的时间长度 |
| 自动滚动 | 采集时跟随最新数据；暂停后自动放开，方便缩放查看 |
| 时间游标 | 勾选后在所有子图显示两条竖线，可拖动；松手自动吸附到实际采样点，底部显示对应序号、t1、t2 和 Δt |
| 幅度游标 | 勾选后在鼠标所在通道显示两条横线，可拖动；松手吸附到该通道实际值，底部显示 y1、y2 和 Δy |
| 显示通道 | 下拉菜单逐个勾选通道；取消后该通道隐藏，其余通道自动铺满且时间轴自动转移 |

### 鼠标操作

| 位置 / 操作 | 效果 |
|---|---|
| 曲线区内滚轮 | 只缩放该通道幅度 |
| 底部时间轴滚轮 | 只缩放时间（所有子图联动） |
| 左侧数值轴滚轮 | 只缩放该通道幅度 |
| 左键拖动 | 平移时间轴 |
| 右键拖动 | 横向缩放 |
| A 键 | 自动适配全部数据 |
| 鼠标悬停 | 自动对齐最近的采集点，提示固定显示该点的序号、时间和数值，并用圆点高亮；同一段内移动鼠标不会漂移 |
| 拖动游标线 | 移动测量标尺，松开后吸附到最近的采集点，读数实时更新 |
| 拖动通道分隔条 | 调整上下两个通道的高度，互不重叠；可把不用的通道拖得很小或直接用"显示通道"隐藏 |

### 右上角计数

| 显示 | 含义 |
|---|---|
| 包 / 速率 | 已显示包数、当前包速率 |
| 坏帧 | 时钟沿数量不对、帧头不是 `0x5A` 或 CRC 校验失败，该包被丢弃 |
| 丢弃 | 程序内部队列满导致丢弃（正常应为 0） |
| 丢包 | 按包计数跳变统计出的漏包（正常应为 0） |
| 设备溢出! | USB 取数跟不上，设备侧丢数据（正常不应出现） |

窗口最下方一行显示上述包信息；出现坏帧、丢弃、丢包或设备溢出时该行文字变红，并附带最近一次的包错误原因（帧头错误 / CRC 校验失败 / 有效时钟沿不足）。点击“清空”会同时复位这些计数和错误提示。

---

## 4. 配置文件 config.json

```json
{
  "protocol": "spi",
  "samplerate": 100000000,
  "spi_freq": 10000000,
  "channels": { "cs": 0, "clk": 1, "mosi": 2 },
  "cs_active_low": true,
  "cpol": 0,
  "cpha": 0,
  "msb_first": true,
  "min_pulse_ns": 40,
  "i2c": { "scl": 1, "sda": 2, "samplerate": 10000000, "address": null },
  "uart": { "rx": 2, "baud": 115200, "samplerate": 2000000 },
  "fields": [
    { "name": "header", "bits": 8, "type": "uint", "endian": "big", "fixed": "0x5A" },
    { "name": "count", "bits": 8, "type": "uint", "endian": "big", "counter": true },
    { "name": "ch1", "label": "pwmCal", "bits": 32, "type": "int", "endian": "big", "scale": 1.0, "unit": "" },
    { "name": "crc", "bits": 16, "type": "uint", "endian": "big", "crc": true }
  ],
  "display": ["ch1"]
}
```

当前包格式为 28 字节（224 位）：

```text
0x5A | 包计数(1B) | ch1..ch6 (6×int32，高字节在前) | CRC16(2B，高字节在前)
```

CRC 参数：多项式 `0x1021`，初始余数 `0xA1EC`，覆盖从起始字节 `0x5A` 到 CRC 之前的全部字节。

### 协议参数

工具栏“协议”可随时在 SPI / I2C / UART 之间切换；切换会停止采集、清空旧数据并按该协议重新配置设备和采样率。I2C 模式下可直接选择 SCL / SDA 通道，UART 模式下可选择 RX 通道并输入任意波特率，修改后重新开始采集生效。

| 键 | 说明 |
|---|---|
| `protocol` | 启动时默认协议：`spi`、`i2c`、`uart` |
| `i2c.scl` / `i2c.sda` | I2C 的 SCL / SDA 对应物理通道，默认 CH1 / CH2 |
| `i2c.samplerate` | I2C 采样率，默认 100 MSa/s |
| `i2c.address` | 7 位从机地址；填 `null` 表示不过滤，填数值则只保留该地址的数据 |
| `uart.rx` | UART 接收线对应物理通道，默认 CH2 |
| `uart.baud` | 波特率，默认 115200；UART 模式下工具栏可直接输入任意值（支持 22M 等非标准波特率），改完后重新开始采集生效。数据格式固定 8N1 |
| `uart.samplerate` | UART 采样率，默认 100 MSa/s |

三种协议解出的字节流都按同一套 `fields` 定义成帧，因此换接口不需要改字段表。

### 全局参数

| 键 | 说明 |
|---|---|
| `samplerate` | SPI 采样率，建议 `100000000`（100 MSa/s） |
| `spi_freq` | SPI 时钟频率，用于校验位宽，需与实际接近 |
| `channels` | CS / CLK / MOSI 对应的物理通道号 |
| `cs_active_low` | 片选是否低有效，通常 `true` |
| `cpol` / `cpha` | SPI 模式，决定采样沿 |
| `msb_first` | 是否高位先发 |
| `min_pulse_ns` | 最小脉宽，用于滤除毛刺 |
| `crc_check` | 是否启用 CRC 校验，默认 `true`；工具栏“CRC 校验”勾选框可随时切换，关闭后只校验帧头 |

### 字段参数

| 键 | 说明 |
|---|---|
| `name` | 内部标识，不能重复 |
| `bits` | 位宽，必须是 8 的倍数 |
| `type` | `int` 有符号 / `uint` 无符号 |
| `endian` | `big` 高字节在前 / `little` |
| `scale` / `bias` | 换算：显示值 = 原始值 × scale + bias |
| `unit` | 单位，显示在子图标题里 |
| `label` | 子图标题和 CSV 表头的显示名称，留空则用 `name` |
| `fixed` | 固定值校验，如帧头 `"0x5A"`，不匹配则丢弃该包 |
| `crc` | `true` 时该字段（必须 16 位）为 CRC16 校验值，覆盖起始字节到 CRC 之前的所有字节，不匹配则丢弃该包 |
| `counter` | `true` 时该字段（必须 8 位）为包计数，取值 0~255 循环，用于精确统计丢包 |
| `expr` | 自定义变换表达式，见下节 |

`display` 决定显示哪些字段、以及子图顺序。

---

## 5. 自定义算法（expr）

给任意字段加 `expr`，即可对该路数据做变换，结果显示和导出都用变换后的值。

```json
{ "name": "ch1", "expr": "ch1 * 0.1" }
{ "name": "ch2", "expr": "abs(ch2)" }
{ "name": "ch3", "expr": "ch3 * 0.01 - ch1 * 0.02" }
```

- 表达式可以引用**任意字段的原始值**；
- 可用函数：`abs min max round int float sin cos tan sqrt log log10 exp floor ceil`，常量 `pi` 等；
- 每包计算一次（约 6000 次/秒），请保持表达式简单。

### 常用示例

| 目的 | 写法 |
|---|---|
| 换算成电压（12 位 ADC，0~4095 对应 0~3.3V） | `ch1 * 3.3 / 4095` |
| 换算成百分比（0~200 对应 0~100%） | `ch1 * 0.5` |
| 计数换算成角度（16 位编码） | `ch1 * 360 / 65536` |
| 取绝对值 | `abs(ch2)` |
| 反向显示 | `-ch1` |
| 偏置校正 | `ch1 - 25` |
| 两路相减 | `ch1 - ch4` |
| 两路相加 | `ch1 + ch4` |
| 两路比值（防止除零） | `ch1 / (ch4 if ch4 != 0 else 1)` |
| 用一路作为另一路的增益 | `ch1 * ch4 / 100` |
| 限幅到 ±100 | `max(-100, min(100, ch1))` |
| 量化到 10 的整数倍 | `round(ch1 / 10) * 10` |
| 求平方（功率） | `ch1 * ch1` |
| 转 dB（20·log10） | `20 * log10(abs(ch1) + 1e-9)` |
| 提取某一位（第 3 位） | `(int(ch1) >> 3) & 1` |
| 符号函数（-1/0/1） | `(ch1 > 0) - (ch1 < 0)` |
| 三路合成 | `ch1 + ch2 * 0.5 + ch3 * 0.25` |

### 同时配置多个通道

```json
"fields": [
  { "name": "header", "bits": 8,  "type": "uint", "endian": "big", "fixed": "0x5A" },
  { "name": "count",  "bits": 8,  "type": "uint", "endian": "big", "counter": true },
  { "name": "ch1", "label": "电压",   "bits": 32, "type": "int", "endian": "big", "expr": "ch1 * 3.3 / 4095", "unit": "V" },
  { "name": "ch2", "label": "偏差",   "bits": 32, "type": "int", "endian": "big", "expr": "ch2 - ch1" },
  { "name": "ch3", "label": "占空比", "bits": 32, "type": "int", "endian": "big", "expr": "ch3 * 100 / 200", "unit": "%" },
  { "name": "ch4", "label": "原始值", "bits": 32, "type": "int", "endian": "big" },
  { "name": "ch5", "label": "功率",   "bits": 32, "type": "int", "endian": "big", "expr": "ch1 * ch5 / 1000" },
  { "name": "ch6", "label": "绝对值", "bits": 32, "type": "int", "endian": "big", "expr": "abs(ch6)" },
  { "name": "crc",   "bits": 16, "type": "uint", "endian": "big", "crc": true }
]
```

> 表达式之间互不影响：每条 `expr` 里引用的都是**原始解码值**，所以 `ch2 - ch1` 用的是未换算的 ch1。
> 如果确实需要“用换算后的 ch1 参与计算”，请在表达式里自己写完整换算，例如 `ch2 - ch1 * 3.3 / 4095`。

---

## 6. 与 DSView 交替使用

同一时间只能一个软件占用设备，但**不需要重新插拔或重新上电**：

| 方向 | 操作 |
|---|---|
| 本上位机 → DSView | 点“停止采集”或“切换到 DSView”，状态栏提示“可以打开 DSView”后再打开 |
| DSView → 本上位机 | 关闭 DSView，启动本上位机即可自动切换固件 |
| 关闭本程序 | 会自动把设备交还给 DSView |

---

## 7. CSV 导出

点“导出 CSV”后选择保存路径：

```csv
time_s,pwmCal,adcPid,pidTemp,iCal,pCal,dCal
0.000871234,56,-94,156,-192,156,-192
```

- 第一列是包头时间（秒）；
- 其余列是 6 个字段（用 `label` 作为表头）；
- UTF-8 BOM 编码，Excel 双击可直接打开；
- 导出的是内存中的数据，上限 30 万行（约 5 分钟 @1000 包/s）。

---

## 8. 常见问题

**采集速率只有几十包/秒**
检查是否还在用旧的缓冲模式；当前版本是流式采集，应接近 1000 包/s。

**曲线是直线**
确认单片机数据本身在变化，并放大“显示窗口”观察；也可能是 `expr` 把数据压平了。

**找不到设备 / 打不开**
另一个软件（DSView）可能正占用设备，先关闭它。必要时拔插 USB 一次。

**坏帧持续增加**
检查 `cpol/cpha`、`msb_first`、`channels` 是否与实际接线一致；也可能是信号质量或电平阈值问题。

**丢包或设备溢出**
USB 带宽不足，检查是否有其他程序占用大量 USB 或 CPU。

---

## 9. 文件结构

| 文件 | 作用 |
|---|---|
| `main.py` | 程序入口 |
| `config.json` | 采集与协议配置 |
| `scope/app.py` | 界面与绘图 |
| `scope/dsl.py` | DSView 2.0 固件 + 流式采集、CS 窗口扫描 |
| `scope/decode.py` | SPI 解码、字段解析、表达式变换 |
| `scope/source.py` | 采集线程与队列 |
| `scope/config.py` | 配置加载 |
| `scope/mock.py` | 模拟数据源 |
| `selftest.py` | 离线自测（编码→模拟波形→解码） |
| `tools/dsview/DSLogicBasic.fw` | DSView 2.0 FX2 固件 |
