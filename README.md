# logprinter

把日志和各种信息实时打到 **HPRT HM-T260LR** 热敏打印机上，效果像老式针式打印机的连续纸：有新行就打，纸带一直不断，结束时打一条撕纸线再走纸。

运行环境：macOS + CUPS（USB），也可以走蓝牙。

## 快速开始

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt     # Pillow、fontTools

tail -f /var/log/system.log | ./logprint       # 打印标准输入
./logprint status --preview out.png            # 不打印，只生成预览图
```

`./logprint` 是个包装脚本，会用项目里的 `.venv` 运行 [logprinter.py](logprinter.py)。

## 功能（子命令）

| 命令 | 说明 |
| --- | --- |
| `./logprint` | 打印标准输入 |
| `./logprint status` | 一页系统状态：主机、负载、内存、磁盘、电池，以及 CPU 和内存占用前五的进程 |
| `./logprint demo` | 不停生成假日志，用来看打印效果 |
| `./logprint file app.log` | 跟随文件打印新行，相当于 `tail -f` |
| `./logprint cmd "ping baidu.com"` | 运行命令，实时打印它的输出 |
| `./logprint co2` | Home Assistant CO2 传感器：每 30 分钟打一次读数，每 3 小时打一次折线图 |

每个子命令的参数可以用 `./logprint <功能> -h` 查看。

### co2

```sh
export HA_URL=http://homeassistant.local:8123
export HA_TOKEN=<长期访问令牌>        # HA 个人资料 → 安全 → 长期访问令牌
./logprint co2                        # 自动查找 device_class=carbon_dioxide 的传感器
./logprint co2 --entity sensor.xxx    # 找到多个传感器时，用这个指定一个
./logprint co2 --once                 # 读数和图表各打一次就退出
```

## 通用参数

下面这些参数写在子命令前面或后面都可以。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `-p, --printer` | `HPRT_HM_T260LR` | CUPS 队列名 |
| `--font` | Fusion Pixel 12px | 字体文件，中英文共用。传 `''` 则改用 Menlo + 冬青黑体 |
| `--size` | 24（像素字体）/ 16 | 字号。像素字体请用 12 的整数倍。24 号每行 32 个英文字符 |
| `--ts` | 关 | 每行前加时间戳 |
| `--idle` | 0.6 | 多少秒没有新行就把攒下的行送打 |
| `--batch` | 8 | 最多攒多少行送打一次 |
| `--end-feed` | 15 | 结束时走纸多少 mm |
| `--calib` | 关 | 打开排版校准：左右留白让内容居中，纵向拉伸 3.2% 补偿走纸 |
| `--bt` | 关 | 走蓝牙串口，不经过 CUPS（见下文的注意事项） |
| `--preview out.png` | — | 不打印，把效果存成 PNG |
| `--no-banner` | 关 | 不打开头横幅和结尾撕纸线 |
| `--style dot` | `plain` | 点阵效果。热敏纸上会糊成一片，只适合看预览 |

日志分级样式：含 `WARN`/`警告` 的行加粗并加下划虚线；含 `ERROR`/`FATAL`/`错误` 等的行整行反白。

## 代码结构

```
logprinter.py   主程序：命令行解析；主循环攒行，按停顿或行数送打
printer.py      渲染（文字 → 1bit 位图）、位图指令编码、送打（CUPS / 蓝牙）或存预览
lzo1x.py        纯 Python 实现的 LZO1X 压缩，用于官方驱动的私有压缩位图格式
features/       子命令，一个文件对应一个功能，主程序会自动发现
bt_connect.swift  主动连接已配对的蓝牙打印机，让 macOS 建出 /dev/cu.* 串口
ppd-backup/     CUPS 驱动 PPD 的原始备份
fusion-pixel-12px-monospaced-zh_hans.ttf  默认像素字体
```

### 新增功能

1. 复制 [features/_template.py](features/_template.py) 为 `features/<名字>.py`
2. 填写 `NAME`、`HELP`，实现 `run(args, emit)`：调用一次 `emit("一行文字")` 就输出一行，`emit` 也接受 PIL 图片（比如图表），会原样打印
3. 可选：`add_arguments(parser)` 用来添加自己的参数；`ONESHOT = True` 表示整页内容作为一个任务打印；`TITLE` 是开头横幅的文字

文件名以 `_` 开头的模块不会被加载。完整约定见 [features/\_\_init\_\_.py](features/__init__.py)。

## 打印机要点

以下结论都在 57mm 连续纸、203dpi 下实测得到：

- **只能打位图**。打印机没有 ESC/POS 文本模式，所有内容都要先渲染成 `GS v 0` 位图再发送。
- **可打印宽度 48mm（384 点）**，而不是 PPD 里预设的 54mm。打印区在纸上偏左，左边约 2mm 留白，右边约 5mm。
- **走纸方向会缩短约 3.2%**。用 `--calib` 按 130/125.9 做纵向拉伸补偿。
- **raw 任务**：通过 `lp -o raw` 发送，不经过驱动，所以打印机不会每段都自动走纸。
- **省字节编码**（主要为了蓝牙），见 `printer.escpos_raster`：
  - 空白行用 1 字节宽的白色位图来走纸，每行只花 1 字节（打印机不响应 `ESC J`）
  - 有内容的行去掉右侧空白后，按官方驱动的私有格式 `1D 76 30 30 wL wH hL hH <len 4B LE> <LZO1X>` 压缩
  - 每个压缩块最多 32 行。实测 128 行（解压后约 6KB）的块会被打印机直接丢弃
- **字体**：12px 像素字体关掉抗锯齿最清楚。细密的点阵或半色调图案会因热敏纸洇开而糊掉，不要用。

### 蓝牙

```sh
swift bt_connect.swift 00-11-22-33-44-55   # 打印机重启或重新配对后，串口不会自动出现，先跑这个
./logprint status --bt
```

> ⚠️ 蓝牙很慢，约 0.5KB/s，只适合日志这类短内容。**链路断开时，对 `/dev/cu.*` 的 `open()`/`tcdrain()` 可能卡死在内核里**，进程无法杀掉（SIGKILL 也不行），只有重启 Mac 才能恢复。目前 `--bt` 走的就是 `/dev/cu.*`，使用时要小心；更稳妥的做法是改用 IOBluetooth 直接建立 RFCOMM 连接。

### CUPS 小提示

- 执行 `cupsenable` 之前先用 `lpstat -o` 看看有没有积压的旧任务，否则重新启用时会把它们一次全打出来。
- 打印机固件会在 120 分钟后自动关机，这个时间无法通过驱动修改。
