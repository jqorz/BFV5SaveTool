"""程序入口。"""
import ctypes
import os
import sys
import traceback

from . import win32
from .core import app_dir


def main(argv=None):
    """启动程序，返回退出码。argv 为命令行参数（不含程序名）。"""
    argv = sys.argv[1:] if argv is None else argv
    win32.enable_dpi_awareness()                 # 必须在创建任何窗口之前

    single = win32.SingleInstance()
    if single.already_exists:
        # 已经在运行了（多半收在托盘里）：让它把主窗口显示出来，自己退出
        single.signal_existing()
        return 0

    import tkinter as tk
    from .core import Config
    from .gui import App

    start_hidden = '--tray' in argv               # 启动后不显示主窗口，直接收进托盘
    config = Config(os.path.join(app_dir(), 'config.json'))
    if not os.path.exists(config.path):
        config.save()                             # 第一次运行：生成一份默认的 config.json，方便以后自己改
    root = tk.Tk()
    if start_hidden:
        root.withdraw()
    App(root, config, start_hidden=start_hidden)
    root.mainloop()
    return 0


def run():
    """真正的入口：没有控制台窗口（pythonw）时，把没预料到的错误写进 error.log 并弹窗告知。"""
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        path = os.path.join(app_dir(), 'error.log')
        shown = path
        try:
            with open(path, 'a', encoding='utf-8') as f:
                f.write(traceback.format_exc() + '\n')
        except OSError:
            shown = None
        message = '战地5 存档管理器遇到错误，已经退出。'
        if shown:
            message += '\n\n详情见：\n' + shown
        ctypes.windll.user32.MessageBoxW(None, message, '战地5 存档管理器', 0x10)      # MB_ICONERROR
        sys.exit(1)
