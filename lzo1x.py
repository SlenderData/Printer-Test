"""
lzo1x — 纯 Python 的 LZO1X 压缩 / 解压（无第三方依赖）。

用途：HM-T260LR 官方驱动（raster-poooli）发的私有压缩位图块
    1D 76 30 30 wL wH hL hH <len 4字节小端> <LZO1X 数据>
数据就是标准 LZO1X 流（以 11 00 00 结尾），与 lzo1x_decompress 兼容。

compress 只生成三种指令，解压器都认识：
    首段字面量（17+n）、字面量段、M2（距离≤2048 长度3..8）、M3（距离≤16384）、结束标记。
块不超过 16KB 时距离一定 ≤16384，用不到 M4。
"""

M2_MAX_LEN, M2_MAX_OFFSET, M3_MAX_OFFSET = 8, 0x0800, 0x4000


def _len_extra(out, n):
    """长度扩展：n 用若干个 0（各 255）+ 余数表示。"""
    while n > 255:
        out.append(0)
        n -= 255
    out.append(n)


def compress(src):
    src = bytes(src)
    n = len(src)
    out = bytearray()
    state_at = -1           # 上一个匹配里存放"后随字面量个数"的那个字节的位置
    lit_start = 0           # 待输出字面量的起点
    table = {}              # 3 字节 -> 最近位置
    i = 0

    def flush_literals(end):
        nonlocal state_at
        k = end - lit_start
        if k == 0:
            return
        if state_at < 0 and not out:            # 流的开头
            if k <= 238:
                out.append(17 + k)
            else:
                out.append(0)
                _len_extra(out, k - 3 - 15)
        elif k <= 3:                            # 1..3 个：塞进上个匹配的低 2 位
            out[state_at] |= k
        elif k - 3 <= 15:
            out.append(k - 3)
        else:
            out.append(0)
            _len_extra(out, k - 3 - 15)
        out.extend(src[lit_start:end])

    while i + 3 <= n:
        key = src[i:i + 3]
        cand = table.get(key)
        table[key] = i
        if cand is not None and i - cand <= M3_MAX_OFFSET and i > 0:
            d = i - cand
            m = 3
            while i + m < n and src[cand + m] == src[i + m]:
                m += 1
            flush_literals(i)
            if m <= M2_MAX_LEN and d <= M2_MAX_OFFSET:
                state_at = len(out)
                out.append(((m - 1) << 5) | (((d - 1) & 7) << 2))
                out.append((d - 1) >> 3)
            else:
                t = m - 2
                if t <= 31:
                    out.append(32 | t)
                else:
                    out.append(32)
                    _len_extra(out, t - 31)
                v = (d - 1) << 2
                state_at = len(out)
                out.append(v & 255)
                out.append(v >> 8)
            # 匹配内部的位置也登记进表，后面能找到更多重复
            for p in range(i + 1, min(i + m, n - 2)):
                table[src[p:p + 3]] = p
            i += m
            lit_start = i
        else:
            i += 1
    flush_literals(n)
    out += b"\x11\x00\x00"                      # 结束标记（M4，距离 0）
    return bytes(out)


def decompress(src, out_len=None):
    """标准 LZO1X 解压（含 M1/M4），用于校验官方驱动数据和自己的压缩结果。"""
    src = bytes(src)
    out = bytearray()
    ip = 0

    def copy_match(dist, length):
        p = len(out) - dist
        if p < 0:
            raise ValueError("lzo: 距离越界")
        for k in range(length):                 # 允许重叠（如距离 1 的长串）
            out.append(out[p + k])

    def ext(t, mask_max):
        nonlocal ip
        if t == 0:
            t = mask_max
            while src[ip] == 0:
                t += 255
                ip += 1
            t += src[ip]
            ip += 1
        return t

    t = src[ip]
    if t > 17:                                  # 首段字面量
        ip += 1
        t -= 17
        out += src[ip:ip + t]
        ip += t
        after_lit = t >= 4
        state = t if t < 4 else 0
    else:
        after_lit, state = False, 0

    while True:
        if state:                               # 上个匹配后随的 1..3 个字面量已拷贝
            pass
        t = src[ip]
        ip += 1
        if t < 16:
            if state == 0 and not after_lit:    # 字面量段
                t = ext(t, 15) + 3
                out += src[ip:ip + t]
                ip += t
                after_lit, state = True, 0
                continue
            if after_lit:                       # 字面量段之后的 M1：长度 3，距离 2049+
                dist = 1 + 0x0800 + (t >> 2) + (src[ip] << 2)
                ip += 1
                copy_match(dist, 3)
            else:                               # 短字面量之后的 M1：长度 2
                dist = 1 + (t >> 2) + (src[ip] << 2)
                ip += 1
                copy_match(dist, 2)
            s = t & 3
        elif t >= 64:                           # M2
            dist = 1 + ((t >> 2) & 7) + (src[ip] << 3)
            ip += 1
            copy_match(dist, (t >> 5) + 1)
            s = t & 3
        elif t >= 32:                           # M3
            length = ext(t & 31, 31) + 2
            v = src[ip] | (src[ip + 1] << 8)
            ip += 2
            copy_match(1 + (v >> 2), length)
            s = v & 3
        else:                                   # M4（含结束标记）
            hi = (t & 8) << 11
            length = ext(t & 7, 7) + 2
            v = src[ip] | (src[ip + 1] << 8)
            ip += 2
            dist = hi + (v >> 2)
            if dist == 0:
                break                           # 结束标记
            copy_match(dist + 0x4000, length)
            s = v & 3
        after_lit = False
        state = s
        if s:                                   # 后随 1..3 个字面量
            out += src[ip:ip + s]
            ip += s
    if out_len is not None and len(out) != out_len:
        raise ValueError("lzo: 解压长度 %d，期望 %d" % (len(out), out_len))
    return bytes(out)
