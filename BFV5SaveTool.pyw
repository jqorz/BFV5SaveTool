"""战地5 存档管理器。双击本文件即可启动（.pyw 不会弹出黑色控制台窗口）。

想在启动后直接收进托盘：给本文件建一个快捷方式，在目标后面加上  --tray
"""


def load_app():
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # 双击运行时也能找到 bfv5savetool 包
    from bfv5savetool.app import run
    return run


if __name__ == '__main__':
    try:
        entry = load_app()
    except BaseException:
        import ctypes
        import traceback
        ctypes.windll.user32.MessageBoxW(None, '程序启动失败：\n\n' + traceback.format_exc()[-900:],
                                         '战地5 存档管理器', 0x10)
    else:
        entry()
