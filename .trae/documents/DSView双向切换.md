# Context

本上位机与 DSView 不能直接交替使用，不是单纯 USB 占用问题，而是两者使用不同固件：本上位机使用 sigrok FX2 1.x 和旧 FPGA 协议，DSView 使用 FX2 2.0、HDL 0x0E。当前关闭本上位机只释放 USB，设备 RAM 中仍保留旧固件，导致 DSView 退出；重新上电后恢复 DSView 兼容状态。

目标：停止或关闭本上位机后可直接打开 DSView；关闭 DSView 后可直接启动本上位机，无需手动重新上电。

# 实施方案

1. **补齐官方 DSView FX2 资源**
   - 新增 `tools/dsview/DSLogicBasic.fw`。
   - 使用 DreamSourceLab/DSView 官方历史提交 `f17c612cb1d600a50ca4cdf804967770364b4f08` 中的文件；该版本对应源码明确要求 FX2 2.0。
   - 记录来源及哈希，不使用 sigrok 的 1.x 文件替代，也不修改 DSView 安装目录。

2. **让设备驱动支持双向固件切换**
   - 修改 `scope/dslogic.py`。
   - 将 `_upload_fx2()` 改为可指定固件路径；`open()` 在读取失败或主版本不是 1 时，都主动加载本上位机的 1.x 固件，再加载现有旧 FPGA bitstream。
   - 增加 DSView 2.0 控制传输封装：写请求 `0xB0`，读准备 `0xB1`，读请求 `0xB2`，控制头采用紧凑 `<BHB` 布局。
   - 新增 `handoff_to_dsview()`：停止采集、上传官方 2.0 FX2、等待重新枚举并验证版本；随后通过 `DSL_CTL_PROG_B` 将 PROG_B 拉低再拉高，清除旧 FPGA 配置，并以超时方式检查 `FPGA_DONE` 已清除。
   - 不向设备上传 DSView FPGA 文件。DSView 下次启动检测到 `FPGA_DONE=0` 后，会使用其安装目录现有的 `DSLogicBasic.bin` 自行配置。

3. **在采集线程退出时完成交接**
   - 修改 `scope/source.py`。
   - 仅在本上位机固件已成功打开设备时执行 `handoff_to_dsview()`，避免初始化失败或设备被其他程序占用时误操作。
   - 保留并上报交接错误，不再静默吞掉；最后仍释放 USB 接口和资源。

4. **让界面等待切换完成**
   - 修改 `scope/app.py` 的停止和 `closeEvent` 路径。
   - 停止/关闭时禁用开始按钮，等待采集线程完成固件交接后再允许再次启动；状态栏显示“正在切换到 DSView”“可以打开 DSView”或具体失败原因。
   - 防止交接尚未完成时重复启动本上位机。

# 验证

1. 运行 `python selftest.py`，确认 SPI 数据格式和解码功能没有回归。
2. 用临时模拟 USB 测试检查：2.x 固件会触发切回 1.x；交接控制包字段、PROG_B 时序、重新枚举及超时路径正确。
3. 实机关闭 DSView 后验证：本上位机可启动并解码真实数据；点击“停止采集”后直接打开 DSView，无需重新上电即可采集。
4. 关闭 DSView 后直接启动本上位机，确认可自动切回并采集。
5. 连续完成至少 5 轮双向切换，并分别覆盖“停止采集”按钮和直接关闭窗口；任何交接失败都必须显示错误，不能报告成功。
