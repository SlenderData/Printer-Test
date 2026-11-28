#!/usr/bin/env python3
"""
logprinter — 把日志 / 各类信息实时打到 HPRT HM-T260LR 热敏打印机上，像老式针式打印机一样。

用法：
    tail -f /var/log/system.log | ./logprint      # 不带子命令：打印标准输入
    ./logprint status                             # 一页系统状态
    ./logprint demo                               # 持续生成假日志
    ./logprint file app.log                       # 跟随文件（tail -f）
    ./logprint cmd "ping baidu.com"               # 运行命令，实时打印输出
    HA_TOKEN=xxx ./logprint co2                   # 每 30 分钟打印 Home Assistant CO2 读数
    TELEGRAM_BOT_TOKEN=xxx ./logprint telegram    # 实时打印 Telegram 私聊/群消息，图片 Bayer 抖动
    ./logprint splatoon                           # 终端里给 Splatoon 3 bot 发指令，打印回复和战绩
    ./logprint status --preview out.png           # 不打印，只出预览图
    ./logprint status --bt                        # 走蓝牙串口打印（不经过 CUPS）
    ./logprint -h / ./logprint <功能> -h          # 查看参数

代码结构：
    logprinter.py  主函数：命令行、主循环（攒行，按停顿/行数送打）
    printer.py     打印：渲染、ESC/POS 编码、送打/预览
    features/      可扩展功能，每个文件一个子命令（见 features/__init__.py、_template.py）

原理：行进来就渲染成位图，攒一小会儿（默认 0.6 秒无新行或 8 行）就作为一个
raw ESC/POS 任务送进 CUPS 队列。raw 任务不经过驱动，所以打印机不会每段都走纸，
纸带连续不断，就像针式打印机的连续纸。结束时打一条撕纸线并走纸。
"""

import argparse
import datetime as dt
import os
import queue
import sys
import threading
import time

import features
import printer
from printer import PIXEL_FONT, PRINTER, Renderer, Sink

TEAR = object()   # 队列里的撕纸点标记：一条完整内容结束，送打并多走纸

# 通用参数的默认值（子命令前后都能写）
DEFAULTS = dict(printer=PRINTER, style="plain", pitch=3,
                font=PIXEL_FONT if os.path.exists(PIXEL_FONT) else "",
                size=None, ts=False, idle=0.6, batch=8, end_feed=15.0, tear_feed=12.0,
                calib=False, preview=None, no_banner=False, bt=False)


def add_common(p):
    """通用参数。default 一律 SUPPRESS，最后统一补默认值，避免子命令覆盖前面写的值。"""
    S = argparse.SUPPRESS
    g = p.add_argument_group("通用参数")
    g.add_argument("-p", "--printer", default=S, help="CUPS 队列名（默认 %s）" % PRINTER)
    g.add_argument("--style", choices=["plain", "dot"], default=S,
                   help="plain=实心字（默认）；dot=点阵效果，热敏纸上会糊，仅供预览")
    g.add_argument("--pitch", type=int, default=S, help="dot 样式的针距（点）")
    g.add_argument("--font", default=S,
                   help="字体文件，中英文共用（默认 Fusion Pixel 12px）；传 '' 改用 Menlo+冬青黑")
    g.add_argument("--size", type=int, default=S,
                   help="字号。像素字体默认 24（每行 32 个英文字符），需用 12 的整数倍；系统字体默认 16")
    g.add_argument("--ts", action="store_true", default=S, help="每行前加时间戳")
    g.add_argument("--idle", type=float, default=S, help="无新行多少秒后送打（默认 0.6）")
    g.add_argument("--batch", type=int, default=S, help="最多攒多少行送打一次（默认 8）")
    g.add_argument("--end-feed", type=float, default=S, help="结束时走纸 mm（默认 15）")
    g.add_argument("--tear-feed", type=float, default=S,
                   help="每条消息 / 每次读数打完后多走纸 mm，方便撕取（默认 12，0 关闭）")
    g.add_argument("--calib", action="store_true", default=S,
                   help="启用排版校准：左右留白居中 + 纵向拉伸 3.2%% 补偿走纸")
    g.add_argument("--bt", action="store_true", default=S,
                   help="走蓝牙串口直连打印机，不经过 CUPS（慢，约 0.5KB/s，适合日志这类短内容）")
    g.add_argument("--preview", default=S, help="不打印，把效果存成 PNG")
    g.add_argument("--no-banner", action="store_true", default=S, help="不打开头横幅和结尾撕纸线")


def parse_args(feats):
    ap = argparse.ArgumentParser(description="实时把日志 / 各类信息打印到热敏打印机")
    add_common(ap)
    sub = ap.add_subparsers(dest="feature", metavar="功能",
                            help="不写则打印标准输入。可选：" + "、".join(feats))
    for name, mod in feats.items():
        sp = sub.add_parser(name, help=mod.HELP, description=mod.HELP)
        if hasattr(mod, "add_arguments"):
            mod.add_arguments(sp)
        add_common(sp)
    a = ap.parse_args()
    for k, v in DEFAULTS.items():
        if not hasattr(a, k):
            setattr(a, k, v)
    if a.size is None:
        a.size = 24 if a.font else 16
    return a


def start_source(a, feats, q):
    """在后台线程里运行内容来源，行放进 q，结束放 None。返回横幅标题。"""
    def emit(line):
        """一行文字；也可以直接传一张 PIL 图（如图表），原样送打。"""
        if isinstance(line, str):
            line = line if line.endswith("\n") else line + "\n"
        q.put(line)

    # emit.tear()：一条完整内容（一条消息、一次读数）到此结束，多走一段纸方便撕
    emit.tear = lambda: q.put(TEAR)

    if a.feature:
        mod = feats[a.feature]
        if getattr(mod, "ONESHOT", False):
            a.batch = 10**6                # 整页一次送打，不拆段
        title = getattr(mod, "TITLE", mod.NAME.upper())
        target = lambda: mod.run(a, emit)
    else:
        title = "LOG"
        target = lambda: [emit(ln) for ln in iter(sys.stdin.readline, "")]

    def worker():
        try:
            target()
        except Exception as e:             # 功能出错也打出来，再正常结束
            emit("ERROR %s: %s" % (type(e).__name__, e))
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()
    return title


def main():
    feats = features.discover()
    a = parse_args(feats)

    printer.set_calibration(a.calib)
    r = Renderer(a.size, a.style, a.ts, a.pitch, a.font or None)
    sink = Sink(a.printer, a.preview, bt=a.bt)
    q = queue.Queue()
    title = start_source(a, feats, q)

    if not a.no_banner:
        sink.send(r.banner(dt.datetime.now().strftime(title + " %Y-%m-%d %H:%M")))
    sys.stderr.write("logprinter: 每行 %d 个半角字符，Ctrl-C 结束\n" % r.cols)

    buf = []

    def flush(feed_mm=0):
        nonlocal buf
        if buf or feed_mm:
            sink.send(r.render(buf), feed_mm=feed_mm)
        buf = []

    def pump(deadline=None):
        """从队列取内容送打，直到来源结束（None）；给了 deadline 则最多到那个时刻。"""
        while True:
            if deadline is None:
                wait = a.idle if buf else None
            else:
                wait = deadline - time.time()
                if wait <= 0:
                    return
                wait = min(wait, a.idle) if buf else wait
            try:
                item = q.get(timeout=wait)
            except queue.Empty:            # 停顿了 idle 秒：把攒着的送打
                flush()
                continue
            if item is None:               # 输入结束
                return
            if item is TEAR:               # 撕纸点：把攒着的送打，末尾多走纸
                flush(a.tear_feed)
                continue
            if not isinstance(item, str):  # 图片：先把攒着的文字打掉，再打图
                flush()
                sink.send(item)
                sys.stdout.write("[图 %dx%d]\n" % item.size)
                sys.stdout.flush()
                continue
            buf.append(item)
            sys.stdout.write(item)
            sys.stdout.flush()
            if len(buf) >= a.batch:
                flush()

    try:
        pump()
    except KeyboardInterrupt:
        # 功能可定义 interrupt()：Ctrl-C 时先让它收尾（如通知服务端停止），返回 True 表示
        # 还会继续输出，这里再打最多 10 秒，直到它结束。再按一次 Ctrl-C 直接退出
        hook = getattr(feats.get(a.feature), "interrupt", None) if a.feature else None
        try:
            if hook and hook():
                sys.stderr.write("logprinter: 正在收尾，再按 Ctrl-C 直接退出\n")
                pump(time.time() + 10)
        except KeyboardInterrupt:
            pass
    finally:
        flush()
        if not a.no_banner:
            sink.send(r.banner("-- END --"), feed_mm=a.end_feed)
        sink.close()


if __name__ == "__main__":
    main()
