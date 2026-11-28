"""Tkinter 界面：主窗口。"""
import os
import queue
import threading
import time
import tkinter as tk
import tkinter.ttk as ttk
from tkinter import messagebox, simpledialog

from . import icon, notify, win32
from .core import TRIGGER_NAMES, BackupManager, format_size
from .hotkey import MAIN_KEYS, MODIFIER_ORDER, HotkeyListener, hotkey_display

FONT_FAMILY = 'Microsoft YaHei UI'


class App:
    """主窗口。

    约定：所有 Tk 调用只发生在主线程。快捷键线程、托盘线程、备份线程都只往 self.events 里放消息，
    由主线程每 100ms 取出来处理。
    """

    def __init__(self, root, config, start_hidden=False):
        self.root = root
        self.config = config
        self.manager = BackupManager(config, delete_file=win32.move_to_recycle_bin)
        self.events = queue.Queue()
        self._backup_lock = threading.Lock()      # 同一时间只做一个备份或恢复
        self._notes = self.manager.load_notes()   # {备份文件名: 备注}
        self._backups = []
        self._match_cache = {}                    # 存档指纹 → 与之内容相同的备份（见 _matching_backup）
        self._cached_names = None
        self._reported_native_error = None
        self._closing = False
        self._hidden_hint_shown = False
        self._pending_after = {}                  # callback 名 → 还没执行的 root.after 的编号，退出时统一取消
        self._scale = win32.system_dpi() / 96.0

        self.manager.clean_temp_files()
        self._build_ui()

        self.hotkey = HotkeyListener(config, lambda: self.request_backup('hotkey'))
        self.hotkey.start()
        self.native = notify.NativeNotifier(
            tooltip=self._tooltip_text(),
            on_show=lambda: self.events.put(('show',)),
            on_backup=lambda: self.request_backup('manual'),
            on_exit=lambda: self.events.put(('exit',)))
        self.native.start()

        root.protocol('WM_DELETE_WINDOW', self.hide_window)
        self._reload_backups()
        self._refresh_save_info()
        self._refresh_status()
        self._log('存档目录：%s' % config.save_dir)
        self._log('战地5窗口在前台时按 %s 即可备份。关闭本窗口后程序留在托盘继续监听。'
                  % hotkey_display(config.get('hotkey')))
        if start_hidden:
            self._hidden_hint_shown = True
            self.native.balloon('战地5 存档管理器',
                                '正在后台运行：游戏里按 %s 备份存档。' % hotkey_display(config.get('hotkey')))
        self._schedule(100, self._poll_events)
        self._schedule(1000, self._tick)

    def _schedule(self, milliseconds, callback):
        """安排 callback 过 milliseconds 毫秒后执行。

        周期性的回调靠它一轮一轮地排下一次；同一个 callback 只会保留最新的一次安排。
        """
        previous = self._pending_after.get(callback.__name__)
        if previous is not None:
            self.root.after_cancel(previous)
        self._pending_after[callback.__name__] = self.root.after(milliseconds, callback)

    # ---- 界面搭建 ----

    def px(self, value):
        """把 100% 缩放下的像素值换算成当前 DPI 下的像素值。"""
        return int(round(value * self._scale))

    def _tooltip_text(self):
        return '战地5 存档管理器：游戏里按 %s 备份' % hotkey_display(self.config.get('hotkey'))

    def _build_ui(self):
        root = self.root
        px = self.px
        root.title('战地5 存档管理器')
        root.minsize(px(700), px(540))
        self._images = icon.tk_images(root)       # 必须保存引用，否则图片会被回收
        root.iconphoto(True, *self._images)

        style = ttk.Style(root)
        style.configure('Treeview', rowheight=px(25))
        style.configure('Treeview.Heading', font=(FONT_FAMILY, 9, 'bold'))
        style.configure('Hint.TLabel', foreground='#6b7280')
        style.configure('Ok.TLabel', foreground='#15803d')
        style.configure('Warn.TLabel', foreground='#b45309', font=(FONT_FAMILY, 9, 'bold'))
        style.configure('Status.TLabel', foreground='#374151')

        outer = ttk.Frame(root, padding=px(14))
        outer.pack(fill='both', expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)           # 备份列表随窗口拉伸
        self._build_save_box(outer).grid(row=0, column=0, sticky='ew', pady=(0, px(10)))
        self._build_hotkey_box(outer).grid(row=1, column=0, sticky='ew', pady=(0, px(10)))
        self._build_backup_box(outer).grid(row=2, column=0, sticky='nsew', pady=(0, px(10)))
        self._build_log_box(outer).grid(row=3, column=0, sticky='ew')
        self._build_status_bar(outer).grid(row=4, column=0, sticky='ew', pady=(px(10), 0))

    def _build_save_box(self, parent):
        px = self.px
        box = ttk.LabelFrame(parent, text=' 存档 ', padding=(px(12), px(8)))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text='存档目录').grid(row=0, column=0, sticky='w', padx=(0, px(10)), pady=px(2))
        self._save_dir_var = tk.StringVar(value=self.config.save_dir)      # 变量必须留引用，否则会被回收成空
        ttk.Entry(box, state='readonly', textvariable=self._save_dir_var).grid(row=0, column=1, sticky='ew')
        ttk.Button(box, text='打开目录', command=lambda: self._open_path(self.config.save_dir)).grid(
            row=0, column=2, padx=(px(8), 0))
        ttk.Label(box, text='当前状态').grid(row=1, column=0, sticky='w', padx=(0, px(10)), pady=px(2))
        self._save_info_var = tk.StringVar(value='读取中…')
        ttk.Label(box, textvariable=self._save_info_var).grid(row=1, column=1, sticky='w')
        ttk.Button(box, text='刷新', command=self._refresh_save_info).grid(row=1, column=2, padx=(px(8), 0))
        self._pending_label = ttk.Label(box, style='Hint.TLabel')
        self._pending_label.grid(row=2, column=0, columnspan=3, sticky='w', pady=(px(4), 0))
        return box

    def _build_hotkey_box(self, parent):
        px = self.px
        box = ttk.LabelFrame(parent, text=' 快捷键与提示 ', padding=(px(12), px(8)))
        box.columnconfigure(5, weight=1)
        ttk.Label(box, text='快捷键').grid(row=0, column=0, sticky='w', padx=(0, px(10)))
        self._mod_vars = {}
        column = 1
        for mod in MODIFIER_ORDER:
            var = tk.BooleanVar(value=False)
            ttk.Checkbutton(box, text=mod.capitalize(), variable=var, command=self._on_hotkey_changed).grid(
                row=0, column=column, padx=(0, px(12)))
            self._mod_vars[mod] = var
            column += 1
        self._key_var = tk.StringVar(value='F9')
        key_box = ttk.Combobox(box, textvariable=self._key_var, values=[key.upper() for key in MAIN_KEYS],
                               state='readonly', width=6)
        key_box.grid(row=0, column=column, padx=(0, px(14)))
        key_box.bind('<<ComboboxSelected>>', lambda event: self._on_hotkey_changed())
        column += 1
        ttk.Label(box, text='仅在战地5窗口位于前台时生效；关闭主窗口后程序留在托盘继续监听。',
                  style='Hint.TLabel').grid(row=0, column=column, sticky='w')
        self._load_hotkey_widgets()

        def switch(text, key, column, columnspan):
            """一个“开关”复选框：点一下就把新状态写进配置。"""
            variable = tk.BooleanVar(value=bool(self.config.get(key)))
            button = ttk.Checkbutton(box, text=text, variable=variable,
                                     command=lambda: self.config.set(key, variable.get()))
            button.grid(row=1, column=column, columnspan=columnspan, sticky='w', pady=(px(8), 0))
            return button

        self._sound_check = switch('备份后播放提示音', 'sound', 1, 2)
        self._toast_check = switch('游戏内显示浮动提示', 'toast', 3, 2)
        self._skip_check = switch('存档没有变化时不重复备份', 'skip_unchanged', 5, 2)
        return box

    def _build_backup_box(self, parent):
        px = self.px
        box = ttk.LabelFrame(parent, text=' 备份 ', padding=(px(12), px(8)))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(1, weight=1)             # 列表随窗口拉伸

        bar = ttk.Frame(box)
        bar.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, px(8)))
        ttk.Button(bar, text='立即备份', command=lambda: self.request_backup('manual')).pack(side='left')
        self._restore_btn = ttk.Button(bar, text='恢复所选', command=self.restore_selected, state='disabled')
        self._delete_btn = ttk.Button(bar, text='删除', command=self.delete_selected, state='disabled')
        self._note_btn = ttk.Button(bar, text='修改备注', command=self.edit_note, state='disabled')
        for button in (self._restore_btn, self._delete_btn, self._note_btn):
            button.pack(side='left', padx=(px(8), 0))
        ttk.Button(bar, text='打开备份目录',
                   command=lambda: self._open_path(self.config.backup_dir)).pack(side='left', padx=(px(24), 0))
        self._count_var = tk.StringVar()
        ttk.Label(bar, textvariable=self._count_var, style='Hint.TLabel').pack(side='right')

        columns = ('time', 'trigger', 'size', 'note')
        self.tree = ttk.Treeview(box, columns=columns, show='headings', selectmode='browse')
        for name, text, width, anchor, stretch in (('time', '备份时间', 170, 'w', False),
                                                   ('trigger', '来源', 80, 'center', False),
                                                   ('size', '大小', 100, 'w', False),       # 左对齐，免得和备注贴在一起
                                                   ('note', '备注', 300, 'w', True)):
            self.tree.heading(name, text=text)
            self.tree.column(name, width=self.px(width), minwidth=self.px(60), anchor=anchor, stretch=stretch)
        self.tree.grid(row=1, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(box, orient='vertical', command=self.tree.yview)
        scrollbar.grid(row=1, column=1, sticky='ns')
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind('<<TreeviewSelect>>', lambda event: self._update_detail())
        self.tree.bind('<Double-1>', lambda event: self.edit_note())

        self._detail_var = tk.StringVar()
        ttk.Label(box, textvariable=self._detail_var, style='Hint.TLabel').grid(
            row=2, column=0, columnspan=2, sticky='w', pady=(px(6), 0))
        self._update_detail()
        return box

    def _build_log_box(self, parent):
        px = self.px
        box = ttk.LabelFrame(parent, text=' 日志 ', padding=(px(12), px(8)))
        self._log_widget = tk.Text(box, height=6, wrap='word', state='disabled', relief='flat',
                                   highlightthickness=1, highlightbackground='#d1d5db', padx=px(6), pady=px(4))
        self._log_widget.tag_configure('error', foreground='#b91c1c')
        self._log_widget.tag_configure('ok', foreground='#15803d')
        self._log_widget.tag_configure('muted', foreground='#6b7280')
        self._log_widget.pack(fill='both', expand=True)
        return box

    def _build_status_bar(self, parent):
        bar = ttk.Frame(parent)
        self._hotkey_status_var = tk.StringVar()
        ttk.Label(bar, textvariable=self._hotkey_status_var, style='Status.TLabel').pack(side='left')
        self._game_status_var = tk.StringVar()
        self._game_status_label = ttk.Label(bar, textvariable=self._game_status_var, style='Status.TLabel')
        self._game_status_label.pack(side='left', padx=(self.px(20), 0))
        self._tray_status_var = tk.StringVar()
        ttk.Label(bar, textvariable=self._tray_status_var, style='Hint.TLabel').pack(side='right')
        return bar

    # ---- 日志 ----

    def _log(self, text, tag=None):
        """写一行日志。只能从主线程调用。"""
        widget = self._log_widget
        widget.configure(state='normal')
        widget.insert('end', time.strftime('%H:%M:%S') + '  ' + text + '\n', tag or ())
        widget.see('end')
        widget.configure(state='disabled')

    # ---- 后台消息 ----

    def _poll_events(self):
        try:
            while True:
                self._handle_event(self.events.get_nowait())
        except queue.Empty:
            pass
        if not self._closing:
            self._schedule(100, self._poll_events)

    def _tick(self):
        """每秒刷新一次：存档状态、游戏是否在运行、备份目录有没有被外部改动。"""
        self._refresh_save_info()
        self._refresh_status()
        if self.manager.backup_names() != [info.name for info in self._backups]:
            self._reload_backups()
        if not self._closing:
            self._schedule(1000, self._tick)

    def _handle_event(self, event):
        kind = event[0]
        if kind == 'log':
            self._log(event[1], event[2] if len(event) > 2 else None)
        elif kind == 'backup-done':
            _, trigger, info = event
            if info is None:
                self._log('%s备份：存档和已有的某份备份完全一样，没有新变化，已跳过。' % TRIGGER_NAMES[trigger],
                          'muted')
            else:
                self._log('%s备份完成：%s（%s）' % (TRIGGER_NAMES[trigger], info.name, format_size(info.size)), 'ok')
            self._reload_backups()
            self._refresh_save_info()
        elif kind == 'backup-failed':
            self._log('%s备份失败：%s' % (TRIGGER_NAMES[event[1]], event[2]), 'error')
        elif kind == 'restore-done':
            _, info, safety, count = event
            self._log('已恢复 %s（%d 个文件）。恢复前的存档已另存为 %s' % (info.name, count, safety.name), 'ok')
            self._reload_backups()
            self._refresh_save_info()
            messagebox.showinfo('恢复完成', '已恢复：%s\n\n恢复前的存档已自动备份为：\n%s' % (info.name, safety.name),
                                parent=self.root)
        elif kind == 'restore-failed':
            self._log('恢复失败：%s' % event[2], 'error')
            messagebox.showerror('恢复失败', event[2], parent=self.root)
        elif kind == 'show':
            self.show_window()
        elif kind == 'exit':
            self.quit()

    # ---- 窗口的显示、隐藏、退出 ----

    def hide_window(self):
        """点关闭按钮：不退出，收进托盘。"""
        self.root.withdraw()
        if not self._hidden_hint_shown:
            self._hidden_hint_shown = True
            self.native.balloon('战地5 存档管理器',
                                '程序仍在后台运行：游戏里按 %s 备份。\n右键托盘图标可以退出。'
                                % hotkey_display(self.config.get('hotkey')))

    def show_window(self):
        root = self.root
        root.deiconify()
        hwnd = win32.parent_window(root.winfo_id())
        # 从托盘/广播唤出窗口时系统不一定允许抢前台，退而求其次先置顶一小会儿，保证用户能看到
        if not hwnd or not win32.set_foreground_window(hwnd):
            root.attributes('-topmost', True)
            root.after(400, lambda: root.attributes('-topmost', False))

    def quit(self):
        """彻底退出：停掉后台线程、移除托盘图标。"""
        if self._closing:
            return
        self._closing = True
        for after_id in self._pending_after.values():
            self.root.after_cancel(after_id)
        self._pending_after = {}
        self.hotkey.stop()
        self.native.stop()
        self.root.destroy()

    # ---- 备份 ----

    def request_backup(self, trigger):
        """线程安全：请求做一次备份。上一个备份还没完成时忽略本次请求。"""
        if not self._backup_lock.acquire(blocking=False):
            self.events.put(('log', '上一个备份还没完成，本次请求已忽略。', 'muted'))
            return
        threading.Thread(target=self._backup_worker, args=(trigger,), daemon=True, name='backup').start()

    def _backup_worker(self, trigger):
        try:
            info, skipped = self.manager.create_backup(trigger)
        except Exception as e:
            self._feedback(trigger, 'error', '备份失败：%s' % e)
            self.events.put(('backup-failed', trigger, '%s: %s' % (type(e).__name__, e)))
        else:
            if skipped:
                self._feedback(trigger, 'unchanged', '存档没有新变化  %s' % time.strftime('%H:%M:%S'))
            else:
                self._feedback(trigger, 'ok', '已备份  %s' % info.time.strftime('%H:%M:%S'))
            self.events.put(('backup-done', trigger, None if skipped else info))
        finally:
            self._backup_lock.release()

    def _feedback(self, trigger, kind, text):
        """给玩家的即时反馈。在备份线程里调用（提示音会阻塞一小会儿）。"""
        if trigger == 'auto':
            return
        if trigger == 'hotkey' and self.config.get('toast'):
            self.native.show_toast(kind, text)
        if self.config.get('sound'):
            notify.play_sound(kind)

    def _reload_backups(self):
        self._backups = self.manager.list_backups()
        tree = self.tree
        selected = tree.selection()[0] if tree.selection() else None
        tree.delete(*tree.get_children())
        for info in self._backups:
            tree.insert('', 'end', iid=info.name, values=(info.time.strftime('%Y-%m-%d %H:%M:%S'), info.trigger_name,
                                                          format_size(info.size), self._notes.get(info.name, '')))
        if selected in tree.get_children():
            tree.selection_set(selected)
        self._count_var.set('共 %d 份' % len(self._backups))
        self._update_detail()

    def _selected(self):
        """当前选中的备份，没有选中时返回 None。"""
        selected = self.tree.selection()
        for info in self._backups:
            if selected and info.name == selected[0]:
                return info
        return None

    def _update_detail(self):
        info = self._selected()
        state = 'normal' if info else 'disabled'
        for button in (self._restore_btn, self._delete_btn, self._note_btn):
            button.configure(state=state)
        if info is None:
            self._detail_var.set('在游戏里按 %s 备份，或者点「立即备份」。' % hotkey_display(self.config.get('hotkey')))
            return
        try:
            sizes = [entry[1] for entry in info.meta()['files']]
        except (TypeError, KeyError, IndexError):
            sizes = []
        self._detail_var.set('%s　·　%d 个文件，解压后 %s' % (info.path, len(sizes), format_size(sum(sizes))))

    def _refresh_save_info(self):
        try:
            fingerprint = self.manager.scan_save()
        except OSError as e:
            self._save_info_var.set('读取失败：%s' % (e.strerror or e))
            self._pending_label.configure(text='', style='Hint.TLabel')
            return
        if not fingerprint:
            self._save_info_var.set('存档目录是空的，或者不存在')
            self._pending_label.configure(text='', style='Hint.TLabel')
            return
        total = sum(size for _, size, _ in fingerprint)
        last_write = max(mtime for _, _, mtime in fingerprint)
        self._save_info_var.set('%d 个文件，共 %s，游戏最后写入 %s' % (
            len(fingerprint), format_size(total), time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last_write / 1e9))))
        hotkey = hotkey_display(self.config.get('hotkey'))
        if not self._backups:
            text, style = '还没有备份。在游戏里按 %s，或者点「立即备份」。' % hotkey, 'Warn.TLabel'
        elif self._matching_backup(fingerprint) is not None:
            text, style = '存档和 %s 的那份备份完全一致。' % self._matching_backup(fingerprint).time.strftime('%H:%M:%S'), \
                'Hint.TLabel'
        else:
            text, style = '当前存档还没有备份过，按 %s 可以把现在的进度备份下来。' % hotkey, 'Warn.TLabel'
        self._pending_label.configure(text=text, style=style)

    def _matching_backup(self, fingerprint):
        """当前存档和哪份备份的内容完全一样，没有则返回 None。

        这个判断要逐个打开备份文件，所以按存档状态缓存结果，备份列表有增删时才清空。
        """
        names = self.manager.backup_names()
        if names != self._cached_names:
            self._cached_names = names
            self._match_cache = {}
        key = tuple(fingerprint)
        if key not in self._match_cache:
            self._match_cache[key] = self.manager.find_matching_backup(fingerprint)
        return self._match_cache[key]

    def _refresh_status(self):
        running = self.hotkey.game_running
        self._game_status_var.set('战地5：运行中' if running else '战地5：未运行')
        self._game_status_label.configure(style='Ok.TLabel' if running else 'Status.TLabel')
        self._tray_status_var.set('托盘图标：正常' if self.native.tray_ok else '托盘图标：不可用')
        self._hotkey_status_var.set('快捷键 %s：监听中' % hotkey_display(self.config.get('hotkey')))
        if self.native.error != self._reported_native_error:      # 后台窗口出过错：写进日志，只写一次
            self._reported_native_error = self.native.error
            if self.native.error:
                self._log('托盘/提示窗口出错：%s（游戏里按快捷键备份不受影响）' % self.native.error, 'error')

    # ---- 快捷键设置 ----

    def _load_hotkey_widgets(self):
        parts = str(self.config.get('hotkey')).lower().split('+')
        for mod, var in self._mod_vars.items():
            var.set(mod in parts)
        key = parts[-1].strip().upper()
        self._key_var.set(key or 'F9')

    def _on_hotkey_changed(self):
        parts = [mod for mod in MODIFIER_ORDER if self._mod_vars[mod].get()]
        parts.append(self._key_var.get().lower())
        self.config.set('hotkey', '+'.join(parts))
        self.native.set_tooltip(self._tooltip_text())
        self._refresh_status()

    # ---- 恢复 / 删除 / 备注 ----

    def restore_selected(self):
        info = self._selected()
        if info is None:
            return
        if self.hotkey.game_running:
            messagebox.showwarning('战地5正在运行', '恢复存档前请先完全退出战地5，否则恢复的存档会被游戏覆盖。',
                                   parent=self.root)
            return
        text = ('将用这份备份覆盖当前存档：\n\n%s　%s\n\n恢复前会先把当前存档自动备份一份，随时可以恢复回来。'
                % (info.time.strftime('%Y-%m-%d %H:%M:%S'), self._notes.get(info.name, '')))
        if not messagebox.askyesno('恢复存档', text, parent=self.root):
            return
        if not self._backup_lock.acquire(blocking=False):
            self._log('上一个备份还没完成，现在不能恢复。', 'muted')
            return
        threading.Thread(target=self._restore_worker, args=(info,), daemon=True, name='restore').start()

    def _restore_worker(self, info):
        try:
            safety, _ = self.manager.create_backup('auto', force=True)
            count = self.manager.restore_backup(info.path)
        except Exception as e:
            self.events.put(('restore-failed', info, '%s: %s' % (type(e).__name__, e)))
        else:
            self.events.put(('restore-done', info, safety, count))
        finally:
            self._backup_lock.release()

    def delete_selected(self):
        info = self._selected()
        if info is None:
            return
        if not messagebox.askyesno('删除备份', '确定删除这份备份吗？文件会移到回收站。\n\n%s' % info.name,
                                   parent=self.root):
            return
        try:
            self.manager.delete_backup(info.path)
            self._notes.pop(info.name, None)
            self.manager.save_notes(self._notes)
        except OSError as e:
            self._log('删除失败：%s' % e, 'error')
            messagebox.showerror('删除失败', str(e), parent=self.root)
            return
        self._log('已删除备份：%s' % info.name)
        self._reload_backups()

    def edit_note(self):
        info = self._selected()
        if info is None:
            return
        note = simpledialog.askstring('修改备注', '给这份备份写一句说明（留空表示清除备注）：',
                                      initialvalue=self._notes.get(info.name, ''), parent=self.root)
        if note is None:
            return
        note = note.strip()
        if note:
            self._notes[info.name] = note
        else:
            self._notes.pop(info.name, None)
        self.manager.save_notes(self._notes)
        self.tree.set(info.name, 'note', note)

    # ---- 其他 ----

    def _open_path(self, path):
        try:
            os.startfile(path)
        except OSError as e:
            self._log('无法打开 %s：%s' % (path, e), 'error')
