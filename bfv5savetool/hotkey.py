"""全局快捷键监听：后台线程轮询按键状态，战地5窗口在前台时触发备份。

为什么用 GetAsyncKeyState 轮询，而不是全局键盘钩子或 RegisterHotKey：
- 不装钩子、不往任何进程里注入东西；
- 不抢占按键——别的程序照常能收到 F9，只有游戏窗口在前台时本程序才会响应。
"""
import threading
import time

from . import win32

MODIFIERS = {'ctrl': 0x11, 'alt': 0x12, 'shift': 0x10, 'win': 0x5B}
MODIFIER_ORDER = ['ctrl', 'alt', 'shift']       # 界面上修饰键的排列顺序，也是配置里的书写顺序
MAIN_KEYS = ['f%d' % i for i in range(1, 13)]    # 界面下拉框里能选的主键


def key_to_vk(name):
    """键名 → 虚拟键码，不认识返回 None。支持 f1~f24、a~z、0~9。"""
    name = str(name).lower()
    if not name:
        return None
    if name[0] == 'f' and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x70 + int(name[1:]) - 1
    if len(name) == 1 and name.isascii() and (name.isalpha() or name.isdigit()):
        return ord(name.upper())
    return None


def parse_hotkey(text):
    """'ctrl+shift+f9' → [0x11, 0x10, 0x78]，最后一个是大键。写法不合法时抛 ValueError。"""
    parts = [part.strip().lower() for part in str(text or '').split('+') if part.strip()]
    if not parts:
        raise ValueError('快捷键不能为空')
    for part in parts[:-1]:
        if part not in MODIFIERS:
            raise ValueError('不认识的修饰键：%s' % part)
    if parts[-1] in MODIFIERS or key_to_vk(parts[-1]) is None:
        raise ValueError('不认识的按键：%s' % parts[-1])
    return [MODIFIERS[part] for part in parts[:-1]] + [key_to_vk(parts[-1])]


def hotkey_display(text):
    """'ctrl+shift+f9' → 'Ctrl + Shift + F9'，用在界面上。"""
    return ' + '.join(part.strip().capitalize() for part in str(text).split('+') if part.strip())


class HotkeyListener(threading.Thread):
    """后台线程：检测快捷键「按下」的那一刻，并且此时游戏窗口在前台，就调用 on_trigger()。

    on_trigger 会在本线程里被调用，必须是线程安全的（通常只是往队列里放一条消息）。
    """
    POLL_INTERVAL = 0.015          # 轮询间隔（秒）。Windows 的等待精度约为 15ms，再短没有意义
    GAME_SCAN_INTERVAL = 2.0       # 重新扫描游戏进程的间隔（秒）

    def __init__(self, config, on_trigger):
        super().__init__(daemon=True, name='hotkey-listener')
        self.config = config
        self.on_trigger = on_trigger
        self._stop_event = threading.Event()
        self._game_pids = set()
        self._next_game_scan = 0.0
        self._hotkey_cache = (None, [])

    def run(self):
        was_down = False
        while not self._stop_event.wait(self.POLL_INTERVAL):
            now = time.monotonic()
            if now >= self._next_game_scan:
                self._scan_game(now)
            keys = self._hotkey_keys()
            if not keys:
                was_down = False
                continue
            down = win32.is_key_down(keys[-1])
            # 只在「由松开变为按下」时触发，按住不放不会连发
            if down and not was_down and all(win32.is_key_down(key) for key in keys[:-1]):
                if self.game_in_foreground():
                    self.on_trigger()
            was_down = down

    def stop(self):
        self._stop_event.set()

    @property
    def game_running(self):
        """游戏是否在运行（线程安全）。"""
        return bool(self._game_pids)

    def game_in_foreground(self):
        """游戏窗口是否在前台。"""
        return win32.foreground_pid() in self._game_pids

    def _scan_game(self, now):
        self._next_game_scan = now + self.GAME_SCAN_INTERVAL
        try:
            self._game_pids = set(win32.find_process_ids(self.config.get('game_exe')))
        except OSError:
            self._game_pids = set()

    def _hotkey_keys(self):
        """当前配置的快捷键对应的键码列表；配置写错时返回 []（等于暂停监听）。"""
        text = self.config.get('hotkey')
        cached_text, cached_keys = self._hotkey_cache
        if text != cached_text:
            try:
                cached_keys = parse_hotkey(text)
            except ValueError:
                cached_keys = []
            self._hotkey_cache = (text, cached_keys)
        return cached_keys
