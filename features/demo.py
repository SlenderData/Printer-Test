"""随机假日志，用来看打印效果。"""

import datetime as dt
import random
import time

NAME = "demo"
HELP = "持续生成假日志（Ctrl-C 结束）"
TITLE = "LOG"

MSGS = [
    "INFO  server started on :8080",
    "DEBUG cache warmup 128/128 keys",
    "INFO  GET /api/users 200 12ms",
    "INFO  用户 alice 登录成功",
    "WARN  slow query: SELECT * FROM orders (842ms)",
    "INFO  POST /api/orders 201 34ms",
    "ERROR connection reset by peer: redis://10.0.0.7:6379",
    "INFO  retrying in 2s ...",
    "INFO  定时任务 backup 完成，耗时 3.2s",
]


def run(args, emit):
    while True:
        emit(dt.datetime.now().strftime("%H:%M:%S ") + random.choice(MSGS))
        time.sleep(random.uniform(0.3, 2.5))
