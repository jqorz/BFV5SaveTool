"""配置读写与存档备份/恢复的核心逻辑。不依赖界面，可以单独测试。"""
import json
import os
import re
import time
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime

from . import win32

APP_NAME = 'BFV5SaveTool'
BACKUP_RE = re.compile(r'^bfv5_save_(\d{8}_\d{6})(?:_(\d+))?_(hotkey|manual|auto)\.zip$')
META_NAME = 'bfv5savetool_meta.json'      # 打包在 zip 里的元数据
NOTES_NAME = 'notes.json'                 # 各份备份的备注，放在备份目录
READ_RETRIES = 20                         # 游戏正在写存档时的重试次数
TRIGGER_NAMES = {'hotkey': '快捷键', 'manual': '手动', 'auto': '恢复前'}

DEFAULT_CONFIG = {
    'save_dir': '',               # 留空 = 「文档\Battlefield V\settings」
    'backup_dir': '',             # 留空 = 程序目录下的 backups
    'game_exe': 'bfv.exe',
    'hotkey': 'f9',
    'skip_unchanged': True,       # 存档内容和现有某份备份完全相同时，不再重复备份
    'sound': True,                # 备份后播放提示音
    'toast': True,                # 游戏内显示浮动提示
}


def app_dir():
    """程序所在目录（本文件的上一级目录）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def format_size(num):
    """1234 → '1.2 KB'。"""
    num = float(num)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if num < 1024 or unit == 'GB':
            return '%d %s' % (num, unit) if unit == 'B' else '%.1f %s' % (num, unit)
        num /= 1024.0


class Config:
    """程序配置，保存在程序目录下的 config.json。文件里缺的项自动用默认值补齐。"""

    def __init__(self, path):
        self.path = path
        self.data = dict(DEFAULT_CONFIG)
        try:
            with open(path, encoding='utf-8') as f:
                loaded = json.load(f)
        except (OSError, ValueError):
            loaded = {}               # 首次运行，或者文件损坏：直接用默认值
        if isinstance(loaded, dict):
            self.data.update({k: v for k, v in loaded.items() if k in DEFAULT_CONFIG})

    def get(self, key):
        return self.data[key]

    def set(self, key, value):
        self.data[key] = value
        self.save()

    @property
    def save_dir(self):
        if self.data['save_dir']:
            return self.data['save_dir']
        return os.path.join(win32.documents_dir(), 'Battlefield V', 'settings')

    @property
    def backup_dir(self):
        return self.data['backup_dir'] or os.path.join(app_dir(), 'backups')

    def save(self):
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


@dataclass
class BackupInfo:
    """一份备份（一个 zip 文件）的信息。"""
    path: str
    time: datetime       # 备份时间
    trigger: str         # hotkey / manual / auto
    size: int            # zip 文件大小（字节）
    seq: int = 0         # 同一秒内的第几份（通常为 0）

    @property
    def name(self):
        return os.path.basename(self.path)

    @property
    def trigger_name(self):
        return TRIGGER_NAMES.get(self.trigger, self.trigger)

    def meta(self):
        """备份里记录的元数据，读不到时返回 {}。"""
        return read_meta(self.path)


def _info_from_name(backup_dir, name):
    """根据文件名生成 BackupInfo；不是本程序的备份文件时返回 None。"""
    match = BACKUP_RE.match(name)
    if not match:
        return None
    stamp, seq, trigger = match.groups()
    try:
        return BackupInfo(path=os.path.join(backup_dir, name),
                          time=datetime.strptime(stamp, '%Y%m%d_%H%M%S'),
                          trigger=trigger, size=0, seq=int(seq or 0))
    except ValueError:                 # 日期不合法，例如月份是 13
        return None


def _load_meta(zf):
    """从已打开的备份 zip 里读元数据，没有或损坏时返回 {}。"""
    try:
        meta = json.loads(zf.read(META_NAME).decode('utf-8'))
    except (ValueError, KeyError, zipfile.BadZipFile, zlib.error):
        return {}
    return meta if isinstance(meta, dict) else {}


def read_meta(path):
    """读取备份 zip 里的元数据。文件损坏、不是备份文件时返回 {}。"""
    try:
        with zipfile.ZipFile(path) as zf:
            return _load_meta(zf)
    except (OSError, ValueError, zipfile.BadZipFile, zlib.error):
        return {}


def _fingerprint_from_meta(meta):
    """把元数据里的 files 转成能和 scan_save() 直接比较的指纹，没有时返回 None。"""
    files = meta.get('files')
    if not isinstance(files, list):
        return None
    try:
        return [(str(name), int(size), int(mtime)) for name, size, mtime in files]
    except (TypeError, ValueError):
        return None


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


class BackupManager:
    """负责备份的创建、列出、恢复、删除。"""

    def __init__(self, config, delete_file=os.remove):
        self.config = config
        self.delete_file = delete_file       # 默认直接删除；界面上传入「移到回收站」

    # ---- 列表 ----

    def list_backups(self):
        """列出全部备份，新的排在前面。备份目录里的其他文件会被忽略。"""
        try:
            names = os.listdir(self.config.backup_dir)
        except OSError:
            return []
        infos = []
        for name in names:
            info = _info_from_name(self.config.backup_dir, name)
            if info is None:
                continue
            try:
                info.size = os.stat(info.path).st_size
            except OSError:
                continue
            infos.append(info)
        infos.sort(key=lambda info: (info.time, info.seq), reverse=True)
        return infos

    def backup_names(self):
        """备份目录里所有备份的文件名（已排序），用来快速判断目录有没有被外部改动。"""
        try:
            names = os.listdir(self.config.backup_dir)
        except OSError:
            return []
        return sorted(name for name in names if BACKUP_RE.match(name))

    def fingerprint_of(self, info):
        """某份备份对应的存档指纹，读不到时返回 None。"""
        return _fingerprint_from_meta(info.meta())

    def find_matching_backup(self, fingerprint):
        """存档内容和哪份备份完全一样（有多份时取最新的），都不一样或没有备份时返回 None。"""
        for info in self.list_backups():
            if self.fingerprint_of(info) == fingerprint:
                return info
        return None

    def clean_temp_files(self):
        """清掉上次运行中途留下的半成品文件（*.part）。"""
        try:
            names = os.listdir(self.config.backup_dir)
        except OSError:
            return
        for name in names:
            if name.endswith('.part'):
                _remove_quietly(os.path.join(self.config.backup_dir, name))

    def load_notes(self):
        """读取备注表 {备份文件名: 备注}。"""
        try:
            with open(os.path.join(self.config.backup_dir, NOTES_NAME), encoding='utf-8') as f:
                notes = json.load(f)
        except (OSError, ValueError):
            return {}
        return notes if isinstance(notes, dict) else {}

    def save_notes(self, notes):
        os.makedirs(self.config.backup_dir, exist_ok=True)
        with open(os.path.join(self.config.backup_dir, NOTES_NAME), 'w', encoding='utf-8') as f:
            json.dump(notes, f, ensure_ascii=False, indent=2)

    # ---- 读取存档 ----

    def scan_save(self):
        """存档目录的「指纹」：[(相对路径, 大小, 修改时间), ...]。指纹相同就认为存档内容没变。"""
        fingerprint = []
        for dirpath, dirnames, filenames in os.walk(self.config.save_dir):
            dirnames.sort()
            for name in sorted(filenames):
                path = os.path.join(dirpath, name)
                stat = os.stat(path)
                arcname = os.path.relpath(path, self.config.save_dir).replace('\\', '/')
                fingerprint.append((arcname, stat.st_size, stat.st_mtime_ns))
        return fingerprint

    def _read_save_files(self):
        """读出整个存档目录，返回 ([(zip 内路径, 文件内容)], 指纹)。

        指纹取的是每个文件「读取之前」的状态：这样如果游戏在读取过程中写了这个文件，
        指纹就和磁盘上的实际状态对不上，调用方会重读。
        """
        files, fingerprint = [], []
        for dirpath, dirnames, filenames in os.walk(self.config.save_dir):
            dirnames.sort()
            for name in sorted(filenames):
                path = os.path.join(dirpath, name)
                arcname = os.path.relpath(path, self.config.save_dir).replace('\\', '/')
                before = os.stat(path)
                with open(path, 'rb') as f:
                    data = f.read()
                fingerprint.append((arcname, before.st_size, before.st_mtime_ns))
                files.append((arcname, data))
        return files, fingerprint

    # ---- 备份 ----

    def create_backup(self, trigger, force=False):
        """把存档目录打包成一份新备份。

        :param trigger: 'hotkey'（快捷键）/ 'manual'（手动）/ 'auto'（恢复前自动做的安全备份）
        :param force: 为 True 时即使存档和现有备份一样也照常备份
        :return: (BackupInfo, False)；存档内容和现有某份备份完全一样而跳过时返回 (None, True)
        """
        save_dir = self.config.save_dir
        if not os.path.isdir(save_dir):
            raise FileNotFoundError('存档目录不存在：%s' % save_dir)
        os.makedirs(self.config.backup_dir, exist_ok=True)

        for _ in range(READ_RETRIES):
            files, fingerprint = self._read_save_files()
            if fingerprint == self.scan_save():      # 读的过程中没有文件被改写
                break
            time.sleep(0.05)
        else:
            raise IOError('存档文件一直在变化（游戏正在写入），请稍后再试')
        if not files:
            raise FileNotFoundError('存档目录是空的：%s' % save_dir)

        # 和现有任何一份备份内容一样就不重复备份（例如刚恢复过旧存档的时候）
        if not force and self.config.get('skip_unchanged') and self.find_matching_backup(fingerprint):
            return None, True

        now = datetime.now().replace(microsecond=0)     # 和文件名里的时间（精确到秒）保持一致
        path = self._unused_path(trigger, now)
        meta = {
            'app': APP_NAME,
            'version': 1,
            'time': now.strftime('%Y-%m-%d %H:%M:%S'),
            'trigger': trigger,
            'save_dir': os.path.abspath(save_dir),
            'files': [list(entry) for entry in fingerprint],
        }
        tmp = path + '.part'
        try:
            with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as zf:
                for arcname, data in files:
                    zf.writestr(arcname, data)
                zf.writestr(META_NAME, json.dumps(meta, ensure_ascii=False))
            os.replace(tmp, path)                    # 写完才改成正式文件名，不会留下损坏的备份
        except BaseException:
            _remove_quietly(tmp)
            raise
        info = _info_from_name(self.config.backup_dir, os.path.basename(path))     # 时间、序号以文件名为准
        info.size = os.path.getsize(path)
        return info, False

    def _unused_path(self, trigger, now):
        """生成一个新的备份文件路径。

        文件名里的时间只精确到秒。同一秒内的第二份起，在时间后面加序号（_1、_2……），
        这样按「时间 + 序号」排序就是真实的先后顺序，不管这几份备份是哪种来源。
        """
        stamp = now.strftime('%Y%m%d_%H%M%S')
        try:
            names = os.listdir(self.config.backup_dir)
        except OSError:
            names = []
        seq = 0
        for name in names:
            match = BACKUP_RE.match(name)
            if match and match.group(1) == stamp:
                seq = max(seq, int(match.group(2) or 0) + 1)
        return os.path.join(self.config.backup_dir, 'bfv5_save_%s%s_%s.zip'
                            % (stamp, '' if seq == 0 else '_%d' % seq, trigger))

    # ---- 恢复 ----

    def restore_backup(self, path):
        """用一份备份覆盖存档目录，返回写入的文件数。

        只覆盖备份里有的文件，不删存档目录里的其他文件。调用方必须先确认游戏已经退出。
        先把所有内容读进内存并校验，确认整份备份完好后才开始写盘。
        """
        save_dir = self.config.save_dir
        contents = []
        try:
            with zipfile.ZipFile(path) as zf:
                # 先把所有内容读进内存并校验 CRC，确认整份备份完好、没有路径穿越之后才开始写盘
                for info in zf.infolist():
                    if info.filename == META_NAME or info.is_dir():
                        continue
                    target = self._restore_target(info.filename)
                    if target is None:
                        raise ValueError('备份内容异常，已中止恢复：%s' % info.filename)
                    contents.append((info.filename, target, zf.read(info)))
                mtimes = {name: mtime for name, _, mtime in _load_meta(zf).get('files', [])}
        except (zipfile.BadZipFile, zlib.error, EOFError) as e:
            raise zipfile.BadZipFile('备份文件已损坏，没有写入任何文件：%s（%s）' % (os.path.basename(path), e))

        os.makedirs(save_dir, exist_ok=True)
        for name, target, contents_of_file in contents:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            tmp = target + '.bfv5tmp'
            with open(tmp, 'wb') as f:
                f.write(contents_of_file)
            os.replace(tmp, target)
            if name in mtimes:                       # 还原原来的修改时间
                os.utime(target, ns=(mtimes[name], mtimes[name]))
        return len(contents)

    def _restore_target(self, member):
        """zip 成员名 → 存档目录下的目标路径；有路径穿越嫌疑（..、绝对路径等）时返回 None。"""
        parts = member.replace('\\', '/').split('/')
        if any(part in ('', '.', '..') or ':' in part for part in parts):
            return None
        return os.path.join(self.config.save_dir, *parts)

    # ---- 删除 ----

    def delete_backup(self, path):
        self.delete_file(path)
