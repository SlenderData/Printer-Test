"""Splatoon 3：在终端里和小鱿鱿 bot（splatoon3-nso）对话，指令和 bot 的每条回复都打印出来。

本机伪装成一个 OneBot V11 客户端（相当于一个 QQ 号），通过反向 WebSocket 连上树莓派里的
bot，像私聊一样发消息。不用改 bot 的代码和部署。

    ./logprint splatoon                        # 持续运行：终端里输入指令回车就发给 bot
    ./logprint splatoon --send /push           # 启动后先发这几条（可写多次），再接着等输入
    ./logprint splatoon --file 对战sample.json --preview out.png    # 不连 bot，离线排版本地 JSON

终端里可以发任意指令，例如：
    /last            最近一局（自动补成 /last j，按战绩排版打印；/last b 2、/last c 也一样）
    /push            开启推送：bot 每发现一局新记录就推过来、打一张（自动补成 /push j）
    /stop_push       停止推送，bot 会回本次推送统计
    /me  /help ...   其它指令原样发，bot 回的文字逐行打印、图片做 Bayer 抖动后打印
每条 bot 消息打完都多走一段纸（--tear-feed），方便撕。Ctrl-C 退出：推送开着时会先 /stop_push，
把统计打完再退。

第一次使用要把任天堂账号绑定到这个「QQ 号」上（只需一次）：在 Telegram 或 QQ 里私聊 bot 发
/get_login_code，把它回复的那行 /set_login xxxx 粘到这里发出去。

战绩排版参照 bot 原本的图片：
    对战：反白标题栏（模式 + 胜负）、地图规则、比分、奖牌；每名玩家两行（数据 / 名字和武器），
         自己加粗；队伍之间用虚线分隔，最后是时间和评价
    打工：反白标题栏（地图 + 结果）、段位危险度、点数；每波的交蛋/需求(出现) 潮位 事件和大招；
         每名玩家三行；敌人击杀表（全部击杀的加粗）
"""

import base64
import collections
import datetime as dt
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.request

from PIL import Image, ImageChops, ImageDraw, ImageOps

import printer

NAME = "splatoon"
HELP = "Splatoon 3：终端里给 splatoon3-nso bot 发指令，打印指令和回复（战绩 JSON 按原图排版）"
TITLE = "SPLATOON"
ONESHOT = False

DEFAULT_URL = "ws://192.168.1.100:8080/onebot/v11/ws"   # 示例；真实地址放 local.env 的 SPLATOON_BOT_WS


def add_arguments(p):
    g = p.add_argument_group("splatoon")
    g.add_argument("--send", action="append", default=[], metavar="CMD",
                   help="启动后先发这条指令（可写多次），如 --send /push")
    g.add_argument("--raw", action="store_true",
                   help="不给 /last、/push 自动补 j 参数（bot 会回图片，按图片打印）")
    g.add_argument("--file", nargs="+", help="不连 bot，直接排版这些本地 JSON 文件（测试 / 预览用）")
    g.add_argument("--url", default=os.environ.get("SPLATOON_BOT_WS", DEFAULT_URL),
                   help="bot 的 OneBot V11 反向 WebSocket 地址（环境变量 SPLATOON_BOT_WS，默认 %s）" % DEFAULT_URL)
    g.add_argument("--token", default=os.environ.get("ONEBOT_ACCESS_TOKEN", ""),
                   help="bot 配置了 ONEBOT_ACCESS_TOKEN 时填它（或用同名环境变量）")
    g.add_argument("--self-id", type=int, default=int(os.environ.get("SPLATOON_SELF_ID", 1000001)),
                   help="假装的 bot QQ 号（默认 1000001）")
    g.add_argument("--user-id", type=int, default=int(os.environ.get("SPLATOON_USER_ID", 1000002)),
                   help="假装的用户 QQ 号，bot 按它识别账号（默认 1000002）")
    g.add_argument("--wait", type=float, default=8,
                   help="标准输入结束（管道 / Ctrl-D）后，没有新回复多少秒就退出（默认 8；推送开着时不退）")
    # bot 回的图片：和 telegram 功能同样的 Bayer 抖动参数
    g.add_argument("--max-mm", type=float, default=300, help="单张图最长多少 mm，超出等比缩小（默认 300；0 不限）")
    g.add_argument("--dot", type=int, default=1, help="图片抖动点大小，图发糊时试 2（默认 1）")
    g.add_argument("--gamma", type=float, default=1.2, help="图片提亮系数（默认 1.2）")


# ================================================================ 排版 ====
JUDGE = {"WIN": "WIN", "LOSE": "LOSE", "DEEMED_LOSE": "自己掉线",
         "EXEMPTED_LOSE": "队友掉线 免罚", "DRAW": "无效对局"}
MEDAL = {"GOLD": "🏅", "SILVER": "🥈", "BRONZE": "🥉"}
COOP_RULE = {"REGULAR": "", "BIG_RUN": "大型跑", "TEAM_CONTEST": "团队竞赛"}


class Page:
    """一张战绩：一行行文字（可加粗 / 反白），最后拼成一张 1bit 图。"""

    def __init__(self, r):
        self.r = r
        self.parts = []

    # ---- 宽度工具（半角格） ----
    def w(self, text):
        return sum(self.r.cells(ch) for ch in text if self.r.kind(ch))

    def cut(self, text, n):
        out, used = "", 0
        for ch in text:
            if not self.r.kind(ch):
                continue
            c = self.r.cells(ch)
            if used + c > n:
                break
            out += ch
            used += c
        return out

    def pad(self, text, n, right=False):
        text = self.cut(str(text), n)
        sp = " " * (n - self.w(text))
        return sp + text if right else text + sp

    def row(self, cells):
        """cells: [(文字, 宽度, 是否右对齐)] -> 一行。"""
        return "".join(self.pad(t, n, right) for t, n, right in cells).rstrip()

    def fit(self, left, right="", cols=None):
        """左右两端对齐；放不下先截左边，左边留到 6 格还不够再截右边。"""
        cols = cols or self.r.cols
        if not right:
            return left
        room = cols - self.w(right) - 1
        if room < 6:
            right = self.cut(right, cols - 7)
            room = cols - self.w(right) - 1
        left = self.cut(left, room)
        return left + " " * (cols - self.w(left) - self.w(right)) + right

    # ---- 内容 ----
    def text(self, line, bold=False):
        self.parts.append(("text", line, bold))

    def bar(self, left, right=""):
        """反白标题栏。"""
        self.parts.append(("bar", " " + self.fit(left, right, self.r.cols - 2) + " ", False))

    def rule(self, label=""):
        """虚线分隔，中间可带一段文字。"""
        self.parts.append(("rule", label, False))

    def words(self, items, bold=False):
        """几段文字用空格连成行，放不下就整段换到下一行（续行缩进两格），不在词中间断开。"""
        line = ""
        for it in items:
            if line and self.w(line) + 1 + self.w(it) > self.r.cols:
                self.text(line, bold)
                line = "  " + it
            else:
                line = line + " " + it if line else it
        if line:
            self.text(line, bold)

    def gap(self):
        self.parts.append(("gap", "", False))

    # ---- 出图 ----
    def _line_img(self, line, bold):
        im = self.r.render([line], styled=False)
        if bold:                                    # 向右错 1 点叠印，热敏纸上就是粗体
            sh = Image.new("1", im.size, 1)
            sh.paste(im.crop((0, 0, im.size[0] - 1, im.size[1])), (1, 0))
            im = ImageChops.logical_and(im, sh)      # 1bit：任一为黑即黑
        return im

    def _rule_img(self, label):
        r = self.r
        h = round(r.line_h * printer.FEED_COMP)
        if label:
            text = " " + label + " "
            tw = self.w(text)
            lpad = (r.cols - tw) // 2
            im = r.render([" " * lpad + text], styled=False)
            x0, x1 = printer.LEFT + lpad * r.cell, printer.LEFT + (lpad + tw) * r.cell
        else:
            im = Image.new("1", (printer.DOTS_W, h), 1)
            x0 = x1 = printer.RIGHT
        d = ImageDraw.Draw(im)
        mid = im.size[1] // 2
        for x in range(printer.LEFT, printer.RIGHT, 8):
            if x + 4 <= x0 or x >= x1:
                d.line([(x, mid), (x + 4, mid)], fill=0, width=2)
        return im

    def image(self):
        r = self.r
        ims = []
        for kind, line, bold in self.parts:
            if kind == "text":
                ims.append(self._line_img(line, bold))
            elif kind == "bar":
                im = r.render([line], styled=False)
                box = (printer.LEFT, 0, printer.RIGHT, im.size[1])
                im.paste(ImageOps.invert(im.crop(box).convert("L")).convert("1"), box[:2])
                ims.append(im)
            elif kind == "rule":
                ims.append(self._rule_img(line))
            elif kind == "gap":
                ims.append(Image.new("1", (printer.DOTS_W, round(r.line_h / 3)), 1))
        h = sum(i.size[1] for i in ims)
        out = Image.new("1", (printer.DOTS_W, max(1, h)), 1)
        y = 0
        for i in ims:
            out.paste(i, (0, y))
            y += i.size[1]
        return out


def _num(x, nd=1):
    if x is None:
        return "-"
    if isinstance(x, float) and not x.is_integer():
        return ("%." + str(nd) + "f") % x
    return str(int(x))


def _signed(x, nd=2):
    if x is None:
        return ""
    s = _num(x, nd)
    return s if s.startswith("-") else "+" + s


def _time(iso):
    try:
        return dt.datetime.fromisoformat(iso).strftime("%y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return iso or ""


def _rank_str(rank):
    """与图片一致的榜单标记：X12(3000) / BX50000(2144↑) / E(2400) / F(2400)。"""
    if not rank:
        return ""
    t, pw = rank.get("type"), _num(rank.get("power"), 1)
    if t == "x_top500":
        return " X%s(%s)" % (rank.get("rank") or "", pw)
    if t == "badge_estimate":
        return " BX%s(%s↑)" % (rank.get("rank") or "2000+", pw)
    if t == "event_top":
        return " E(%s)" % pw
    if t == "fest_top":
        return " F(%s)" % pw
    return ""


def _name(p):
    return p.get("name") or "***"


def render_battle(d, r):
    pg = Page(r)
    mode = d.get("mode_name") or d.get("mode") or ""
    if d.get("match_type_name"):
        mode += "(%s)" % d["match_type_name"]
    judge = JUDGE.get(d.get("judgement"), d.get("judgement") or "")
    if d.get("knockout") in ("WIN", "LOSE"):
        judge = "KO " + judge
    pg.bar(mode, judge)

    rule = d.get("rule") or ""
    fest = d.get("fest") or {}
    if fest.get("multiplier", 1) > 1:
        rule += " x%d" % fest["multiplier"]
    pg.text("%s · %s" % (rule, d.get("stage") or ""), bold=True)

    # 段位 / 点数 / X 分 / 战力 / 进度 / 祭典贡献
    sub = []
    if d.get("udemae"):
        sub.append(d["udemae"])
    if d.get("point_change"):
        sub.append("点数%sp" % _signed(d["point_change"], 0))
    xp = d.get("x_power")
    if xp:
        sub.append("X分%s (%s)" % (_signed(xp.get("change")), _num(xp.get("current"), 2)))
    pw = d.get("power")
    if pw and pw.get("current"):
        s = "战力 %s" % _num(pw["current"], 2)
        if pw.get("change") is not None:
            s += " (%s)" % _signed(pw["change"])
        if pw.get("max_during_push"):
            s += " 最高%s" % _num(pw["max_during_push"], 2)
        sub.append(s)
    if fest.get("contribution"):
        sub.append("贡献+%s" % fest["contribution"])
    if d.get("progress"):
        sub.append("进度 %s" % d["progress"])
    if sub:
        pg.words(sub)

    teams = d.get("teams") or []
    scores = []
    for t in teams:
        if t.get("score") is not None:
            scores.append(str(t["score"]))
        elif t.get("paint_ratio") is not None:
            scores.append("%.1f" % (t["paint_ratio"] * 100))
    if scores:
        pg.text("比分 " + " : ".join(scores))
    if d.get("awards"):
        pg.words(["奖牌"] + [MEDAL.get(a.get("rank"), "") + a.get("name", "") for a in d["awards"]])

    # 玩家表：每人两行
    head = [("序", 2, False), ("总", 3, True), ("杀+助", 6, True), ("亡", 4, True),
            ("kd", 5, True), ("大", 3, True), ("涂地", 6, True)]
    pg.gap()
    pg.text(pg.row(head))
    idx = 0
    for t in teams:
        label = "我方" if t.get("is_my_team") else "对方"
        if t.get("fest_team_name"):
            label = t["fest_team_name"]
        if t.get("rank_power_avg"):
            label += " 均分%s" % _num(t["rank_power_avg"], 1)
        pg.rule(label)
        for p in t.get("players") or []:
            me = bool(p.get("is_myself"))
            kd = p.get("kd") or 0
            line = pg.row([
                (chr(ord("a") + idx), 2, False),
                (p.get("kill_total", 0), 3, True),
                ("%s+%sk" % (p.get("kill", 0), p.get("assist", 0)), 6, True),
                ("%sd" % p.get("death", 0), 4, True),
                ("%.1f" % kd, 5, True),
                (p.get("special", 0), 3, True),
                ("%sp" % (p.get("paint") or 0), 6, True),
            ])
            pg.text(line, bold=me)
            pg.text(pg.fit("  " + _name(p) + _rank_str(p.get("rank")), p.get("weapon") or ""), bold=me)
            idx += 1
    pg.rule()

    tail = ["时间 %s" % _time(d.get("played_time"))]
    if d.get("duration"):
        tail.append("耗时%ss" % d["duration"])
    pg.words(tail)
    st = d.get("push_statistics")
    if st:
        s = ["push期间", "%s胜-%s负" % (st.get("win", 0), st.get("lose", 0))]
        if st.get("kill") or st.get("assist") or st.get("death"):
            s.append("%s+%sk/%sd" % (st.get("kill", 0), st.get("assist", 0), st.get("death", 0)))
        succ = st.get("successive") or 0
        if abs(succ) >= 3:
            s.append("%d连%s" % (abs(succ), "胜" if succ > 0 else "败"))
        pg.words(s)
    if d.get("evaluate"):
        pg.text("小鱿鱿：" + d["evaluate"])
    return pg.image()


def render_coop(d, r):
    pg = Page(r)
    rw = d.get("result_wave")
    if d.get("clear"):
        result = "🎉Clear!!"
    elif rw == -1:
        result = "掉线"
    else:
        result = "W%s Failure" % rw
    rule = COOP_RULE.get(d.get("rule"), d.get("rule") or "")
    pg.bar((rule + " " if rule else "") + (d.get("stage") or ""), result)

    lv = "段位 %s %s" % (d["grade"], d.get("grade_point") or "") if d.get("grade") else "私人剧本工"
    if d.get("danger_rate") is not None:
        lv += "  危险度%d%%" % round(d["danger_rate"] * 100)
    pg.text(lv, bold=True)
    s = "打工点数+%s" % (d.get("job_point") or 0)
    if d.get("coop_point") is not None:
        s += "(%sp)" % d["coop_point"]
    if d.get("smell_meter") is not None:
        s += " boss槽%s/5" % d["smell_meter"]
    pg.text(s)

    # 波次
    pg.gap()
    pg.text("波 提交/需求(出现) 潮位 事件")
    pg.rule()
    for w in d.get("waves") or []:
        pg.text("W%s %s/%s(%s) %s %s" % (w.get("wave"), w.get("deliver"), w.get("quota"),
                                          w.get("golden_appear"), w.get("water_level") or "",
                                          w.get("event") or ""))
        sp = collections.Counter(w.get("specials") or [])
        if sp:
            pg.text("   大招 " + " ".join(k if n == 1 else "%s×%d" % (k, n) for k, n in sp.items()))
    boss = d.get("boss")
    if boss:
        sc = boss.get("scale") or {}
        s = "EX %s %s" % (boss.get("name"), "GJ!" if boss.get("defeated") else "NG")
        for k, m in (("gold", "🏅"), ("silver", "🥈"), ("bronze", "🥉")):
            if sc.get(k):
                s += " %s%s" % (m, sc[k])
        if boss.get("total_defeat") is not None:
            s += " (总击杀%s)" % boss["total_defeat"]
        pg.text(s)
    if d.get("total_deliver"):
        s = "本局蛋数 %s" % d["total_deliver"]
        if d.get("highest_eggs"):
            s += " (本期最多%s)" % d["highest_eggs"]
        pg.text(s, bold=True)

    # 玩家：每人三行
    head = [("击杀", 5, False), ("金蛋(助)", 9, True), ("死亡", 5, True), ("救人", 5, True), ("红蛋", 6, True)]
    pg.gap()
    pg.text(pg.row(head))
    pg.rule()
    for p in d.get("players") or []:
        me = bool(p.get("is_myself"))
        ga = p.get("golden_assist") or 0
        gold = "%s(%s)" % (p.get("golden_deliver", 0), ga) if ga else str(p.get("golden_deliver", 0))
        pg.text(pg.row([
            ("x%s" % p.get("defeat_enemy", 0), 5, False),
            (gold, 9, True),
            ("%sd" % p.get("rescued", 0), 5, True),
            ("%sr" % p.get("rescue", 0), 5, True),
            (p.get("deliver", 0), 6, True),
        ]), bold=me)
        sp = p.get("special_weapon") or ""
        if p.get("special_remaining") is not None:
            sp += " 剩%s" % p["special_remaining"]
        pg.text(pg.fit("  " + _name(p), sp), bold=me)
        if p.get("weapons"):
            # 熊先生印章系列名字太长，缩成「熊xx」
            pg.text("  " + " / ".join(re.sub(r"^熊先生印章", "熊", w or "?") for w in p["weapons"]))

    # 敌人
    if d.get("enemies"):
        pg.gap()
        pg.text(pg.row([("敌人", 9, False), ("击杀(我)", 8, True), ("出现", 5, True), ("总击杀", 7, True)]))
        pg.rule()
        for e in d["enemies"]:
            td, my = e.get("team_defeat") or 0, e.get("my_defeat") or 0
            pg.text(pg.row([
                (e.get("name") or "", 9, False),
                ("%s(%s)" % (td, my) if my else str(td), 8, True),
                (e.get("appear") or 0, 5, True),
                (_num(e.get("total_defeat")), 7, True),
            ]), bold=(e.get("appear") or 0) <= td)       # 全部打掉的加粗（图里是绿色）
    pg.rule()

    pg.text("时间 %s" % _time(d.get("played_time")))
    st = d.get("push_statistics")
    if st:
        s = "push期间 打工%s次 通关%s" % (st.get("total", 0), st.get("win", 0))
        if st.get("boss"):
            s += " boss %s/%s" % (st.get("boss_kill", 0), st["boss"])
        pg.text(s)
    if d.get("evaluate"):
        pg.text("小鱿鱿：" + d["evaluate"])
    return pg.image()


_RENDERERS = {}


def _renderer(args):
    key = (args.font, args.size)
    if key not in _RENDERERS:
        _RENDERERS[key] = printer.Renderer(args.size, font=args.font or None)
    return _RENDERERS[key]


def render(d, args):
    r = _renderer(args)
    if d.get("type") == "coop":
        return render_coop(d, r)
    return render_battle(d, r)


def _summary(d):
    if d.get("type") == "coop":
        return "打工 %s %s" % (d.get("stage"), "Clear" if d.get("clear") else "W%s" % d.get("result_wave"))
    return "对战 %s %s %s" % (d.get("rule"), d.get("stage"), d.get("judgement"))


# ====================================================== OneBot V11 客户端 ====
class Assembler:
    """把 bot 发来的文本拼成 JSON。超过单条长度时 bot 会按顺序拆成几条，拼起来才是完整 JSON。"""

    def __init__(self):
        self.buf = ""

    def feed(self, text):
        """返回 (完整的 dict 或 None, 不是 JSON 的普通文本或 None)。"""
        if not self.buf and not text.lstrip().startswith('{"type"'):
            return None, text
        self.buf += text
        try:
            d = json.loads(self.buf)
        except ValueError:
            if len(self.buf) > 200000:     # 拼了很久还不完整：丢掉，免得卡住
                self.buf = ""
            return None, None
        self.buf = ""
        return d, None


_CQ = re.compile(r"\[CQ:([a-z_]+)((?:,[^\]]*)?)\]")


def _unescape(t):
    return t.replace("&#91;", "[").replace("&#93;", "]").replace("&#44;", ",").replace("&amp;", "&")


def _segments(msg):
    """OneBot 消息（段数组或 CQ 码字符串） -> [("text", str) | ("image", file)]，其它段丢掉。"""
    out = []
    if isinstance(msg, str):
        pos = 0
        for m in _CQ.finditer(msg):
            if m.start() > pos:
                out.append(("text", _unescape(msg[pos:m.start()])))
            if m.group(1) == "image":
                f = re.search(r",file=([^,\]]*)", m.group(2))
                if f:
                    out.append(("image", _unescape(f.group(1))))
            pos = m.end()
        if pos < len(msg):
            out.append(("text", _unescape(msg[pos:])))
        return out
    if isinstance(msg, dict):
        msg = [msg]
    for seg in msg or []:
        data = seg.get("data") or {}
        if seg.get("type") == "text":
            out.append(("text", data.get("text", "")))
        elif seg.get("type") == "image":
            out.append(("image", data.get("file") or data.get("url") or ""))
    return out


def _image_bytes(f):
    """图片段的 file：base64://… / http(s) 链接 / 本地路径 -> 字节。"""
    if f.startswith("base64://"):
        return base64.b64decode(f[9:])
    if f.startswith(("http://", "https://")):
        with urllib.request.urlopen(f, timeout=30) as r:
            return r.read()
    if f.startswith("file://"):
        f = f[7:]
    with open(f, "rb") as fp:
        return fp.read()


def _bot_image(data, args):
    """bot 的图（白底网页截图）-> 打印位图。表格隔行的浅灰底色先抹成纯白，
    不然抖动后是一片细点，热敏纸上发灰；然后走 telegram 同一套 Bayer 抖动。"""
    import io
    from features.telegram import to_print
    im = Image.open(io.BytesIO(data))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im)
    im = im.convert("L").point(lambda p: 255 if p >= 230 else p)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return to_print(buf.getvalue(), args)


class Client:
    """最小的 OneBot V11 实现：连上 bot 的反向 WebSocket，发私聊消息事件，接 bot 调的 API。"""

    def __init__(self, args):
        self.args = args
        self.ws = None
        self.mid = int(time.time()) % 100000 * 10
        self.lock = threading.Lock()

    def connect(self):
        from websockets.sync.client import connect
        headers = {"X-Self-ID": str(self.args.self_id), "X-Client-Role": "Universal",
                   "User-Agent": "OneBot/11 logprinter"}
        if self.args.token:
            headers["Authorization"] = "Bearer " + self.args.token
        self.ws = connect(self.args.url, additional_headers=headers, open_timeout=10, max_size=None)
        self._send({"time": int(time.time()), "self_id": self.args.self_id, "post_type": "meta_event",
                    "meta_event_type": "lifecycle", "sub_type": "connect"})
        sys.stderr.write("splatoon: 已连接 %s\n" % self.args.url)

    def close(self):
        ws, self.ws = self.ws, None
        if ws:
            try:
                ws.close()
            except Exception:
                pass

    def _send(self, obj):
        with self.lock:
            self.ws.send(json.dumps(obj, ensure_ascii=False))

    def say(self, text):
        """以用户身份私聊 bot。"""
        if not self.ws:
            raise ConnectionError("还没连上 bot")
        self.mid += 1
        a = self.args
        self._send({
            "time": int(time.time()), "self_id": a.self_id, "post_type": "message",
            "message_type": "private", "sub_type": "friend", "message_id": self.mid,
            "user_id": a.user_id, "message": [{"type": "text", "data": {"text": text}}],
            "raw_message": text, "font": 0,
            "sender": {"user_id": a.user_id, "nickname": "printer", "sex": "unknown", "age": 0},
        })

    def recv(self):
        """等 bot 发来的下一条消息，返回段列表。期间 bot 调的其它 API 都回成功。"""
        while True:
            raw = self.ws.recv()
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            action = data.get("action")
            if not action:
                continue
            params = data.get("params") or {}
            segs = None
            if action in ("send_msg", "send_private_msg", "send_group_msg"):
                self.mid += 1
                result = {"message_id": self.mid}
                segs = _segments(params.get("message"))
            elif action == "get_login_info":
                result = {"user_id": self.args.self_id, "nickname": "logprinter"}
            elif action in ("get_stranger_info", "get_friend_info"):
                result = {"user_id": params.get("user_id"), "nickname": "printer", "sex": "unknown", "age": 0}
            elif action.endswith("_list"):
                result = []
            else:
                result = {}
            self._send({"status": "ok", "retcode": 0, "data": result, "echo": data.get("echo")})
            if segs:
                return segs


# 自动补 j 的指令：/last、/push（及别名 start_push / sp / start）。
# 带 i / image 的视为要标准图片：去掉这个参数（bot 的 /push 不认它）、不补 j，bot 回图片照图打印。
# 带了截图、装备、json 参数的原样发
_AUTO_J = re.compile(r"^([\/.,，。]?(?:last|push|start_push|sp|start))(?:[ ]+(.*))?$")
_IMAGE = {"i", "image"}
_NO_J = {"j", "json", "ss", "screenshot", "e", "equip"}


def _with_json(cmd):
    m = _AUTO_J.match(cmd.strip())
    if not m:
        return cmd
    opts = (m.group(2) or "").split()
    if _IMAGE & set(opts):
        return " ".join([m.group(1)] + [o for o in opts if o not in _IMAGE])
    if _NO_J & set(opts):
        return cmd
    return " ".join([m.group(1), "j"] + opts)


def _push_stopped(text):
    return "停止推送" in text and "开始推送" not in text and "无需" not in text


# ================================================================ 模式 ====
def run_file(args, emit):
    for path in args.file:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        sys.stderr.write("splatoon: %s\n" % _summary(d))
        emit(render(d, args))
        emit.tear()


class Session:
    """一个持续的对话：收消息线程负责接 bot 的回复并打印、断线重连；run() 负责读终端输入并发送。"""

    def __init__(self, args, emit):
        self.args, self.emit = args, emit
        self.cli = Client(args)
        self.connected = threading.Event()
        self.done = threading.Event()        # 置位后 run() 返回，程序结束
        self.stopping = False                # Ctrl-C 后等 /stop_push 的回复
        self.push_on = False
        self.push_cmd = None                 # 最近一次开推送的指令，重连后重发
        self.last_activity = time.time()

    # ---- 发 ----
    def send(self, text):
        text = text.strip()
        if not text:
            return
        if not self.args.raw:
            text = _with_json(text)
        if not self.connected.wait(15):
            sys.stderr.write("splatoon: 没连上 bot，没发出去：%s\n" % text)
            return
        self.cli.say(text)
        if _AUTO_J.match(text) and not text.startswith(("/last", "last", ".last")):
            self.push_cmd = text
        self.last_activity = time.time()
        pg = Page(_renderer(self.args))       # 加粗的「> 指令」，右边是时间
        pg.text(pg.fit("> " + text, dt.datetime.now().strftime("%H:%M")), bold=True)
        self.emit(pg.image())
        sys.stdout.write("> %s\n" % text)
        sys.stdout.flush()

    # ---- 收 ----
    def _on_text(self, text):
        for ln in text.splitlines():
            if ln.strip():
                self.emit(ln)
        if "开始推送" in text or "已开启推送" in text:
            self.push_on = True
        elif _push_stopped(text) or "未启动push推送" in text:
            self.push_on = False

    def _on_message(self, segs, asm):
        printed = False
        for kind, val in segs:
            if kind == "image":
                try:
                    self.emit(_bot_image(_image_bytes(val), self.args))
                except Exception as e:
                    self.emit("[图片打印失败: %s]" % e)
                printed = True
                continue
            d, plain = asm.feed(val)
            if d:
                sys.stderr.write("splatoon: 收到 %s\n" % _summary(d))
                self.emit(render(d, self.args))
                printed = True
            elif plain and plain.strip():
                self._on_text(plain)
                printed = True
        if printed:
            self.emit.tear()                 # 每条消息打完多走纸，方便撕
            self.last_activity = time.time()
            if self.stopping:                # Ctrl-C 后 /stop_push 的回复已打印：结束
                self.done.set()

    def receiver(self):
        backoff = 1
        while not self.done.is_set():
            try:
                self.cli.connect()
                backoff = 1
                self.connected.set()
                if self.push_on and self.push_cmd:   # 断线前在推送：bot 可能重启过，重发一次（已在推送会回无需重复）
                    self.send(self.push_cmd)
                asm = Assembler()
                while True:
                    self._on_message(self.cli.recv(), asm)
            except Exception as e:
                self.connected.clear()
                self.cli.close()
                if self.done.is_set() or self.stopping:
                    self.done.set()
                    return
                hint = "；可能已有另一个 splatoon 在用同一个 --self-id 连着" if "403" in str(e) else ""
                sys.stderr.write("splatoon: 连接断开（%s%s），%d 秒后重连\n" % (e, hint, backoff))
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)

    # ---- Ctrl-C ----
    def interrupt(self):
        if not (self.push_on and self.connected.is_set()):
            self.done.set()
            return False
        self.stopping = True
        try:
            self.send("/stop_push")
        except Exception:
            self.done.set()
            return False
        return True

    # ---- 主循环：读终端输入 ----
    def run(self):
        threading.Thread(target=self.receiver, daemon=True).start()
        lines = queue.Queue()

        def reader():
            for ln in iter(sys.stdin.readline, ""):
                lines.put(ln)
            lines.put(None)
        threading.Thread(target=reader, daemon=True).start()

        if not self.connected.wait(15):
            sys.stderr.write("splatoon: 暂时连不上 bot，会在后台继续重试\n")
        for c in self.args.send:
            self.send(c)
        sys.stderr.write("splatoon: 输入指令回车发送（如 /last、/push、/stop_push、/me），Ctrl-C 退出\n")

        eof = False
        while not self.done.is_set():
            if eof:
                # 输入已结束：推送开着就一直等；否则没有新回复 --wait 秒后退出
                if not self.push_on and time.time() - self.last_activity > self.args.wait:
                    return
                time.sleep(0.3)
                continue
            try:
                ln = lines.get(timeout=0.3)
            except queue.Empty:
                continue
            if ln is None:
                eof = True
                continue
            try:
                self.send(ln)
            except Exception as e:
                sys.stderr.write("splatoon: 发送失败（%s）\n" % e)
        self.cli.close()


_SESSION = None


def interrupt():
    """Ctrl-C：推送开着就先发 /stop_push，等 bot 回统计打印完再退出（见 features/__init__.py）。"""
    return bool(_SESSION and _SESSION.interrupt())


def run(args, emit):
    global _SESSION
    if args.file:
        run_file(args, emit)
        return
    _SESSION = Session(args, emit)
    _SESSION.run()
