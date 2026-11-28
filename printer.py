"""
printer — 打印相关：打印机参数、文字渲染成位图、ESC/POS 编码、送打（或存预览）。

    Renderer       日志行 -> 1bit 位图（折行、分级样式、横幅）
    escpos_raster  位图 -> 位图指令字节流（空白行用窄块、右侧空白裁掉、LZO 压缩，省字节）
    Sink           把位图作为 raw 任务送进 CUPS（USB），或直接写蓝牙串口，或攒成预览 PNG
    bt_open        打开蓝牙串口（串口不在时先用 bt_connect.swift 连一下）
    set_calibration  开关排版校准（左右留白 + 纵向拉伸）
"""

import datetime as dt
import functools
import os
import subprocess
import sys
import termios
import threading
import time
import unicodedata

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

import lzo1x

# ---- 打印机参数（来自实测校准，见 memory: t260lr-printer-calibration） ----
PRINTER = "HPRT_HM_T260LR"
DOTS_W = 384                 # 48mm @ 203dpi 实际可打印宽度
# 排版校准（默认关闭，--calib 打开）：
#   打印区偏左：内容放在 3.5mm..47.5mm 才居中 -> LEFT, RIGHT = 28, 380
#   走纸方向实测短 3.2%，纵向预拉伸补偿      -> FEED_COMP = 130 / 125.9
CALIB_LEFT, CALIB_RIGHT, CALIB_FEED_COMP = 28, 380, 130 / 125.9
LEFT, RIGHT = 0, 384         # 不留白：用满 48mm
FEED_COMP = 1.0              # 不做纵向拉伸
DOTS_PER_MM = 8

# 蓝牙（SPP 串口）。地址 / 名字来自打印机自检页 [Bluetooth Configure]。
# 真实值放在不提交的 local.env 里（./logprint 启动时加载），这里只是示例
BT_ADDR = os.environ.get("PRINTER_BT_ADDR", "00-11-22-33-44-55")
BT_PORT = os.environ.get("PRINTER_BT_PORT", "/dev/cu.HM-T260LR-xxxx")
BT_CONNECT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bt_connect.swift")

ASCII_FONT = "/System/Library/Fonts/Menlo.ttc"
CJK_FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
# 默认字体：工作区里的 Fusion Pixel 12px 等宽像素字体（中英文都有），原生 12 号最清楚
PIXEL_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "fusion-pixel-12px-monospaced-zh_hans.ttf")
# emoji 后备字体：Google Noto Emoji（黑白线稿，OFL 许可）。主字体里没有的字，这里有就用它画
EMOJI_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "NotoEmoji.ttf")
EMOJI_WGHT = 600             # 字重 300..700：400 偏细，700 在热敏纸上容易洇成一团
# 不单独画的：变体选择符（FE0E/FE0F）、零宽连接符、肤色修饰（会画成色块）
EMOJI_SKIP = {0xFE0E, 0xFE0F, 0x200D, 0x20E3} | set(range(0x1F3FB, 0x1F400))



def set_calibration(on):
    """打开/关闭排版校准。Renderer、escpos_raster 在运行时读取这些全局量。"""
    global LEFT, RIGHT, FEED_COMP
    if on:
        LEFT, RIGHT, FEED_COMP = CALIB_LEFT, CALIB_RIGHT, CALIB_FEED_COMP
    else:
        LEFT, RIGHT, FEED_COMP = 0, DOTS_W, 1.0


# ----------------------------------------------------------------- 渲染 ----
@functools.lru_cache(maxsize=None)
def _load_font(path, size):
    return ImageFont.truetype(path, size)


@functools.lru_cache(maxsize=None)
def _cmap(path):
    """字体支持的码位集合；读不了返回 None（不过滤）。"""
    try:
        from fontTools.ttLib import TTFont
        return frozenset(TTFont(path, fontNumber=0).getBestCmap())
    except Exception:
        return None


@functools.lru_cache(maxsize=None)
def emoji_font(size):
    """emoji 字体。最终大小由 Renderer.emoji_glyph 按格子缩放。没有字体文件返回 None。"""
    if not os.path.exists(EMOJI_FONT):
        return None
    f = ImageFont.truetype(EMOJI_FONT, round(size * 0.92))
    try:
        f.set_variation_by_axes([EMOJI_WGHT])
    except Exception:
        pass
    return f


@functools.lru_cache(maxsize=4096)
def char_cells(ch, font=None, size=16):
    """字符占几个半角格：东亚宽字符（W/F）占 2；宽度有歧义的（A 类，如 → · █ … “”）
    看字体里字形的实际宽度。像素字体把它们画成全角，按 1 格排就会和后面的字挤在一起。"""
    ea = unicodedata.east_asian_width(ch)
    if ea in ("W", "F"):
        return 2
    if ea != "A":
        return 1
    f = _load_font(font or ASCII_FONT, size)
    return 2 if f.getlength(ch) > f.getlength("M") * 1.5 else 1


class Renderer:
    def __init__(self, size=16, style="plain", timestamps=False, pitch=3, font=None):
        self.style = style
        self.pitch = pitch                                  # 针距（点），针粗 = pitch-1
        self.timestamps = timestamps
        # 指定了字体（如像素字体）：中英文都用它，并关闭抗锯齿，保持像素边缘锐利
        self.pixel = bool(font)
        self.font_path, self.size = font, size
        self.af = ImageFont.truetype(font or ASCII_FONT, size)
        self.cf = ImageFont.truetype(font or CJK_FONT, size)
        # 字体支持的字符集（None = 不知道，不过滤）
        cms = [_cmap(font)] if font else [_cmap(ASCII_FONT), _cmap(CJK_FONT)]
        self.cmap = None if None in cms else frozenset().union(*cms)
        self.ef = emoji_font(size)                          # emoji 后备字体
        self.ecmap = (_cmap(EMOJI_FONT) or frozenset()) if self.ef else frozenset()
        self._emoji = {}
        self.cell = round(self.af.getlength("M"))          # 半角字符宽
        self.line_h = round(size * 1.25)
        self.cols = (RIGHT - LEFT) // self.cell             # 每行半角字符数
        # 汉字墨迹的上下范围（行内坐标），emoji 按它对齐、缩放
        im = Image.new("L", (size * 3, self.line_h), 255)
        d = ImageDraw.Draw(im)
        if self.pixel:
            d.fontmode = "1"
        d.text((0, 1), "中国鹰", font=self.cf, fill=0)
        b = ImageOps.invert(im).getbbox() or (0, 0, 0, self.line_h)
        self.ink_top, self.ink_h = b[1], b[3] - b[1]

    @staticmethod
    def _wide(ch):
        """用宽字体（中文字体）画的字。"""
        return unicodedata.east_asian_width(ch) in ("W", "F")

    def kind(self, ch):
        """text = 用正文字体画；emoji = 用 emoji 字体画；None = 画不了，跳过。"""
        o = ord(ch)
        if ch == " " or self.cmap is None or o in self.cmap:
            return "text"
        if o in self.ecmap and o not in EMOJI_SKIP:
            return "emoji"
        return None

    def emoji_glyph(self, ch):
        """单个 emoji 的 1bit 字形：按墨迹裁边，再等比缩到汉字的高度、2 格宽减 2 点以内。
        Noto Emoji 的字形宽窄不一（14..27 点），直接按字号画会冒出格子、和邻字粘连。"""
        g = self._emoji.get(ch)
        if g is None:
            big = self.size * 4                              # 先画大一点，缩小后更干净
            f = emoji_font(big)
            im = Image.new("L", (big * 2, big * 2), 255)
            ImageDraw.Draw(im).text((big, big), ch, font=f, fill=0, anchor="mm")
            box = ImageOps.invert(im).getbbox()
            if box:
                im = im.crop(box)
                k = min((2 * self.cell - 2) / im.size[0], self.ink_h / im.size[1])
                im = im.resize((max(1, round(im.size[0] * k)), max(1, round(im.size[1] * k))),
                               Image.LANCZOS)
                g = im.point(lambda p: 0 if p < 150 else 255, "1")
            else:
                g = Image.new("1", (1, 1), 1)
            self._emoji[ch] = g
        return g

    def cells(self, ch):
        """排版时占几个半角格。emoji 一律 2 格（如 ❤ 在 Unicode 里算窄字符，但画出来是方的）。"""
        if self.kind(ch) == "emoji":
            return 2
        return char_cells(ch, self.font_path, self.size)

    def wrap(self, text):
        """按等宽格子折行：中文占 2 格，英文占 1 格。"""
        text = text.expandtabs(4).rstrip("\r\n")
        out, cur, w = [], "", 0
        for ch in text:
            if not ch.isprintable():
                continue
            if self.kind(ch) is None:
                continue                   # 正文字体和 emoji 字体里都没有的字，跳过
            cw = self.cells(ch)
            if w + cw > self.cols:
                out.append(cur)
                cur, w = "  ", 2           # 续行缩进两格
            cur += ch
            w += cw
        out.append(cur)
        return out

    @staticmethod
    def level(line):
        u = line.upper()
        if any(k in u for k in ("ERROR", "FATAL", "CRIT", "PANIC", "错误")):
            return "error"
        if any(k in u for k in ("WARN", "警告")):
            return "warn"
        return "info"

    def render(self, lines, styled=True):
        """lines: 原始日志行列表 -> 1bit 位图（宽 384）。
        styled=False：不按 WARN/ERROR 关键字加粗、反白（如消息标题）。"""
        rows = []  # (文字, 等级)
        for ln in lines:
            if self.timestamps:
                ln = dt.datetime.now().strftime("%H:%M:%S ") + ln
            lv = self.level(ln) if styled else "info"
            rows += [(r, lv) for r in self.wrap(ln)]

        h = self.line_h * len(rows)
        im = Image.new("L", (DOTS_W, h), 255)
        d = ImageDraw.Draw(im)
        if self.pixel:
            d.fontmode = "1"
        for i, (text, lv) in enumerate(rows):
            y = i * self.line_h
            x = LEFT
            for ch in text:
                cw = self.cell * self.cells(ch)
                if self.kind(ch) == "emoji":         # emoji：居中贴进格子，竖直方向和汉字墨迹对齐
                    g = self.emoji_glyph(ch)
                    gx = x + (cw - g.size[0]) // 2
                    gy = y + self.ink_top + (self.ink_h - g.size[1]) // 2
                    mask = ImageOps.invert(g.convert("L"))
                    for dx in ((0, 1) if lv == "warn" else (0,)):
                        im.paste(0, (gx + dx, gy), mask)
                    x += cw
                    continue
                font = self.cf if self._wide(ch) else self.af
                d.text((x, y + 1), ch, font=font, fill=0)
                if lv == "warn":                     # 警告行：加粗
                    d.text((x + 1, y + 1), ch, font=font, fill=0)
                x += cw
            if lv == "warn":                         # 警告行：下划虚线
                for xx in range(LEFT, x, 6):
                    d.line([(xx, y + self.line_h - 2), (xx + 2, y + self.line_h - 2)], fill=0, width=2)

        im = im.resize((DOTS_W, round(h * FEED_COMP)),
                       Image.NEAREST if self.pixel else Image.LANCZOS)
        if self.style == "dot":
            # 笔画向右下扩 1 点（2x2），保证再细的笔画也至少落在一根针上
            im = ImageChops.darker(im, ImageChops.offset(im, 1, 1))
            im = ImageChops.lighter(im, self._pins(im.size, self.pitch))
        im = im.point(lambda p: 0 if p < 140 else 255, "1")

        for i, (_, lv) in enumerate(rows):           # 错误行：整行反白
            if lv == "error":
                y0 = round(i * self.line_h * FEED_COMP)
                y1 = round((i + 1) * self.line_h * FEED_COMP)
                box = (max(LEFT - 3, 0), y0, RIGHT, y1)
                im.paste(ImageOps.invert(im.crop(box).convert("L")).convert("1"), box[:2])
        return im

    _pin_cache = {}

    @classmethod
    def _pins(cls, size, pitch):
        """针脚网格：pitch x pitch 格子里 (pitch-1)^2 是针（黑=保留），其余是白缝。"""
        key = (size, pitch)
        if key not in cls._pin_cache:
            tile = Image.new("L", (pitch, pitch), 255)
            tile.paste(0, (0, 0, pitch - 1, pitch - 1))
            m = Image.new("L", size, 255)
            for y in range(0, size[1], pitch):
                for x in range(0, size[0], pitch):
                    m.paste(tile, (x, y))
            cls._pin_cache[key] = m
        return cls._pin_cache[key]

    def banner(self, text):
        """撕纸线 / 开头横幅。"""
        h = round(self.line_h * 2 * FEED_COMP)
        im = Image.new("1", (DOTS_W, h), 1)
        d = ImageDraw.Draw(im)
        mid = h // 2
        for x in range(LEFT, RIGHT, 8):
            d.line([(x, mid), (x + 3, mid)], fill=0)
        tw = self.af.getlength(text)
        x0 = LEFT + (RIGHT - LEFT - tw) / 2
        d.rectangle([x0 - 6, mid - self.line_h // 2, x0 + tw + 6, mid + self.line_h // 2], fill=1)
        x = x0
        for ch in text:
            font = self.cf if self._wide(ch) else self.af
            d.text((x, mid - self.line_h // 2 + 1), ch, font=font, fill=0)
            x += font.getlength(ch)
        return im


# ------------------------------------------------------------- 输出端 ----
def _gsv0(width_bytes, rows):
    """一条标准（不压缩）GS v 0 位图指令。rows: 每行 width_bytes 字节，1=黑。"""
    h = len(rows)
    return (b"\x1dv0\x00" + bytes([width_bytes & 255, width_bytes >> 8, h & 255, h >> 8])
            + b"".join(rows))


def _blank(n):
    """n 行空白走纸：1 字节宽的白色位图，每行只花 1 字节（满宽要 48）。
    这台打印机不响应 ESC J；官方驱动也是这样用窄空白位图走纸的。"""
    out = bytearray()
    while n > 0:
        h = min(n, 120)
        out += _gsv0(1, [b"\x00"] * h)
        n -= h
    return bytes(out)


LZO_ROWS = 32    # 压缩块最多几行：实测 10/32 行正常，128 行（解压后 6KB）打印机直接丢弃


def _band(width_bytes, rows):
    """一段有内容的行。默认用官方驱动的私有压缩格式
        1D 76 30 30 wL wH hL hH <len 4B 小端> <LZO1X 数据>
    压缩后反而更大（如噪点图）就退回标准不压缩 GS v 0。"""
    raw = b"".join(rows)
    c = lzo1x.compress(raw)
    if len(c) + 4 >= len(raw):
        return _gsv0(width_bytes, rows)
    h = len(rows)
    return (b"\x1dv00" + bytes([width_bytes & 255, width_bytes >> 8, h & 255, h >> 8])
            + len(c).to_bytes(4, "little") + c)


def escpos_raster(im, feed_mm=0):
    """1bit 图 -> 位图指令字节流，尽量少发字节（蓝牙很慢）：

    - 连续的空白行合并成 1 字节宽的空白块（每行 1 字节）
    - 有内容的行按 ≤LZO_ROWS 行一块，宽度只发到这块里最右边有墨的字节，再 LZO 压缩
    feed_mm：末尾再走这么长的纸（同样用窄空白块）。
    """
    if im.mode != "1" or im.size[0] != DOTS_W:
        canvas = Image.new("1", (DOTS_W, im.size[1]), 1)
        canvas.paste(im.convert("1"), (0, 0))
        im = canvas
    bpr = DOTS_W // 8
    raw = bytes(b ^ 0xFF for b in im.tobytes())         # PIL 1=白，打印机 1=黑
    rows = [raw[i * bpr:(i + 1) * bpr] for i in range(im.size[1])]

    out = bytearray()
    i = 0
    while i < len(rows):
        if not any(rows[i]):                            # 一段空白行
            j = i
            while j < len(rows) and not any(rows[j]):
                j += 1
            out += _blank(j - i)
        else:                                           # 一段内容行（≤LZO_ROWS 行）
            j = i
            while j < len(rows) and j - i < LZO_ROWS and any(rows[j]):
                j += 1
            band = rows[i:j]
            w = max(len(r.rstrip(b"\x00")) for r in band)
            out += _band(w, [r[:w] for r in band])
        i = j
    if feed_mm:
        out += _blank(round(feed_mm * DOTS_PER_MM * FEED_COMP))
    return bytes(out)


def bt_open(port=BT_PORT, addr=BT_ADDR, wait=15):
    """打开蓝牙串口，返回 fd。串口不存在（打印机重启/刚配对）时先跑 bt_connect.swift。

    蓝牙很慢（实测约 0.5KB/s），写入会按链路速度阻塞，这是正常的。
    """
    if not os.path.exists(port):
        sys.stderr.write("蓝牙：%s 不在，正在连接打印机…\n" % port)
        r = subprocess.run(["swift", BT_CONNECT, addr], capture_output=True, text=True)
        sys.stderr.write(r.stdout + r.stderr)
        deadline = time.time() + wait
        while not os.path.exists(port) and time.time() < deadline:
            time.sleep(0.5)
        if not os.path.exists(port):
            raise OSError("蓝牙串口 %s 没有出现：打印机开机了吗？配对了吗？" % port)
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
    a = termios.tcgetattr(fd)
    a[3] = 0                                   # lflag 清零：raw，不回显不加工
    termios.tcsetattr(fd, termios.TCSANOW, a)
    time.sleep(1.5)                            # 等 RFCOMM 链路建立，太早写会丢开头
    os.write(fd, b"\x1b@")                     # ESC @ 初始化
    return fd


class Sink:
    def __init__(self, printer, preview=None, bt=False):
        self.printer = printer
        self.preview = preview
        self.bt = bt
        self.fd = None                         # 蓝牙串口，第一次送打时打开，整个会话保持
        self.pages = []

    def _drain(self, nbytes):
        """等串口缓冲排空，但设上限：macOS 蓝牙串口的 tcdrain 偶尔永远不返回。"""
        t = threading.Thread(target=termios.tcdrain, args=(self.fd,), daemon=True)
        t.start()
        t.join(10 + nbytes / 400)              # 按 0.5KB/s 估算，再宽限 10 秒
        if t.is_alive():
            sys.stderr.write("蓝牙：等缓冲排空超时，继续（数据一般已送出）\n")

    def _bt_write(self, job):
        for attempt in (1, 2):                 # 断线（打印机休眠/重启）就重连一次
            try:
                if self.fd is None:
                    self.fd = bt_open()
                n = 0
                while n < len(job):
                    n += os.write(self.fd, job[n:n + 1024])
                self._drain(len(job))
                return
            except OSError as e:
                if self.fd is not None:
                    try:
                        os.close(self.fd)
                    except OSError:
                        pass
                    self.fd = None
                if attempt == 2:
                    sys.stderr.write("蓝牙送打失败: %s\n" % e)
                    return
                sys.stderr.write("蓝牙写入出错（%s），重连…\n" % e)

    def send(self, im, feed_mm=0):
        if self.preview:
            self.pages.append(im)
            if feed_mm:                        # 预览里也画出走纸留白
                rows = round(feed_mm * DOTS_PER_MM * FEED_COMP)
                self.pages.append(Image.new("1", (DOTS_W, rows), 1))
            return
        job = escpos_raster(im, feed_mm)
        if self.bt:
            self._bt_write(job)
            return
        r = subprocess.run(
            ["lp", "-d", self.printer, "-o", "raw", "-t", "logprinter", "-s"],
            input=job, capture_output=True,
        )
        if r.returncode:
            sys.stderr.write("lp 失败: %s\n" % r.stderr.decode(errors="replace"))

    def close(self):
        if self.fd is not None:
            time.sleep(1)                      # tcdrain 只保证出了电脑，给打印机一点时间收完
            # close 也会等缓冲排空，同样可能卡住：放到后台线程，最多等 5 秒
            t = threading.Thread(target=os.close, args=(self.fd,), daemon=True)
            t.start()
            t.join(5)
            self.fd = None
        if self.preview and self.pages:
            h = sum(p.size[1] for p in self.pages)
            sheet = Image.new("1", (DOTS_W, h), 1)
            y = 0
            for p in self.pages:
                sheet.paste(p, (0, y))
                y += p.size[1]
            sheet.save(self.preview)
            sys.stderr.write("预览已保存: %s\n" % self.preview)
