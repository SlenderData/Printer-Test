"""系统状态：一页 macOS 主机信息 + CPU/内存占用前五的进程。"""

import datetime as dt
import subprocess

NAME = "status"
HELP = "打印一页系统状态"
ONESHOT = True


def _sh(cmd):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return ""


def _top(sort_flag, field, fmt, n=5):
    rows = []
    for ln in _sh("ps -Aceo %s,comm %s" % (field, sort_flag)).splitlines()[1:n + 1]:
        val, _, name = ln.strip().partition(" ")
        rows.append(fmt(float(val), name.strip()[:20]))
    return rows


def run(args, emit):
    emit("== 系统状态 %s ==" % dt.datetime.now().strftime("%m-%d %H:%M:%S"))
    emit("主机  " + _sh("scutil --get ComputerName"))
    emit("系统  macOS %s %s" % (_sh("sw_vers -productVersion"), _sh("uname -m")))
    up = _sh("uptime")
    if " up " in up:
        up = up.split(" up ", 1)[1].split(" user")[0].rsplit(",", 1)[0]
    emit("运行  " + up.strip())
    emit("负载  " + " ".join(_sh("sysctl -n vm.loadavg").strip("{} ").split()))
    emit("CPU   %s x%s" % (_sh("sysctl -n machdep.cpu.brand_string"), _sh("sysctl -n hw.ncpu")))

    page = int(_sh("pagesize") or 4096)
    vm = {}
    for ln in _sh("vm_stat").splitlines()[1:]:
        k, _, v = ln.partition(":")
        if v.strip().rstrip(".").isdigit():
            vm[k.strip()] = int(v.strip().rstrip("."))
    used = sum(vm.get(k, 0) for k in ("Pages active", "Pages wired down",
                                      "Pages occupied by compressor")) * page
    total = int(_sh("sysctl -n hw.memsize") or 0)
    emit("内存  已用 %.1fGB / %dGB" % (used / 2**30, total / 2**30))

    # macOS 上 / 只是系统卷，用户数据在 Data 卷
    df = _sh("df -h /System/Volumes/Data").splitlines()
    if len(df) > 1:
        p = df[1].split()
        emit("磁盘  已用 %s / %s (%s)" % (p[2], p[1], p[4]))
    batt = _sh("pmset -g batt | grep -Eo '[0-9]+%; [a-zA-Z ]+' | head -1")
    if batt:
        emit("电池  " + batt)
    emit("网络  " + (_sh("ipconfig getifaddr en0") or _sh("ipconfig getifaddr en1") or "无"))

    emit("-- CPU 占用前五 --")
    for ln in _top("-r", "pcpu", lambda v, n: "%5.1f%%  %s" % (v, n)):
        emit(ln)
    emit("-- 内存占用前五 --")
    for ln in _top("-m", "rss", lambda v, n: "%5dMB  %s" % (v / 1024, n)):
        emit(ln)
