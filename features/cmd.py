"""运行一条命令，把它的输出（stdout+stderr）实时打印。"""

import subprocess

NAME = "cmd"
HELP = "运行命令并实时打印其输出"
TITLE = "LOG"


def add_arguments(p):
    p.add_argument("command", help="要运行的命令，如 \"ping baidu.com\"")


def run(args, emit):
    p = subprocess.Popen(args.command, shell=True, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
    for line in iter(p.stdout.readline, ""):
        emit(line)
