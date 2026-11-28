"""后台反馈：托盘图标、游戏内浮动提示、提示音。

托盘图标和浮动提示都是原生 Win32 窗口，由同一个后台线程的消息循环驱动，不经过 Tk：
- 托盘窗口本身不可见，只用来接收托盘图标的点击和右键菜单消息；
- 浮动提示带 WS_EX_NOACTIVATE + WS_EX_TRANSPARENT：显示时不会抢走游戏焦点，鼠标也能点穿。
"""
import ctypes
import ctypes.wintypes as wt
import threading
import uuid
import winsound

from . import icon, win32

user32 = win32.user32
kernel32 = win32.kernel32
shell32 = win32.shell32
gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
dwmapi = ctypes.WinDLL('dwmapi', use_last_error=True)
_proto = win32._proto

# ---- 常量 ----
WM_NULL, WM_DESTROY, WM_PAINT, WM_ERASEBKGND = 0x0, 0x2, 0xF, 0x14
WM_SETCURSOR, WM_MOUSEACTIVATE, WM_TIMER = 0x20, 0x21, 0x113
WM_CONTEXTMENU, WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_RBUTTONUP = 0x7B, 0x202, 0x203, 0x205
MA_NOACTIVATE = 3
WM_APP = 0x8000

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0x0, 0x1, 0x2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO, NIF_GUID, NIF_SHOWTIP = 0x1, 0x2, 0x4, 0x10, 0x20, 0x80
NIIF_INFO, NIIF_RESPECT_QUIET_TIME = 0x1, 0x80

WS_POPUP = 0x80000000
WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_TOPMOST = 0x20, 0x80, 0x8
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
LWA_ALPHA = 0x2
SW_HIDE = 0x0
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x10, 0x40
HWND_TOPMOST = -1

DT_NOPREFIX, DT_SINGLELINE, DT_CALCRECT, DT_VCENTER, DT_END_ELLIPSIS = 0x800, 0x20, 0x400, 0x4, 0x8000
TRANSPARENT_BK, DEFAULT_CHARSET, ANTIALIASED_QUALITY, FW_SEMIBOLD = 1, 1, 4, 600
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x2, 0x80, 0x100
DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND = 33, 2

TRAY_CLASS = 'BFV5SaveToolTrayWindow'
TOAST_CLASS = 'BFV5SaveToolToastWindow'
TOAST_FONT = 'Microsoft YaHei UI'
TRAY_ICON_SIZE = 32
TRAY_ID = 1
TOAST_TIMER = 1
TOAST_STEP_MS = 30                  # 浮动提示动画的步长
TOAST_FADE_IN, TOAST_FADE_OUT = 5, 10       # 淡入/淡出各用几步
TRAY_GUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'BFV5SaveTool.TrayIcon')     # 固定不变，Windows 才能记住用户的托盘图标设置
TOAST_COLORS = {'ok': (70, 190, 120), 'unchanged': (120, 150, 200), 'error': (230, 80, 80)}

# 本线程内部用的消息：别的线程通过 PostMessage 把请求转过来
WM_TRAY = WM_APP + 1                # 托盘图标回调（系统发来的）
WM_BALLOON = WM_APP + 2
WM_TOOLTIP = WM_APP + 3
WM_TOAST_SHOW = WM_APP + 4
WM_SHUTDOWN = WM_APP + 5

# 提示音（频率 Hz，时长 ms）。直接发频率而不是用系统音效，这样不受 Windows「声音方案」的影响。
SOUNDS = {
    'ok': ((1046, 70), (1568, 120)),
    'unchanged': ((740, 90),),
    'error': ((392, 110), (311, 160)),
}


def play_sound(kind):
    """播放提示音。kind 为 ok / unchanged / error。winsound.Beep 会阻塞到响完，别在界面线程里调用。"""
    for frequency, duration in SOUNDS[kind]:
        winsound.Beep(frequency, duration)


# ---- 结构体 ----

class _GUID(ctypes.Structure):
    _fields_ = [('Data1', wt.DWORD), ('Data2', wt.WORD), ('Data3', wt.WORD), ('Data4', ctypes.c_ubyte * 8)]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [('cbSize', wt.UINT), ('hWnd', wt.HWND), ('uID', wt.UINT), ('uFlags', wt.UINT),
                ('uCallbackMessage', wt.UINT), ('hIcon', wt.HICON), ('szTip', ctypes.c_wchar * 128),
                ('dwState', wt.DWORD), ('dwStateMask', wt.DWORD), ('szInfo', ctypes.c_wchar * 256),
                ('uVersion', wt.UINT), ('szInfoTitle', ctypes.c_wchar * 64), ('dwInfoFlags', wt.DWORD),
                ('guidItem', _GUID), ('hBalloonIcon', wt.HICON)]


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [('style', wt.UINT), ('lpfnWndProc', ctypes.c_void_p), ('cbClsExtra', ctypes.c_int),
                ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON),
                ('hCursor', wt.HANDLE), ('hbrBackground', wt.HANDLE), ('lpszMenuName', wt.LPCWSTR),
                ('lpszClassName', wt.LPCWSTR)]


class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [('hdc', wt.HDC), ('fErase', wt.BOOL), ('rcPaint', wt.RECT), ('fRestore', wt.BOOL),
                ('fIncUpdate', wt.BOOL), ('rgbReserved', ctypes.c_ubyte * 32)]


class _POINT(ctypes.Structure):
    _fields_ = [('x', wt.LONG), ('y', wt.LONG)]


LRESULT = ctypes.c_ssize_t          # ctypes.wintypes 里没有这个类型
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

# ---- API 原型 ----
_proto(kernel32.GetModuleHandleW, wt.HMODULE, wt.LPCWSTR)
_proto(user32.DefWindowProcW, LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_proto(user32.RegisterClassW, wt.ATOM, ctypes.POINTER(_WNDCLASSW))
_proto(user32.CreateWindowExW, wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
       ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
_proto(user32.DestroyWindow, wt.BOOL, wt.HWND)
_proto(user32.GetMessageW, wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_proto(user32.TranslateMessage, wt.BOOL, ctypes.POINTER(wt.MSG))
_proto(user32.DispatchMessageW, LRESULT, ctypes.POINTER(wt.MSG))
_proto(user32.PostQuitMessage, None, ctypes.c_int)
_proto(user32.LoadCursorW, wt.HANDLE, wt.HINSTANCE, wt.LPCWSTR)
_proto(user32.SetTimer, ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p)
_proto(user32.KillTimer, wt.BOOL, wt.HWND, ctypes.c_size_t)
_proto(user32.ShowWindow, wt.BOOL, wt.HWND, ctypes.c_int)
_proto(user32.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
_proto(user32.GetClientRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_proto(user32.InvalidateRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL)
_proto(user32.UpdateWindow, wt.BOOL, wt.HWND)
_proto(user32.GetDC, wt.HDC, wt.HWND)
_proto(user32.ReleaseDC, ctypes.c_int, wt.HWND, wt.HDC)
_proto(user32.GetSystemMetrics, ctypes.c_int, ctypes.c_int)
_proto(user32.SetLayeredWindowAttributes, wt.BOOL, wt.HWND, wt.COLORREF, ctypes.c_ubyte, wt.DWORD)
_proto(user32.GetCursorPos, wt.BOOL, ctypes.POINTER(_POINT))
_proto(user32.TrackPopupMenu, wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND,
       ctypes.POINTER(wt.RECT))
_proto(user32.SetWindowRgn, ctypes.c_int, wt.HWND, wt.HANDLE, wt.BOOL)
_proto(user32.DrawTextW, ctypes.c_int, wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT)
_proto(shell32.Shell_NotifyIconW, wt.BOOL, wt.DWORD, ctypes.POINTER(_NOTIFYICONDATAW))
_proto(gdi32.CreateSolidBrush, wt.HANDLE, wt.COLORREF)
_proto(gdi32.CreateFontW, wt.HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD,
       wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR)
_proto(user32.CreatePopupMenu, wt.HMENU)
_proto(user32.AppendMenuW, wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR)
_proto(user32.DestroyMenu, wt.BOOL, wt.HMENU)
_proto(user32.BeginPaint, wt.HDC, wt.HWND, ctypes.POINTER(_PAINTSTRUCT))
_proto(user32.EndPaint, wt.BOOL, wt.HWND, ctypes.POINTER(_PAINTSTRUCT))
_proto(user32.FillRect, ctypes.c_int, wt.HDC, ctypes.POINTER(wt.RECT), wt.HANDLE)
_proto(gdi32.SelectObject, wt.HANDLE, wt.HDC, wt.HANDLE)
_proto(gdi32.SetTextColor, wt.COLORREF, wt.HDC, wt.COLORREF)
_proto(gdi32.SetBkMode, ctypes.c_int, wt.HDC, ctypes.c_int)
_proto(gdi32.DeleteObject, wt.BOOL, wt.HANDLE)
_proto(gdi32.CreateRoundRectRgn, wt.HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
       ctypes.c_int)
_proto(dwmapi.DwmSetWindowAttribute, ctypes.c_long, wt.HWND, wt.DWORD, wt.LPVOID, wt.DWORD)


def _rgb(r, g, b):
    return r | (g << 8) | (b << 16)


_owners = {}                         # hwnd → NativeNotifier，窗口过程据此把消息分发给对应实例
_classes_registered = False


def _tray_proc(hwnd, msg, wparam, lparam):
    owner = _owners.get(hwnd)
    if owner is None:
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
    try:
        return owner._handle_tray(hwnd, msg, wparam, lparam)
    except Exception as e:           # 窗口过程里不能让异常冒出去，记下来显示在状态栏
        owner.error = '%s: %s' % (type(e).__name__, e)
        return 0


def _toast_proc(hwnd, msg, wparam, lparam):
    owner = _owners.get(hwnd)
    if owner is None:
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
    try:
        return owner._handle_toast(hwnd, msg, wparam, lparam)
    except Exception as e:
        owner.error = '%s: %s' % (type(e).__name__, e)
        return 0


_TRAY_PROC = WNDPROC(_tray_proc)
_TOAST_PROC = WNDPROC(_toast_proc)


class NativeNotifier(threading.Thread):
    """托盘图标 + 游戏内浮动提示，都在本线程里创建和驱动。

    on_show / on_backup / on_exit 会在本线程里被调用，必须线程安全（通常只往队列里放消息）。
    show_toast() / balloon() / set_tooltip() / stop() 可以从任何线程调用。
    ready 是一个 Event：窗口创建完（或创建失败）后被置位，之后才能用上面这些方法。
    error 在出错时被设成错误说明，正常情况下是 None。
    """

    TOAST_HOLD_SECONDS = 2.4         # 浮动提示停留时间

    def __init__(self, tooltip, on_show, on_backup, on_exit):
        super().__init__(daemon=True, name='native-notifier')
        self.tooltip = tooltip[:127]
        self.on_show = on_show
        self.on_backup = on_backup
        self.on_exit = on_exit
        self.ready = threading.Event()
        self.error = None
        self._tray_hwnd = None
        self._toast_hwnd = None
        self._hicon = None
        self._font = None
        self._tray_added = False            # 托盘图标是否已经成功登记到系统
        self._use_guid = True
        self._toast_pending = ('ok', '')
        self._toast_kind = 'ok'
        self._toast_text = ''
        self._toast_step = 0
        self._pending_tooltip = None
        self._pending_balloon = None

    # ---- 对外接口（任意线程） ----

    @property
    def tray_ok(self):
        return self._tray_added

    def set_tooltip(self, text):
        """修改鼠标停在托盘图标上时显示的文字。"""
        self.ready.wait(3)
        self._pending_tooltip = text[:127]
        self._post(WM_TOOLTIP)

    def balloon(self, title, text):
        """弹一条托盘通知（Windows 11 上显示为系统通知）。"""
        self.ready.wait(3)
        self._pending_balloon = (title, text)
        self._post(WM_BALLOON)

    def show_toast(self, kind, text):
        """在屏幕右上角显示一条浮动提示。kind 为 ok / unchanged / error。"""
        self._toast_pending = (kind, text)
        if self._toast_hwnd:
            user32.PostMessageW(self._toast_hwnd, WM_TOAST_SHOW, 0, 0)

    def stop(self, timeout=3):
        """移除托盘图标并结束线程。"""
        if not self.is_alive():
            return
        self.ready.wait(1)
        self._post(WM_SHUTDOWN)
        self.join(timeout)

    def _post(self, message):
        if self._tray_hwnd:
            user32.PostMessageW(self._tray_hwnd, message, 0, 0)

    # ---- 线程主体 ----

    def run(self):
        try:
            self._create_windows()
            self._add_tray_icon()                   # 失败也不退出：其余功能照常，资源管理器重启后会再试
        except Exception as e:
            self.error = '%s: %s' % (type(e).__name__, e)
            self._destroy_windows()
        finally:
            self.ready.set()                        # 窗口和托盘图标都就绪了，别的线程才能开始发请求
        if self._tray_hwnd is None:
            return
        msg = wt.MSG()
        while True:
            result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)     # 收到 WM_QUIT 返回 0
            if result == 0 or result == -1:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self._destroy_windows()

    def _create_windows(self):
        global _classes_registered
        hinstance = win32.module_handle()
        if not _classes_registered:
            for name, proc in ((TRAY_CLASS, _TRAY_PROC), (TOAST_CLASS, _TOAST_PROC)):
                wc = _WNDCLASSW()
                wc.lpfnWndProc = ctypes.cast(proc, ctypes.c_void_p)
                wc.hInstance = hinstance
                wc.hCursor = user32.LoadCursorW(None, ctypes.c_wchar_p(32512))     # IDC_ARROW
                wc.lpszClassName = name
                if not user32.RegisterClassW(ctypes.byref(wc)):
                    raise OSError(ctypes.get_last_error(), '注册窗口类失败：%s' % name)
            _classes_registered = True

        # 托盘窗口：不可见，只用来收消息。不能建成 message-only 窗口，否则收不到另一个实例的广播。
        self._tray_hwnd = user32.CreateWindowExW(0, TRAY_CLASS, 'BFV5SaveTool', 0, 0, 0, 0, 0,
                                                 None, None, hinstance, None)
        if not self._tray_hwnd:
            raise OSError(ctypes.get_last_error(), '创建托盘窗口失败')
        _owners[self._tray_hwnd] = self
        self._show_message = user32.RegisterWindowMessageW(win32.SingleInstance.SHOW_MESSAGE)
        self._taskbar_created = user32.RegisterWindowMessageW('TaskbarCreated')

        # 浮动提示窗口：常驻但不显示，用到时再 ShowWindow
        exstyle = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
        self._toast_hwnd = user32.CreateWindowExW(exstyle, TOAST_CLASS, '', WS_POPUP, 0, 0, 10, 10,
                                                  None, None, hinstance, None)
        if not self._toast_hwnd:
            raise OSError(ctypes.get_last_error(), '创建浮动提示窗口失败')
        _owners[self._toast_hwnd] = self
        self._font = gdi32.CreateFontW(-(13 * win32.system_dpi() + 36) // 72, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0,
                                       DEFAULT_CHARSET, 0, 0, ANTIALIASED_QUALITY, 0, TOAST_FONT)

        self._hicon = icon.create_hicon(TRAY_ICON_SIZE)

    def _destroy_windows(self):
        if self._tray_added:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._tray_data('')))
        self._tray_added = False
        if self._tray_hwnd:
            _owners.pop(self._tray_hwnd, None)
        if self._toast_hwnd:
            _owners.pop(self._toast_hwnd, None)
            user32.DestroyWindow(self._toast_hwnd)
        if self._hicon:
            icon.destroy_hicon(self._hicon)
        if self._font:
            gdi32.DeleteObject(self._font)
        self._tray_hwnd = self._toast_hwnd = self._hicon = self._font = None

    # ---- 托盘图标 ----

    def _tray_data(self, tip):
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(nid)
        nid.hWnd = self._tray_hwnd
        nid.uID = TRAY_ID
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP
        if self._use_guid:
            nid.uFlags |= NIF_GUID
            uid = TRAY_GUID
            nid.guidItem = _GUID(uid.time_low, uid.time_mid, uid.time_hi_version,
                                 (ctypes.c_ubyte * 8).from_buffer_copy(uid.bytes[8:]))
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._hicon
        nid.szTip = tip
        return nid

    def _add_tray_icon(self):
        """向系统登记托盘图标。

        失败不算致命（比如刚开机时资源管理器还没起来）：只记下错误、其余功能照常，
        等收到 TaskbarCreated（资源管理器启动/重启）时再试一次。
        """
        if not self._hicon:
            return
        try:
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._tray_data(self.tooltip))):
                # 个别系统不接受 GUID 方式的托盘图标，退回到传统的 hWnd + uID
                self._use_guid = False
                if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._tray_data(self.tooltip))):
                    raise OSError(ctypes.get_last_error(), '无法创建托盘图标')
        except Exception as e:
            self._tray_added = False
            self.error = '%s: %s' % (type(e).__name__, e)
        else:
            self._tray_added = True
            self.error = None

    def _popup_menu(self, hwnd):
        pos = _POINT()
        user32.GetCursorPos(ctypes.byref(pos))
        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, MF_STRING, 1, '显示主窗口')
        user32.AppendMenuW(menu, MF_STRING, 2, '立即备份')
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 3, '退出')
        user32.SetForegroundWindow(hwnd)            # 必须的，否则菜单点别处不会消失
        command = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
                                        pos.x, pos.y, 0, hwnd, None)
        user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)
        if command == 1:
            self.on_show()
        elif command == 2:
            self.on_backup()
        elif command == 3:
            self.on_exit()

    def _handle_tray(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            event = lparam & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self.on_show()
            elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._popup_menu(hwnd)
            return 0
        if msg == self._show_message:               # 另一个实例发来的广播：显示主窗口
            self.on_show()
            return 0
        if msg == self._taskbar_created:            # 资源管理器重启过，托盘图标要重新添加
            self._add_tray_icon()
            return 0
        if msg == WM_TOOLTIP:
            self.tooltip = self._pending_tooltip
            nid = self._tray_data(self.tooltip)
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
            return 0
        if msg == WM_BALLOON:
            nid = self._tray_data(self.tooltip)
            nid.uFlags |= NIF_INFO
            nid.szInfoTitle, nid.szInfo = self._pending_balloon
            nid.dwInfoFlags = NIIF_INFO | NIIF_RESPECT_QUIET_TIME
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
            return 0
        if msg == WM_SHUTDOWN:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            if self._tray_added:                   # 要趁窗口还没销毁时删图标，否则托盘里会留下一个“幽灵”
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._tray_data('')))
                self._tray_added = False
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---- 浮动提示 ----

    def _handle_toast(self, hwnd, msg, wparam, lparam):
        if msg == WM_TOAST_SHOW:
            self._toast_start(hwnd)
            return 0
        if msg == WM_TIMER:
            return self._toast_tick(hwnd)
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_PAINT:
            self._toast_paint(hwnd)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _toast_start(self, hwnd):
        self._toast_kind, self._toast_text = self._toast_pending
        scale = win32.system_dpi() / 96.0
        self._toast_scale = scale
        hdc = user32.GetDC(hwnd)
        old = gdi32.SelectObject(hdc, self._font)
        rc = wt.RECT()
        user32.DrawTextW(hdc, self._toast_text, -1, ctypes.byref(rc), DT_CALCRECT | DT_SINGLELINE | DT_NOPREFIX)
        gdi32.SelectObject(hdc, old)
        user32.ReleaseDC(hwnd, hdc)

        side = int(6 * scale)                       # 左侧的色条
        width = min(side + rc.right + int(34 * scale), int(560 * scale))     # 过长的文字（例如错误信息）截断显示
        height = max(rc.bottom, int(18 * scale)) + int(24 * scale)
        radius = int(10 * scale)
        margin = int(20 * scale)
        x = user32.GetSystemMetrics(0) - width - margin
        user32.SetWindowRgn(hwnd, gdi32.CreateRoundRectRgn(0, 0, width + 1, height + 1, radius, radius), True)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, margin, width, height, SWP_NOACTIVATE | SWP_SHOWWINDOW)
        self._toast_step = 0
        user32.SetTimer(hwnd, TOAST_TIMER, TOAST_STEP_MS, None)
        user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        user32.InvalidateRect(hwnd, None, True)
        user32.UpdateWindow(hwnd)

    def _toast_tick(self, hwnd):
        """淡入 → 停留 → 淡出 → 隐藏，每 TOAST_STEP_MS 走一步。"""
        self._toast_step += 1
        hold = int(self.TOAST_HOLD_SECONDS * 1000 / TOAST_STEP_MS)
        step = self._toast_step
        if step <= TOAST_FADE_IN:
            alpha = 255 * step // TOAST_FADE_IN
        elif step <= TOAST_FADE_IN + hold:
            alpha = 255
        elif step <= TOAST_FADE_IN + hold + TOAST_FADE_OUT:
            alpha = 255 * (TOAST_FADE_IN + hold + TOAST_FADE_OUT - step) // TOAST_FADE_OUT
        else:
            user32.KillTimer(hwnd, TOAST_TIMER)
            user32.ShowWindow(hwnd, SW_HIDE)
            return 0
        user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)
        return 0

    def _toast_paint(self, hwnd):
        scale = self._toast_scale
        ps = _PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        rc = wt.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        background = gdi32.CreateSolidBrush(_rgb(24, 27, 33))
        accent = gdi32.CreateSolidBrush(_rgb(*TOAST_COLORS.get(self._toast_kind, TOAST_COLORS['ok'])))
        user32.FillRect(hdc, ctypes.byref(rc), background)
        bar = wt.RECT(0, 0, int(6 * scale), rc.bottom)
        user32.FillRect(hdc, ctypes.byref(bar), accent)

        rc.left = bar.right + int(16 * scale)
        rc.right -= int(16 * scale)
        old = gdi32.SelectObject(hdc, self._font)
        gdi32.SetBkMode(hdc, TRANSPARENT_BK)
        gdi32.SetTextColor(hdc, _rgb(255, 255, 255))
        user32.DrawTextW(hdc, self._toast_text, -1, ctypes.byref(rc), DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS
                         | DT_NOPREFIX)
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(background)
        gdi32.DeleteObject(accent)
        user32.EndPaint(hwnd, ctypes.byref(ps))
