"""
功能模板：复制成 features/<名字>.py，改 NAME/HELP，实现 run()。

例：天气、Home Assistant 传感器、时钟……
    ./logprint <NAME> [--你的参数] [--size 24 --preview x.png 等通用参数]
"""

NAME = "example"
HELP = "示例功能（模板）"
TITLE = "EXAMPLE"   # 开头横幅，可省略
ONESHOT = True      # 一页内容一次打完；持续输出的功能设为 False


def add_arguments(p):
    """可选：功能自己的命令行参数。"""
    p.add_argument("--who", default="world", help="示例参数")


def run(args, emit):
    """产出内容：每调用一次 emit 就是一行。ONESHOT=False 时可在这里循环 + sleep。"""
    emit("hello, %s" % args.who)
    emit("中文也可以，宽度自动折行")
