"""
features — 可扩展的打印功能。每个功能是本目录下的一个 .py 文件，主程序自动发现，
并注册成同名子命令：  ./logprint <功能名> [功能参数] [通用参数]

新增功能：复制 _template.py，改个名字，实现 run() 即可。文件名以 _ 开头的不会被加载。

功能模块约定：
    NAME     子命令名（必填）
    HELP     一句话说明（必填）
    TITLE    开头横幅文字，默认 NAME.upper()
    ONESHOT  True = 内容一次产出完毕、整页作为一个任务打印（如系统状态）；
             False = 持续产出、边来边打（如日志、时钟），Ctrl-C 结束。默认 False
    add_arguments(parser)  可选，给子命令加自己的参数
    run(args, emit)        必填。调用 emit("一行文字") 输出；函数返回即结束
                           一条完整内容（一条消息、一次读数）结束时调用 emit.tear()，
                           立即送打并多走一段纸（--tear-feed），方便撕取
    interrupt()            可选。用户按 Ctrl-C 时先调用它（在主线程里），可以通知服务端收尾并继续 emit；
                           返回 True 时主程序再等最多 10 秒，把 run() 之后输出的内容打完（run 返回即结束）
"""

import importlib
import pkgutil


def discover():
    """返回 {名字: 模块}，按文件名排序。"""
    found = {}
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(__name__ + "." + info.name)
        found[mod.NAME] = mod
    return found
