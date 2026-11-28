"""Telegram 机器人：把私聊和所在群组里的新消息实时打印出来。

    export TELEGRAM_BOT_TOKEN=123456:ABC...     # 找 @BotFather 用 /newbot 创建，拿到令牌
    ./logprint telegram                         # 只打启动之后的新消息
    ./logprint telegram --chats -100123,4567    # 只打这几个会话（ID 见运行时终端输出）
    ./logprint telegram --preview tg.png        # 不打印，Ctrl-C 后存预览图

群组里要收到全部消息（不只是 /命令 和 @机器人），先在 @BotFather 里
/setprivacy → 选机器人 → Disable，然后把机器人移出群再重新拉进来；或者把它设为群管理员。

每条消息：
    ███ 张三 · 周末爬山群      14:03 ███     ← 反白标题栏
    明天早上 7 点地铁站集合
    [图片 Bayer 抖动]
    图片说明文字
文字直接打印（emoji 用黑白的 Noto Emoji 字体画，两种字体里都没有的字跳过）；图片、静态贴纸、图片文件用 8x8 Bayer
有序抖动转成黑白点阵后打印。语音、视频等其它类型只打一行 [类型] 占位。
"""

import datetime as dt
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageChops, ImageOps

import printer

NAME = "telegram"
HELP = "Telegram 机器人：实时打印私聊和群组的新消息，图片做 Bayer 抖动"
TITLE = "TELEGRAM"
ONESHOT = False

API = "https://api.telegram.org"

# 非文字、非图片消息的占位说明
OTHER_KINDS = [("voice", "语音"), ("audio", "音频"), ("video", "视频"), ("video_note", "视频消息"),
               ("animation", "GIF"), ("document", "文件"), ("location", "位置"), ("contact", "名片"),
               ("poll", "投票"), ("dice", "骰子"), ("venue", "地点")]


def add_arguments(p):
    p.add_argument("--token", default=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
                   help="机器人令牌（建议用环境变量 TELEGRAM_BOT_TOKEN）")
    p.add_argument("--chats", default=os.environ.get("TELEGRAM_CHATS", ""),
                   help="只打印这些会话，逗号分隔的 chat id（或环境变量 TELEGRAM_CHATS）；默认全部")
    p.add_argument("--backlog", action="store_true",
                   help="启动时也打印机器人离线期间积压的消息（默认跳过，只打新消息）")
    p.add_argument("--no-images", action="store_true", help="图片只打 [图片] 占位，不打图")
    p.add_argument("--max-mm", type=float, default=200,
                   help="单张图最长多少 mm，超出就等比缩小（默认 200；0 = 不限）")
    p.add_argument("--dot", type=int, default=1,
                   help="抖动点的大小（打印点数）。热敏纸洇得厉害、图发糊时试 2（默认 1）")
    p.add_argument("--gamma", type=float, default=1.2,
                   help="图片提亮系数，>1 更亮，抵消热敏纸洇墨变暗（默认 1.2）")


# ------------------------------------------------------------- Bot API ----
class Bot:
    def __init__(self, token):
        self.token = token

    def call(self, method, **params):
        """params 原样作为 API 参数。HTTP 超时比长轮询的 timeout 参数多留 20 秒。
        （别把 API 的 timeout=0 当成 socket 超时：那会变成非阻塞连接，立刻报 Errno 36）"""
        data = urllib.parse.urlencode(
            {k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in params.items()}).encode()
        req = urllib.request.Request("%s/bot%s/%s" % (API, self.token, method), data=data)
        try:
            with urllib.request.urlopen(req, timeout=int(params.get("timeout", 0)) + 20) as r:
                res = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                res = json.load(e)
            except ValueError:
                raise e
        if not res.get("ok"):
            raise ApiError(res.get("error_code", 0), res.get("description", "未知错误"))
        return res["result"]

    def download(self, file_id):
        path = self.call("getFile", file_id=file_id)["file_path"]
        url = "%s/file/bot%s/%s" % (API, self.token, path)
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.read()


class ApiError(Exception):
    def __init__(self, code, desc):
        super().__init__("%d %s" % (code, desc))
        self.code = code


# ------------------------------------------------------------- 图片 ----
def _bayer(n):
    """n x n Bayer 矩阵（n 为 2 的幂），值 0..n*n-1。"""
    m = [[0]]
    while len(m) < n:
        k = len(m)
        m = [[4 * m[y % k][x % k] + [[0, 2], [3, 1]][y // k][x // k] for x in range(2 * k)]
             for y in range(2 * k)]
    return m


_THRESH = {}


def _threshold_map(size):
    """铺满 size 的 8x8 Bayer 阈值图：阈值 = (b + 0.5) * 256 / 64。"""
    if size not in _THRESH:
        b = _bayer(8)
        tile = Image.new("L", (8, 8))
        tile.putdata([round((b[y][x] + 0.5) * 4) for y in range(8) for x in range(8)])
        m = Image.new("L", size)
        for y in range(0, size[1], 8):
            for x in range(0, size[0], 8):
                m.paste(tile, (x, y))
        _THRESH.clear()                    # 只缓存最近一个尺寸
        _THRESH[size] = m
    return _THRESH[size]


def bayer_dither(im):
    """灰度图 -> 1bit：像素比阈值暗就打黑点。"""
    t = _threshold_map(im.size)
    return ImageChops.subtract(t, im).point(lambda p: 0 if p else 255, "1")


def to_print(data, args):
    """图片字节 -> 适合热敏纸的 1bit 位图（宽 384，内容在 LEFT..RIGHT）。"""
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA", "P"):    # 透明背景（贴纸、PNG）垫白
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im)
    im = im.convert("L")

    dot = max(1, args.dot)
    w = (printer.RIGHT - printer.LEFT) // dot
    h = max(1, round(im.size[1] * w / im.size[0] * printer.FEED_COMP))
    if args.max_mm > 0:
        hmax = int(args.max_mm * printer.DOTS_PER_MM / dot)
        if h > hmax:                       # 太长：等比缩小，居中
            w, h = max(1, round(w * hmax / h)), hmax
    im = im.resize((w, h), Image.LANCZOS)
    im = ImageOps.autocontrast(im, cutoff=1)
    if args.gamma != 1:
        g = 1 / args.gamma
        im = im.point([round(255 * (i / 255) ** g) for i in range(256)])
    im = bayer_dither(im)
    if dot > 1:
        im = im.resize((w * dot, h * dot), Image.NEAREST)

    out = Image.new("1", (printer.DOTS_W, im.size[1]), 1)
    x = printer.LEFT + (printer.RIGHT - printer.LEFT - im.size[0]) // 2
    out.paste(im, (x, 0))
    return out


# ------------------------------------------------------------- 文字 ----
_RENDERERS = {}


def _renderer(args):
    """和正文同一套渲染器（同字体、同 emoji 后备），按字体/字号缓存。"""
    key = (args.font, args.size)
    if key not in _RENDERERS:
        _RENDERERS[key] = printer.Renderer(args.size, font=args.font or None)
    return _RENDERERS[key]


def header(left, right, args):
    """反白标题栏：左边发送者 · 会话，右边时间。放不下就截断左边。"""
    r = _renderer(args)
    left = "".join(ch for ch in left if ch.isprintable() and r.kind(ch))
    w = lambda t: sum(r.cells(c) for c in t)
    room = r.cols - 2 - w(right) - 2             # 两头各留 1 格，中间至少 2 格
    while left and w(left) > room:
        left = left[:-1]
    line = " " + left + " " * (r.cols - 1 - w(left) - w(right) - 1) + right + " "
    im = r.render([line], styled=False)
    inv = Image.new("1", im.size, 1)              # 只反白 LEFT..RIGHT 这一段
    box = (printer.LEFT, 0, printer.RIGHT, im.size[1])
    inv.paste(ImageOps.invert(im.crop(box).convert("L")).convert("1"), box[:2])
    return inv


def _name(u):
    if not u:
        return "?"
    n = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
    return n or u.get("title") or u.get("username") or str(u.get("id", "?"))


# ------------------------------------------------------------- 消息 ----
def _best_photo(sizes, want=printer.DOTS_W):
    """photo 数组里挑宽度够用的最小一张，省流量。"""
    sizes = sorted(sizes, key=lambda s: s.get("width", 0))
    for s in sizes:
        if s.get("width", 0) >= want:
            return s
    return sizes[-1]


def handle(bot, msg, args, emit):
    chat = msg.get("chat", {})
    who = _name(msg.get("from") or msg.get("sender_chat"))
    if chat.get("type") != "private":
        who += " · " + _name(chat)
    t = dt.datetime.fromtimestamp(msg.get("date", time.time()))
    emit(header(who, t.strftime("%H:%M"), args))

    fwd = msg.get("forward_origin")
    if fwd:
        src = fwd.get("sender_user") or fwd.get("sender_chat") or fwd.get("chat")
        emit("[转发自 %s]" % (_name(src) if src else fwd.get("sender_user_name", "?")))
    rep = msg.get("reply_to_message")
    if rep:
        quote = (rep.get("text") or rep.get("caption") or "").replace("\n", " ")
        emit("[回复 %s] %s" % (_name(rep.get("from")), quote[:30]))

    img = None
    if "photo" in msg:
        img = ("图片", _best_photo(msg["photo"])["file_id"])
    elif "sticker" in msg:
        s = msg["sticker"]
        if s.get("is_animated") or s.get("is_video"):
            emit("[动态贴纸 %s]" % s.get("emoji", ""))
        else:
            img = ("贴纸", s["file_id"])
    elif msg.get("document", {}).get("mime_type", "").startswith("image/"):
        img = ("图片文件", msg["document"]["file_id"])
    else:
        for key, label in OTHER_KINDS:
            if key in msg:
                extra = msg[key].get("file_name", "") if isinstance(msg[key], dict) else ""
                emit("[%s] %s" % (label, extra) if extra else "[%s]" % label)
                break

    if img:
        if args.no_images:
            emit("[%s]" % img[0])
        else:
            try:
                emit(to_print(bot.download(img[1]), args))
            except Exception as e:         # 下载/解码失败：打一行说明，不影响后续消息
                emit("[%s 打印失败: %s]" % (img[0], e))

    for ln in (msg.get("text") or msg.get("caption") or "").split("\n"):
        emit(ln)
    emit.tear()                            # 每条消息后多走纸，方便撕


class _Backoff:
    """网络出错时等待：1、2、4 … 秒，最多 60 秒；成功后 reset。令牌无效（401）直接报错。"""
    def __init__(self):
        self.s = 1

    def reset(self):
        self.s = 1

    def wait(self, e):
        if isinstance(e, ApiError):
            if e.code == 401:
                raise RuntimeError("令牌无效（401）")
            why = e
        else:
            why = "连不上 Telegram（%s）" % getattr(e, "reason", e)
        sys.stderr.write("telegram: %s，%d 秒后重试\n" % (why, self.s))
        time.sleep(self.s)
        self.s = min(self.s * 2, 60)


def _call_retry(bot, backoff, method, **params):
    """启动阶段的请求也要扛住网络抖动（代理切节点等），不能一出错就退出。"""
    while True:
        try:
            res = bot.call(method, **params)
            backoff.reset()
            return res
        except (ApiError, urllib.error.URLError, OSError) as e:
            backoff.wait(e)


def run(args, emit):
    if not args.token:
        raise RuntimeError("缺少令牌：设置环境变量 TELEGRAM_BOT_TOKEN 或传 --token")
    bot = Bot(args.token)
    backoff = _Backoff()
    me = _call_retry(bot, backoff, "getMe")
    allow = {int(c) for c in args.chats.replace(" ", "").split(",") if c}
    sys.stderr.write("telegram: 已登录 @%s%s\n" % (
        me.get("username"), "，只打印会话 %s" % sorted(allow) if allow else ""))
    if not me.get("can_read_all_group_messages"):
        sys.stderr.write("telegram: 隐私模式开着，群里只能收到 /命令 和 @机器人 的消息；"
                         "要收全部消息请在 @BotFather /setprivacy 设为 Disable，再把机器人重新拉进群\n")
    try:
        bot.call("deleteWebhook")          # 设过 webhook 的话 getUpdates 会报 409
    except (ApiError, OSError):
        pass

    offset = None
    if not args.backlog:                   # 跳过积压：取最后一条，从它之后开始
        last = _call_retry(bot, backoff, "getUpdates", offset=-1, timeout=0)
        if last:
            offset = last[-1]["update_id"] + 1
    sys.stderr.write("telegram: 开始收消息\n")

    while True:
        params = dict(timeout=50, allowed_updates=["message"])
        if offset is not None:
            params["offset"] = offset
        updates = _call_retry(bot, backoff, "getUpdates", **params)

        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message")
            if not msg:
                continue
            cid = msg.get("chat", {}).get("id")
            sys.stderr.write("telegram: 会话 %s（%s）来消息\n" % (cid, _name(msg.get("chat"))))
            if allow and cid not in allow:
                continue
            handle(bot, msg, args, emit)
