"""程序用到的 Win32 API 封装（ctypes）。全部只用标准库，不需要安装任何第三方包。"""
import ctypes
import ctypes.wintypes as wt
import os

user32 = ctypes.WinDLL('user32', use_last_error=True)
kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
shell32 = ctypes.WinDLL('shell32', use_last_error=True)
shcore = ctypes.WinDLL('shcore', use_last_error=True)


def _proto(func, restype, *argtypes):
    """声明一个 API 的原型。64 位下句柄不声明类型会被截断成 int，所以必须写清楚。"""
    func.restype = restype
    func.argtypes = argtypes
    return func


_proto(shcore.SetProcessDpiAwareness, ctypes.c_long, ctypes.c_int)
_proto(user32.GetDpiForSystem, wt.UINT)
_proto(user32.GetAsyncKeyState, ctypes.c_short, ctypes.c_int)
_proto(user32.GetForegroundWindow, wt.HWND)
_proto(user32.GetWindowThreadProcessId, wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
_proto(user32.GetParent, wt.HWND, wt.HWND)
_proto(user32.SetForegroundWindow, wt.BOOL, wt.HWND)
_proto(user32.RegisterWindowMessageW, wt.UINT, wt.LPCWSTR)
_proto(user32.PostMessageW, wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_proto(kernel32.CloseHandle, wt.BOOL, wt.HANDLE)
_proto(kernel32.CreateMutexW, wt.HANDLE, wt.LPVOID, wt.BOOL, wt.LPCWSTR)
_proto(kernel32.GetModuleHandleW, wt.HMODULE, wt.LPCWSTR)
_proto(shell32.SHGetFolderPathW, ctypes.c_long, wt.HWND, ctypes.c_int, wt.HANDLE, wt.DWORD, wt.LPWSTR)


def module_handle():
    """本进程的模块句柄，创建窗口时要用。"""
    return kernel32.GetModuleHandleW(None)


def enable_dpi_awareness():
    """按真实 DPI 渲染（本机 125% 缩放），否则窗口会发糊。必须在创建任何窗口之前调用。"""
    shcore.SetProcessDpiAwareness(1)        # DPI_AWARENESS_SYSTEM_AWARE；之前已经设置过也不影响


def system_dpi():
    """系统 DPI，96 表示 100% 缩放。"""
    return user32.GetDpiForSystem()


def is_key_down(vk):
    """某个虚拟键此刻是否被按着。"""
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def foreground_pid():
    """前台窗口所属进程的 PID，取不到时返回 0。"""
    pid = wt.DWORD()
    hwnd = user32.GetForegroundWindow()
    if hwnd and user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return pid.value
    return 0


def parent_window(hwnd):
    """某个窗口的上一级窗口。Tk 控件的上一级就是带标题栏的顶层窗口。"""
    return user32.GetParent(hwnd)


def set_foreground_window(hwnd):
    """把窗口提到前台。成功返回 True；系统不允许时返回 False。"""
    return bool(user32.SetForegroundWindow(hwnd))


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD), ('th32ProcessID', wt.DWORD),
                ('th32DefaultHeapID', ctypes.c_void_p), ('th32ModuleID', wt.DWORD), ('cntThreads', wt.DWORD),
                ('th32ParentProcessID', wt.DWORD), ('pcPriClassBase', ctypes.c_long), ('dwFlags', wt.DWORD),
                ('szExeFile', ctypes.c_wchar * 260)]


_proto(kernel32.CreateToolhelp32Snapshot, wt.HANDLE, wt.DWORD, wt.DWORD)
_proto(kernel32.Process32FirstW, wt.BOOL, wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_proto(kernel32.Process32NextW, wt.BOOL, wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))


def find_process_ids(exe_name):
    """名为 exe_name（不区分大小写）的进程的 PID 列表。

    用的是系统进程快照，只看进程名，不会去打开或读取游戏进程本身。
    """
    pids = []
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)      # TH32CS_SNAPPROCESS
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            if entry.szExeFile.lower() == exe_name.lower():
                pids.append(entry.th32ProcessID)
            more = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return pids


def documents_dir():
    """当前用户的「文档」目录（可能被重定向到了 D 盘）。"""
    buf = ctypes.create_unicode_buffer(wt.MAX_PATH)
    if shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:      # CSIDL_PERSONAL
        return buf.value
    return os.path.expanduser('~\\Documents')


# ---- 删除到回收站 ----

_FO_DELETE = 3
_FOF_SILENT = 0x4
_FOF_NOCONFIRMATION = 0x10
_FOF_ALLOWUNDO = 0x40
_FOF_NOERRORUI = 0x400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [('hwnd', wt.HWND), ('wFunc', wt.UINT), ('pFrom', wt.LPWSTR), ('pTo', wt.LPWSTR),
                ('fFlags', wt.WORD), ('fAnyOperationsAborted', wt.BOOL), ('hNameMappings', wt.LPVOID),
                ('lpszProgressTitle', wt.LPWSTR)]


_proto(shell32.SHFileOperationW, ctypes.c_int, ctypes.POINTER(_SHFILEOPSTRUCTW))


def move_to_recycle_bin(path):
    """把文件移到回收站（回收站不可用时会被直接删除）。失败时抛 OSError。"""
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = _FO_DELETE
    op.pFrom = os.path.abspath(path) + '\0\0'       # 这个结构要求路径以两个 \0 结尾
    op.fFlags = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI
    code = shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0:
        raise OSError('删除失败，SHFileOperation 返回 0x%X' % (code & 0xFFFFFFFF))
    if op.fAnyOperationsAborted:
        raise OSError('删除操作被中止')


# ---- 单实例 ----

class SingleInstance:
    """保证同一时间只运行一个实例。

    后启动的实例发现 already_exists 为 True 时，调用 signal_existing() 让先运行的实例
    把主窗口显示出来，然后自己退出——这样用户再次双击程序就能找回收进托盘的窗口。
    """
    SHOW_MESSAGE = 'BFV5SaveTool.ShowWindow'        # RegisterWindowMessage 用的名字
    HWND_BROADCAST = 0xFFFF

    def __init__(self, name='Local\\BFV5SaveTool.SingleInstance'):
        self._mutex = kernel32.CreateMutexW(None, False, name)
        self.already_exists = ctypes.get_last_error() == 183      # ERROR_ALREADY_EXISTS

    def signal_existing(self):
        """广播一条只有本程序认识的消息，通知已运行的实例显示主窗口。"""
        message = user32.RegisterWindowMessageW(self.SHOW_MESSAGE)
        return bool(message) and bool(user32.PostMessageW(self.HWND_BROADCAST, message, 0, 0))
