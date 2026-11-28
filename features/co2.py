"""Home Assistant 二氧化碳传感器：每 30 分钟打印读数，每 3 小时打印折线图。

    export HA_URL=http://homeassistant.local:8123
    export HA_TOKEN=<长期访问令牌>          # HA 个人资料 -> 安全 -> 长期访问令牌
    ./logprint co2                          # 自动找 device_class=carbon_dioxide 的传感器
    ./logprint co2 --entity sensor.xxx_co2  # 有多个时指定一个
    ./logprint co2 --once                   # 读数 + 图表各打一次就退出

每次读数：
    卧室 CO2              11-28 01:30
    当前   834ppm ▲ 一般
    1小时  高 901 低 780 均 832
    █████████·······················
每 3 小时（0/3/6/9/12/15/18/21 点，启动时也打一次）：近 6 小时、近 24 小时两张折线图。
≥1500ppm 加粗下划线（“警告 通风”）；读取失败整行反白，下个周期继续。
"""

import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFont

import printer

NAME = "co2"
HELP = "每 30 分钟打印 HA 二氧化碳读数及近 1 小时统计，每 3 小时打印折线图"
TITLE = "CO2"
ONESHOT = False

BAR_MIN, BAR_MAX = 400, 2000


def add_arguments(p):
    p.add_argument("--url", default=os.environ.get("HA_URL", "http://homeassistant.local:8123"),
                   help="Home Assistant 地址（或环境变量 HA_URL）")
    p.add_argument("--token", default=os.environ.get("HA_TOKEN", ""),
                   help="长期访问令牌（建议用环境变量 HA_TOKEN）")
    p.add_argument("--entity", default=os.environ.get("HA_CO2_ENTITY", ""),
                   help="传感器实体 ID；不填则自动查找 CO2 传感器")
    p.add_argument("--name", default="卧室 CO2", help="打印出来的传感器名字（默认：卧室 CO2）")
    p.add_argument("--interval", type=float, default=30, help="读数间隔分钟（默认 30）")
    p.add_argument("--chart-every", type=float, default=3, help="折线图间隔小时（默认 3）")
    p.add_argument("--no-align", action="store_true",
                   help="不对齐整点/半点，直接从启动时刻起每隔 interval 打一次")
    p.add_argument("--once", action="store_true", help="读数和图表各打一次就退出")


# ------------------------------------------------------------- HA 接口 ----
def _get(args, path):
    req = urllib.request.Request(args.url.rstrip("/") + path,
                                 headers={"Authorization": "Bearer " + args.token})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _find_entity(args):
    hits = [s["entity_id"] for s in _get(args, "/api/states")
            if s["entity_id"].startswith("sensor.")
            and s.get("attributes", {}).get("device_class") == "carbon_dioxide"]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise RuntimeError("没找到 CO2 传感器，请用 --entity 指定")
    raise RuntimeError("找到多个 CO2 传感器，请用 --entity 指定: " + ", ".join(hits))


def _parse_time(s):
    """HA 时间串 -> 带时区 datetime（Python 3.9 的 fromisoformat 对小数位挑剔）。"""
    s = s.replace("Z", "+00:00")
    main, sign, tz = s[:-6], s[-6], s[-5:]
    if "." in main:
        head, frac = main.split(".")
        main = head + "." + (frac + "000000")[:6]
    return dt.datetime.fromisoformat(main + sign + tz)


def _history(args, entity, hours, end):
    """近 hours 小时的 [(时间, 数值)]，第一点是窗口开始时的状态。"""
    start = end - dt.timedelta(hours=hours)
    q = urllib.parse.urlencode({"filter_entity_id": entity,
                                "end_time": end.isoformat(),
                                "significant_changes_only": "0"})
    path = "/api/history/period/%s?%s&minimal_response&no_attributes" % (
        urllib.parse.quote(start.isoformat()), q)
    pts = []
    for rows in _get(args, path):
        for r in rows:
            try:
                pts.append((max(_parse_time(r["last_changed"]), start), float(r["state"])))
            except (KeyError, ValueError):
                pass                       # unavailable / unknown 之类跳过
    return sorted(pts)


def _stats(pts, end):
    """高、低、按时间加权的均值。"""
    if not pts:
        return None
    vals = [v for _, v in pts]
    total = area = 0.0
    for (t0, v), (t1, _) in zip(pts, pts[1:] + [(end, None)]):
        d = (t1 - t0).total_seconds()
        total += d
        area += v * d
    avg = area / total if total > 0 else vals[-1]
    return max(vals), min(vals), avg


# --------------------------------------------------------------- 文字 ----
def _grade(v):
    if v < 800:
        return "良好"
    if v < 1000:
        return "一般"
    if v < 1500:
        return "偏高"
    return "警告 通风"                   # 含“警告”：渲染器会加粗加下划线


def _cells(ch, args):
    return printer.char_cells(ch, args.font or None, args.size)


def _bar(v, cols, args):
    """进度条。像素字体里 █ · 是全角（占 2 格），格数要相应减半。"""
    slots = cols // max(_cells("█", args), _cells("·", args))
    n = round((min(max(v, BAR_MIN), BAR_MAX) - BAR_MIN) / (BAR_MAX - BAR_MIN) * slots)
    return "█" * n + "·" * (slots - n)


def _pad(left, right, cols, args):
    """左右两端对齐（中文等全角字符算 2 格）。"""
    w = sum(_cells(c, args) for c in left + right)
    return left + " " * max(1, cols - w) + right


# --------------------------------------------------------------- 图表 ----
_FONT = None


def _font():
    global _FONT
    if _FONT is None:
        _FONT = ImageFont.truetype(printer.PIXEL_FONT, 12)   # 原生 12px，最清楚
    return _FONT


def chart(pts, start, end, title, tick_hours):
    """折线图位图（宽 384）。线宽 2 点，不用细密网格（热敏纸上会糊）。"""
    f = _font()
    L, R = printer.LEFT, printer.RIGHT
    W, H = printer.DOTS_W, 200
    im = Image.new("1", (W, H), 1)
    d = ImageDraw.Draw(im)
    d.fontmode = "1"

    vals = [v for _, v in pts]
    hi, lo = max(vals), min(vals)
    d.text((L, 0), title, font=f, fill=0)
    d.text((R - f.getlength("高%d 低%d" % (hi, lo)), 0), "高%d 低%d" % (hi, lo), font=f, fill=0)

    # 纵轴范围：取整到 100，至少跨 400ppm，免得小波动被放大成锯齿
    ymin = int(lo // 100 * 100)
    ymax = int(-(-hi // 100) * 100)
    if ymax - ymin < 400:
        ymin = int(max(0, (ymax + ymin) / 2 - 200) // 100 * 100)
        ymax = ymin + 400
    lw = int(max(f.getlength(str(ymin)), f.getlength(str(ymax)))) + 3
    x0, x1, y0, y1 = L + lw, R - 2, 18, H - 16           # 绘图区
    sx = (x1 - x0) / (end - start).total_seconds()
    sy = (y1 - y0) / (ymax - ymin)
    X = lambda t: x0 + (t - start).total_seconds() * sx
    Y = lambda v: y1 - (v - ymin) * sy

    # 坐标轴 + 纵轴刻度
    d.line([(x0, y0), (x0, y1), (x1, y1)], fill=0)
    step = 100 if ymax - ymin <= 600 else 200 if ymax - ymin <= 1200 else 500
    for v in range(ymin, ymax + 1, step):
        y = round(Y(v))
        d.line([(x0 - 3, y), (x0, y)], fill=0)
        if v in (ymin, ymax) or (ymax - ymin) // step <= 5:
            d.text((L, y - 6), str(v), font=f, fill=0)
        for x in range(x0 + 4, x1, 12):                  # 稀疏点线做参考线
            d.point((x, y), fill=0)
    if ymin < 1000 < ymax:                               # 1000ppm 警戒虚线
        y = round(Y(1000))
        for x in range(x0, x1, 8):
            d.line([(x, y), (x + 3, y)], fill=0)

    # 横轴刻度：整 tick_hours 点
    t = (start + dt.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    while t <= end:
        if t.hour % tick_hours == 0:
            x = round(X(t))
            d.line([(x, y1), (x, y1 + 3)], fill=0)
            lab = "%02d" % t.hour
            d.text((x - f.getlength(lab) / 2, y1 + 3), lab, font=f, fill=0)
        t += dt.timedelta(hours=1)

    # 折线：每 2 个像素一个桶，桶内按时间取值（阶梯数据的当时值），连成线
    line = []
    i = 0
    for x in range(int(x0) + 1, int(x1) + 1, 2):
        tt = start + dt.timedelta(seconds=(x - x0) / sx)
        while i + 1 < len(pts) and pts[i + 1][0] <= tt:
            i += 1
        if pts[i][0] <= tt:
            line.append((x, round(Y(pts[i][1]))))
    if len(line) > 1:
        d.line(line, fill=0, width=2, joint="curve")
    return im


# --------------------------------------------------------------- 主循环 ----
def _next_boundary(period_s, now):
    """本地时间下一个 period 的整倍数时刻（如 30 分钟 -> :00/:30）。"""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    since = (now - midnight).total_seconds()
    return midnight + dt.timedelta(seconds=(since // period_s + 1) * period_s)


def run(args, emit):
    if not args.token:
        raise RuntimeError("缺少令牌：设置环境变量 HA_TOKEN 或传 --token")
    entity, prev = args.entity, None
    cols = 32 if args.size >= 24 else 48
    period = args.interval * 60
    next_chart = dt.datetime.now()                    # 启动时先打一次图表
    while True:
        t = dt.datetime.now()
        hm = t.strftime("%H:%M")
        s = {}
        try:
            if not entity:
                entity = _find_entity(args)
            s = _get(args, "/api/states/" + entity)
            v = float(s["state"])
            unit = s.get("attributes", {}).get("unit_of_measurement", "ppm")
            end = dt.datetime.now(dt.timezone.utc)
            st = _stats(_history(args, entity, 1, end), end)

            emit(_pad(args.name, t.strftime("%m-%d %H:%M"), cols, args))
            trend = " " if prev is None else ("▲" if v > prev else "▼" if v < prev else "→")
            emit("当前  %4d%s %s %s" % (round(v), unit, trend, _grade(v)))
            if st:
                emit("1小时 高%d 低%d 均%d" % (round(st[0]), round(st[1]), round(st[2])))
            emit(_bar(v, cols, args))
            prev = v

            if t >= next_chart:
                h24 = _history(args, entity, 24, end)
                if h24:
                    loc = lambda x: x.astimezone().replace(tzinfo=None)
                    p24 = [(loc(a), b) for a, b in h24]
                    e, s24, s6 = loc(end), loc(end) - dt.timedelta(hours=24), loc(end) - dt.timedelta(hours=6)
                    p6 = [p for p in p24 if p[0] >= s6]
                    before = [p for p in p24 if p[0] < s6]
                    if before:                        # 6 小时窗口开头补上当时的值
                        p6.insert(0, (s6, before[-1][1]))
                    if p6:
                        emit(chart(p6, s6, e, "%s 近6小时" % args.name, 1))
                    emit(chart(p24, s24, e, "%s 近24小时" % args.name, 6))
                next_chart = _next_boundary(args.chart_every * 3600, t)
        except (ValueError, KeyError):
            emit("ERROR %s 读数无效: %s" % (hm, s.get("state")))
        except urllib.error.HTTPError as e:
            emit("ERROR %s HTTP %d %s" % (hm, e.code, "令牌无效" if e.code == 401 else e.reason))
        except (urllib.error.URLError, OSError) as e:
            why = getattr(e, "reason", e)
            emit("ERROR %s 连不上HA %s" % (hm, getattr(why, "strerror", None) or why))
        emit.tear()                                   # 每次查询后多走纸，方便撕
        if args.once:
            return
        if args.no_align:
            time.sleep(period)
        else:
            time.sleep(max(1, (_next_boundary(period, dt.datetime.now()) - dt.datetime.now()).total_seconds()))
