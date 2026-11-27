"""跟随日志文件（像 tail -f），新写入的行实时打印。"""

import os
import time

NAME = "file"
HELP = "跟随文件，实时打印新行（tail -f）"
TITLE = "LOG"


def add_arguments(p):
    p.add_argument("path", help="日志文件路径")


def run(args, emit):
    with open(args.path, "r", errors="replace") as f:
        f.seek(0, os.SEEK_END)
        while True:
            line = f.readline()
            if line:
                emit(line)
            else:
                time.sleep(0.2)
