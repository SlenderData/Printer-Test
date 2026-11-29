# logprinter

把日志和各种信息实时打到 **HPRT HM-T260LR** 热敏打印机上，效果像老式针式打印机的连续纸：有新行就打，纸带一直不断，结束时打一条撕纸线再走纸。

运行环境：macOS + CUPS（USB），也可以走蓝牙。

## 快速开始

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt     # Pillow、fontTools、websockets

tail -f /var/log/system.log | ./logprint       # 打印标准输入
./logprint status --preview out.png            # 不打印，只生成预览图
```

`./logprint` 是个包装脚本，会用项目里的 `.venv` 运行 [main.py](main.py)。

### 本机配置 local.env

和具体设备相关的地址不写进代码，放在项目根目录的 `local.env`（已加入 `.gitignore`，不会提交）。`./logprint` 启动时会自动加载，格式参考 [local.env.example](local.env.example)：

```sh
cp local.env.example local.env   # 再改成自己的值
```

| 变量 | 说明 |
| --- | --- |
| `SPLATOON_BOT_WS` | splatoon 功能连接的 bot 地址 |
| `PRINTER_BT_ADDR` | 打印机蓝牙地址（自检页 [Bluetooth Configure]） |
| `PRINTER_BT_PORT` | 蓝牙串口，`/dev/cu.<蓝牙名>` |

令牌类的（`HA_TOKEN`、`TELEGRAM_BOT_TOKEN` 等）也可以写在这里。

## 功能（子命令）

| 命令 | 说明 |
| --- | --- |
| `./logprint` | 打印标准输入 |
| `./logprint status` | 一页系统状态：主机、负载、内存、磁盘、电池，以及 CPU 和内存占用前五的进程 |
| `./logprint demo` | 不停生成假日志，用来看打印效果 |
| `./logprint file app.log` | 跟随文件打印新行，相当于 `tail -f` |
| `./logprint cmd "ping baidu.com"` | 运行命令，实时打印它的输出 |
| `./logprint co2` | Home Assistant CO2 传感器：每 30 分钟打一次读数，每 3 小时打一次折线图 |
| `./logprint telegram` | Telegram 机器人：实时打印私聊和群组的新消息，图片做 Bayer 抖动后打印 |
| `./logprint splatoon` | Splatoon 3：在终端里给小鱿鱿 bot 发指令，指令和回复都打印，战绩按原图排版 |

每个子命令的参数可以用 `./logprint <功能> -h` 查看。

### co2

```sh
export HA_URL=http://homeassistant.local:8123
export HA_TOKEN=<长期访问令牌>        # HA 个人资料 → 安全 → 长期访问令牌
./logprint co2                        # 自动查找 device_class=carbon_dioxide 的传感器
./logprint co2 --entity sensor.xxx    # 找到多个传感器时，用这个指定一个
./logprint co2 --once                 # 读数和图表各打一次就退出
```

### telegram

```sh
export TELEGRAM_BOT_TOKEN=<令牌>               # 找 @BotFather 发 /newbot 创建机器人，拿到令牌
./logprint telegram                           # 只打启动之后收到的新消息
./logprint telegram --chats -100123,4567      # 只打这几个会话（每条消息的 chat id 会输出到终端）
./logprint telegram --backlog                 # 机器人离线期间积压的消息也打出来
```

- 每条消息先打一行反白标题栏（发送者 · 群名，加上时间），然后是正文。转发和回复会多打一行说明
- 文字直接打印，emoji 用黑白的 Noto Emoji 字体画。国旗、家庭这类组合 emoji 会拆开画，肤色修饰会去掉
- 图片、静态贴纸、图片文件用 8x8 Bayer 有序抖动转成黑白后打印，宽度铺满。超过 `--max-mm`（默认 200mm）的长图会等比缩小
- 洇墨导致图偏暗、发糊时：用 `--gamma`（默认 1.2）提亮，或者用 `--dot 2` 把抖动点放大一倍
- 语音、视频、文件等其它类型只打一行 `[语音]` 这样的占位
- **群消息**：机器人默认开着隐私模式，在群里只能收到 `/命令` 和 @它 的消息。要收到全部消息，在 @BotFather 里发 `/setprivacy`，选这个机器人，设为 Disable，然后把机器人移出群再重新拉进来。也可以直接把它设为群管理员
- 任何人都能私聊这个机器人，如果不想被陌生人打印，用 `--chats` 设白名单


### splatoon

数据来自部署在树莓派上的 [splatoon3-nso](https://github.com/Cypas/splatoon3-nso) bot。`/last j`、`/push j` 以 JSON 文本返回战绩的功能目前在 fork 的 [feat/last-push-json](https://github.com/SlenderData/splatoon3-nso/tree/feat/last-push-json) 分支上，上游原版只返回图片。本机伪装成一个 OneBot V11 客户端（相当于一个 QQ 号），通过反向 WebSocket 连上 bot，像私聊一样发消息。

![/push j 推送期间打印的打工小票：每局一张，按原图版式排版，最后一张是 /stop_push 回的推送统计](docs/splatoon-receipts.jpg)

```sh
./logprint splatoon                     # 持续运行：在终端里输入指令回车发送
./logprint splatoon --send "/push j"    # 启动后先发这条（可写多次），再接着等输入
./logprint splatoon --file 对战sample.json --preview out.png   # 不连 bot，离线排版本地 JSON
```

终端里输入的指令**原样**发给 bot，bot 回什么就打什么：

| bot 回的内容 | 打印方式 | 例子 |
| --- | --- | --- |
| 战绩 JSON | 参照原图排版（见下） | `/last j`、`/last j b 2`、`/push j` |
| 文字 | 逐行打印 | `/stop_push`、`/help`、报错提示 |
| 图片 | 抹白浅灰底后 Bayer 抖动打印 | `/last`、`/push`、`/me` |

- 发出的指令打成加粗的一行 `> /last j`（右边是时间），bot 的每条消息打完都多走一段纸（`--tear-feed`），方便撕
- **第一次使用**：在 Telegram / QQ 里私聊 bot 发 `/get_login_code`，把它回的那行 `/set_login xxxx` 粘到这里发出去。bot 按「OneBot V11 + 用户号」识别账号，默认用户号 1000002（`--user-id` 可改，改了要重新绑定）
- **Ctrl-C 退出**：推送开着时先发 `/stop_push`，把 bot 回的统计打完再退（最多等 10 秒，再按一次直接退）
- 战绩排版参照 bot 原本的图片：对战是反白标题栏（模式 + 胜负）、规则地图、比分、奖牌，每名玩家两行（数据 / 名字和武器），自己加粗，队伍之间用虚线分开；打工是标题栏（地图 + 结果）、段位危险度、每波交蛋 / 潮位 / 事件 / 大招，每名玩家三行，最后是敌人击杀表（全部打掉的加粗）
- bot 的图片先把浅灰底色抹白再抖动，不然隔行底色会打成一片细点。`--dot`、`--gamma`、`--max-mm` 和 telegram 功能一样
- 连接地址用 `--url` 或环境变量 `SPLATOON_BOT_WS` 指定（写进 `local.env` 最方便，见下文），形如 `ws://192.168.1.100:8080/onebot/v11/ws`；bot 设了 `ONEBOT_ACCESS_TOKEN` 时用 `--token` 传
- JSON 超过单条长度时 bot 会拆成几条发，这边会按顺序拼回去
- 断线会自动重连；断线前推送开着的话，重连后再发一次开启推送的那条指令（bot 回「开始推送」时记下的；bot 已在推送时会回「无需重复触发」，没影响）
- 刚开启推送时，bot 会先把最近的一局推过来，所以第一张可能是旧的
- 也能用管道：`echo "/last j" | ./logprint splatoon`，输入结束后 `--wait` 秒（默认 8）没有新回复就退出；推送开着时不退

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
| `--tear-feed` | 12 | 每条 Telegram 消息 / 每次 CO2 读数后多走纸多少 mm，方便撕取；0 关闭 |
| `--calib` | 关 | 打开排版校准：左右留白让内容居中，纵向拉伸 3.2% 补偿走纸 |
| `--bt` | 关 | 走蓝牙串口，不经过 CUPS（见下文的注意事项） |
| `--preview out.png` | — | 不打印，把效果存成 PNG |
| `--no-banner` | 关 | 不打开头横幅和结尾撕纸线 |
| `--style dot` | `plain` | 点阵效果。热敏纸上会糊成一片，只适合看预览 |

日志分级样式：含 `WARN`/`警告` 的行加粗并加下划虚线；含 `ERROR`/`FATAL`/`错误` 等的行整行反白。

## 代码结构

```
main.py         主程序：命令行解析；主循环攒行，按停顿或行数送打
printer.py      渲染（文字 → 1bit 位图）、位图指令编码、送打（CUPS / 蓝牙）或存预览
lzo1x.py        纯 Python 实现的 LZO1X 压缩，用于官方驱动的私有压缩位图格式
features/       子命令，一个文件对应一个功能，主程序会自动发现
bt_connect.swift  主动连接已配对的蓝牙打印机，让 macOS 建出 /dev/cu.* 串口
ppd-backup/     CUPS 驱动 PPD 的原始备份
fusion-pixel-12px-monospaced-zh_hans.ttf  默认像素字体
NotoEmoji.ttf   emoji 后备字体（Google Noto Emoji 黑白版，OFL 许可）：正文字体里没有的字，用它来画
```

### 新增功能

1. 复制 [features/_template.py](features/_template.py) 为 `features/<名字>.py`
2. 填写 `NAME`、`HELP`，实现 `run(args, emit)`：调用一次 `emit("一行文字")` 就输出一行，`emit` 也接受 PIL 图片（比如图表），会原样打印；一条完整内容结束时调用 `emit.tear()`，会立即送打并多走一段纸（`--tear-feed`）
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
- **字体**：12px 像素字体关掉抗锯齿最清楚。emoji 用 Noto Emoji 的 600 字重，400 太细，700 容易洇成一团。细密的点阵或半色调图案会因热敏纸洇开而糊掉，不要用。

### 蓝牙

```sh
swift bt_connect.swift 00-11-22-33-44-55   # 打印机重启或重新配对后，串口不会自动出现，先跑这个（地址见自检页）
./logprint status --bt
```

> ⚠️ 蓝牙很慢，约 0.5KB/s，只适合日志这类短内容。**链路断开时，对 `/dev/cu.*` 的 `open()`/`tcdrain()` 可能卡死在内核里**，进程无法杀掉（SIGKILL 也不行），只有重启 Mac 才能恢复。目前 `--bt` 走的就是 `/dev/cu.*`，使用时要小心；更稳妥的做法是改用 IOBluetooth 直接建立 RFCOMM 连接。

### CUPS 小提示

- 执行 `cupsenable` 之前先用 `lpstat -o` 看看有没有积压的旧任务，否则重新启用时会把它们一次全打出来。
- 打印机固件会在 120 分钟后自动关机，这个时间无法通过驱动修改。
