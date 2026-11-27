"""
printer — 打印相关：打印机参数、文字渲染成位图、ESC/POS 编码、送打（或存预览）。

    Renderer       日志行 -> 1bit 位图（折行、分级样式、横幅）
    escpos_raster  位图 -> ESC/POS GS v 0 字节流
    Sink           把位图作为 raw 任务送进 CUPS，或攒成预览 PNG
    set_calibration  开关排版校准（左右留白 + 纵向拉伸）
"""

import datetime as dt
import os
import subprocess
import sys
import unicodedata

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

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

ASCII_FONT = "/System/Library/Fonts/Menlo.ttc"
CJK_FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
# 默认字体：工作区里的 Fusion Pixel 12px 等宽像素字体（中英文都有），原生 12 号最清楚
PIXEL_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "fusion-pixel-12px-monospaced-zh_hans.ttf")



def set_calibration(on):
    """打开/关闭排版校准。Renderer、escpos_raster 在运行时读取这些全局量。"""
    global LEFT, RIGHT, FEED_COMP
    if on:
        LEFT, RIGHT, FEED_COMP = CALIB_LEFT, CALIB_RIGHT, CALIB_FEED_COMP
    else:
        LEFT, RIGHT, FEED_COMP = 0, DOTS_W, 1.0


# ----------------------------------------------------------------- 渲染 ----
class Renderer:
    def __init__(self, size=16, style="plain", timestamps=False, pitch=3, font=None):
        self.style = style
        self.pitch = pitch                                  # 针距（点），针粗 = pitch-1
        self.timestamps = timestamps
        # 指定了字体（如像素字体）：中英文都用它，并关闭抗锯齿，保持像素边缘锐利
        self.pixel = bool(font)
        self.af = ImageFont.truetype(font or ASCII_FONT, size)
        self.cf = ImageFont.truetype(font or CJK_FONT, size)
        self.cmap = None                                    # 字体支持的字符集
        if font:
            try:
                from fontTools.ttLib import TTFont
                self.cmap = set(TTFont(font, fontNumber=0).getBestCmap())
            except Exception:
                pass
        self.cell = round(self.af.getlength("M"))          # 半角字符宽
        self.line_h = round(size * 1.25)
        self.cols = (RIGHT - LEFT) // self.cell             # 每行半角字符数

    @staticmethod
    def _wide(ch):
        return unicodedata.east_asian_width(ch) in ("W", "F")

    def wrap(self, text):
        """按等宽格子折行：中文占 2 格，英文占 1 格。"""
        text = text.expandtabs(4).rstrip("\r\n")
        out, cur, w = [], "", 0
        for ch in text:
            if not ch.isprintable():
                continue
            if self.cmap is not None and ch != " " and ord(ch) not in self.cmap:
                continue                   # 字体里没有的字（emoji 等）跳过
            cw = 2 if self._wide(ch) else 1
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

    def render(self, lines):
        """lines: 原始日志行列表 -> 1bit 位图（宽 384）。"""
        rows = []  # (文字, 等级)
        for ln in lines:
            if self.timestamps:
                ln = dt.datetime.now().strftime("%H:%M:%S ") + ln
            lv = self.level(ln)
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
                font = self.cf if self._wide(ch) else self.af
                d.text((x, y + 1), ch, font=font, fill=0)
                if lv == "warn":                     # 警告行：加粗
                    d.text((x + 1, y + 1), ch, font=font, fill=0)
                x += self.cell * (2 if self._wide(ch) else 1)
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
def escpos_raster(im, feed_mm=0):
    """1bit 图 -> ESC/POS GS v 0 位图指令，分成 ≤128 行的条带。

    feed_mm：在末尾追加这么长的空白位图来走纸。这台打印机不响应 ESC J，
    但 GS v 0 一定能用，所以用空白行把纸推出去。
    """
    if feed_mm:
        extra = round(feed_mm * DOTS_PER_MM * FEED_COMP)
        padded = Image.new("1", (DOTS_W, im.size[1] + extra), 1)
        padded.paste(im, (0, 0))
        im = padded
    out = bytearray()
    bpr = DOTS_W // 8
    for top in range(0, im.size[1], 128):
        band = im.crop((0, top, DOTS_W, min(top + 128, im.size[1])))
        data = bytes(b ^ 0xFF for b in band.tobytes())   # PIL 1=白，打印机 1=黑
        hh = band.size[1]
        out += b"\x1dv0\x00" + bytes([bpr & 255, bpr >> 8, hh & 255, hh >> 8]) + data
    return bytes(out)


class Sink:
    def __init__(self, printer, preview=None):
        self.printer = printer
        self.preview = preview
        self.pages = []

    def send(self, im, feed_mm=0):
        if self.preview:
            self.pages.append(im)
            return
        job = escpos_raster(im, feed_mm)
        r = subprocess.run(
            ["lp", "-d", self.printer, "-o", "raw", "-t", "logprinter", "-s"],
            input=job, capture_output=True,
        )
        if r.returncode:
            sys.stderr.write("lp 失败: %s\n" % r.stderr.decode(errors="replace"))

    def close(self):
        if self.preview and self.pages:
            h = sum(p.size[1] for p in self.pages)
            sheet = Image.new("1", (DOTS_W, h), 1)
            y = 0
            for p in self.pages:
                sheet.paste(p, (0, y))
                y += p.size[1]
            sheet.save(self.preview)
            sys.stderr.write("预览已保存: %s\n" % self.preview)
