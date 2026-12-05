"""核心逻辑的单元测试：备份/恢复/去重/备注/配置/快捷键监听。

运行方法（在程序目录下）：
    python -m unittest discover -s tests -v

全部使用临时目录里的假存档，不会碰真实的战地5存档，也不需要真的按键。
"""
import json
import os
import struct
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bfv5savetool import core, hotkey  # noqa: E402

BASE_TIME = 1_700_000_000_000_000_000          # ns
VK_CTRL, VK_F9, VK_F10 = 0x11, 0x78, 0x79


def wait_until(condition, timeout=2.0):
    """等到 condition() 为 True，超时返回 False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return False


def read_file(path):
    with open(path, 'rb') as f:
        return f.read()


class TempDirs(unittest.TestCase):
    """准备一个临时存档目录和备份目录，里面的文件仿照真实存档的命名。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.save_dir = os.path.join(self.root, 'settings')
        self.backup_dir = os.path.join(self.root, 'backups')
        os.makedirs(self.save_dir)
        self.write_save('PROFSAVE', b'FBCHUNKS' + bytes(200_000), BASE_TIME)
        self.write_save('PROFSAVE_tmp', b'FBCHUNKS' + bytes(200_000) + b'tmp', BASE_TIME + 10 ** 9)
        self.write_save('PROFSAVE_profile', b'GstAudio.Volume 0.5\n', BASE_TIME + 2 * 10 ** 9)
        self.config = core.Config(os.path.join(self.root, 'config.json'))
        self.config.data.update({'save_dir': self.save_dir, 'backup_dir': self.backup_dir, 'skip_unchanged': True})
        self.manager = core.BackupManager(self.config)

    def write_save(self, name, data, mtime):
        """写一个存档文件，并指定修改时间（纳秒）。"""
        path = os.path.join(self.save_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)
        os.utime(path, ns=(mtime, mtime))

    def backup_contents(self, info):
        with zipfile.ZipFile(info.path) as zf:
            return {name: zf.read(name) for name in zf.namelist() if name != core.META_NAME}


class BackupTests(TempDirs):
    def test_backup_is_a_zip_of_the_whole_save_dir(self):
        info, skipped = self.manager.create_backup('hotkey')
        self.assertFalse(skipped)
        self.assertEqual(info.trigger, 'hotkey')
        self.assertRegex(info.name, r'^bfv5_save_\d{8}_\d{6}_hotkey\.zip$')
        contents = self.backup_contents(info)
        self.assertEqual(sorted(contents), ['PROFSAVE', 'PROFSAVE_profile', 'PROFSAVE_tmp'])
        self.assertEqual(contents['PROFSAVE_profile'], b'GstAudio.Volume 0.5\n')
        self.assertTrue(contents['PROFSAVE_tmp'].endswith(b'tmp'))

    def test_backup_is_compressed(self):
        info, _ = self.manager.create_backup('manual')
        raw_size = sum(os.path.getsize(os.path.join(self.save_dir, n)) for n in os.listdir(self.save_dir))
        self.assertLess(info.size, raw_size // 10)
        self.assertEqual(info.size, os.path.getsize(info.path))

    def test_meta_records_fingerprint_and_source(self):
        info, _ = self.manager.create_backup('hotkey')
        meta = info.meta()
        self.assertEqual(meta['trigger'], 'hotkey')
        self.assertEqual(os.path.normcase(os.path.normpath(meta['save_dir'])),
                         os.path.normcase(os.path.normpath(self.save_dir)))
        self.assertEqual(core._fingerprint_from_meta(meta), self.manager.scan_save())
        self.assertEqual(self.manager.find_matching_backup(self.manager.scan_save()).path, info.path)

    def test_skips_when_save_matches_an_older_backup(self):
        """恢复旧存档之后：存档内容和某份旧备份完全一样，这时不应该再产生一份重复备份。"""
        first, _ = self.manager.create_backup('hotkey')
        self.write_save('PROFSAVE_tmp', b'checkpoint 2', BASE_TIME + 5 * 10 ** 9)
        self.manager.create_backup('hotkey')
        self.manager.restore_backup(first.path)                  # 回到第一份备份时的状态
        info, skipped = self.manager.create_backup('hotkey')
        self.assertIsNone(info)
        self.assertTrue(skipped)
        self.assertEqual(len(self.manager.list_backups()), 2)
        match = self.manager.find_matching_backup(self.manager.scan_save())
        self.assertEqual(match.name, first.name)
        self.write_save('PROFSAVE_tmp', b'checkpoint 3', BASE_TIME + 6 * 10 ** 9)
        self.assertIsNone(self.manager.find_matching_backup(self.manager.scan_save()))
        self.config.data['backup_dir'] = os.path.join(self.root, 'no-backups-yet')
        self.assertIsNone(self.manager.find_matching_backup(self.manager.scan_save()))   # 一份备份都没有

    def test_list_backups_newest_first_and_ignores_other_files(self):
        first, _ = self.manager.create_backup('hotkey')
        self.write_save('PROFSAVE_tmp', b'checkpoint 2', BASE_TIME + 5 * 10 ** 9)
        second, _ = self.manager.create_backup('manual')
        for name in ('notes.json', 'whatever.zip', first.name + '.part'):
            with open(os.path.join(self.backup_dir, name), 'w') as f:
                f.write('x')
        listed = self.manager.list_backups()
        self.assertEqual([info.name for info in listed], [second.name, first.name])
        self.assertEqual(listed[0].size, os.path.getsize(second.path))
        self.assertEqual(listed[0].trigger_name, '手动')
        self.assertEqual(listed[1].trigger_name, '快捷键')
        self.assertEqual(self.manager.backup_names(), sorted([first.name, second.name]))

    def test_skips_when_save_unchanged(self):
        self.manager.create_backup('hotkey')
        info, skipped = self.manager.create_backup('hotkey')
        self.assertIsNone(info)
        self.assertTrue(skipped)
        self.assertEqual(len(self.manager.list_backups()), 1)

    def test_force_creates_backup_even_when_unchanged(self):
        self.manager.create_backup('hotkey')
        info, skipped = self.manager.create_backup('auto', force=True)
        self.assertIsNotNone(info)
        self.assertFalse(skipped)
        self.assertEqual(info.trigger_name, '自动')
        self.assertEqual(len(self.manager.list_backups()), 2)

    def test_skip_can_be_turned_off(self):
        self.manager.create_backup('hotkey')
        self.config.set('skip_unchanged', False)
        info, skipped = self.manager.create_backup('hotkey')
        self.assertIsNotNone(info)
        self.assertFalse(skipped)

    def test_new_backup_after_save_content_changes(self):
        self.manager.create_backup('hotkey')
        self.write_save('PROFSAVE_tmp', b'FBCHUNKS' + bytes(200_000) + b'NEW', BASE_TIME + 99 * 10 ** 9)
        info, skipped = self.manager.create_backup('hotkey')
        self.assertFalse(skipped)
        self.assertEqual(self.backup_contents(info)['PROFSAVE_tmp'][-3:], b'NEW')

    def test_new_backup_after_file_added_or_removed(self):
        first, _ = self.manager.create_backup('hotkey')
        self.write_save('PROFSAVE_backup_profile', b'more', BASE_TIME + 3 * 10 ** 9)
        info, skipped = self.manager.create_backup('hotkey')
        self.assertFalse(skipped)
        self.assertIn('PROFSAVE_backup_profile', self.backup_contents(info))
        os.remove(os.path.join(self.save_dir, 'PROFSAVE_backup_profile'))
        info, skipped = self.manager.create_backup('hotkey')
        self.assertTrue(skipped)                       # 文件删掉后存档又和第一份备份一模一样，不再重复备份
        self.assertEqual(len(self.manager.list_backups()), 2)
        self.write_save('PROFSAVE_backup_profile', b'more v2', BASE_TIME + 4 * 10 ** 9)
        info, skipped = self.manager.create_backup('hotkey')
        self.assertFalse(skipped)
        self.assertEqual(self.backup_contents(info)['PROFSAVE_backup_profile'], b'more v2')

    def test_nested_folders_are_backed_up(self):
        self.write_save(os.path.join('sub', 'inner.bin'), b'nested', BASE_TIME + 4 * 10 ** 9)
        info, _ = self.manager.create_backup('manual')
        self.assertEqual(self.backup_contents(info)['sub/inner.bin'], b'nested')

    def test_rereads_when_game_writes_during_backup(self):
        original = self.manager._read_save_files
        calls = []

        def read_then_game_writes():
            files, fingerprint = original()
            calls.append(1)
            if len(calls) == 1:                       # 第一次读完之后，游戏改写了存档
                self.write_save('PROFSAVE_tmp', b'written by game', BASE_TIME + 7 * 10 ** 9)
            return files, fingerprint

        self.manager._read_save_files = read_then_game_writes
        info, _ = self.manager.create_backup('hotkey')
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.backup_contents(info)['PROFSAVE_tmp'], b'written by game')
        self.assertEqual(self.manager.fingerprint_of(info), self.manager.scan_save())

    def test_gives_up_if_save_keeps_changing(self):
        original = self.manager._read_save_files
        ticks = [0]

        def always_changing():
            files, fingerprint = original()
            ticks[0] += 1
            self.write_save('PROFSAVE_tmp', b'change %d' % ticks[0], BASE_TIME + ticks[0] * 10 ** 9)
            return files, fingerprint

        self.manager._read_save_files = always_changing
        with self.assertRaises(IOError):
            self.manager.create_backup('hotkey')
        self.assertEqual(os.listdir(self.backup_dir), [])       # 不能留下半成品

    def test_missing_or_empty_save_dir_is_an_error(self):
        self.config.data['save_dir'] = os.path.join(self.root, 'nope')
        with self.assertRaises(FileNotFoundError):
            self.manager.create_backup('hotkey')
        os.makedirs(self.config.save_dir)
        with self.assertRaises(FileNotFoundError):
            self.manager.create_backup('hotkey')

    def test_no_temp_file_left_when_writing_fails(self):
        with mock.patch.object(zipfile.ZipFile, 'writestr', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.manager.create_backup('hotkey')
        self.assertEqual(os.listdir(self.backup_dir), [])

    def test_same_second_backups_get_a_sequence_number(self):
        now = datetime(2026, 11, 28, 18, 42, 10)
        self.assertEqual(os.path.basename(self.manager._unused_path('hotkey', now)),
                         'bfv5_save_20261128_184210_hotkey.zip')                 # 备份目录还不存在也没关系
        os.makedirs(self.backup_dir)
        first = self.manager._unused_path('hotkey', now)
        open(first, 'wb').close()
        second = self.manager._unused_path('manual', now)                         # 同一秒、不同来源：序号照样递增
        self.assertEqual(os.path.basename(second), 'bfv5_save_20261128_184210_1_manual.zip')
        open(second, 'wb').close()
        third = self.manager._unused_path('manual', now)
        self.assertEqual(os.path.basename(third), 'bfv5_save_20261128_184210_2_manual.zip')
        later = self.manager._unused_path('hotkey', now + timedelta(seconds=1))
        self.assertEqual(os.path.basename(later), 'bfv5_save_20261128_184211_hotkey.zip')
        paths = [core._info_from_name(self.backup_dir, os.path.basename(p))
                 for p in (third, first, second, later)]
        self.assertEqual([info.seq for info in paths], [2, 0, 1, 0])
        newest_first = sorted(paths, key=lambda info: (info.time, info.seq), reverse=True)
        self.assertEqual([os.path.basename(info.path) for info in newest_first],
                         ['bfv5_save_20261128_184211_hotkey.zip', 'bfv5_save_20261128_184210_2_manual.zip',
                          'bfv5_save_20261128_184210_1_manual.zip', 'bfv5_save_20261128_184210_hotkey.zip'])

    def test_real_backups_in_one_second_are_listed_in_creation_order(self):
        first, _ = self.manager.create_backup('hotkey')
        second, _ = self.manager.create_backup('manual', force=True)
        third, _ = self.manager.create_backup('auto', force=True)
        self.assertEqual([info.path for info in self.manager.list_backups()], [third.path, second.path, first.path])
        for info in (first, second, third):                      # create_backup 返回的对象和列表里的是同一个
            self.assertIn(info, self.manager.list_backups())

    def test_rejects_malformed_names(self):
        for name in ('bfv5_save_20261340_184210_hotkey.zip', 'bfv5_save_20261128_184210_hotkey.zip.bak',
                     'bfv5_save_20261128_184210_troll.zip', 'notes.json', 'bfv5_save_20261128_184210.zip'):
            self.assertIsNone(core._info_from_name(self.backup_dir, name), name)


class RestoreTests(TempDirs):
    def test_restore_overwrites_backup_files_and_keeps_the_rest(self):
        self.write_save(os.path.join('sub', 'inner.bin'), b'nested', BASE_TIME + 4 * 10 ** 9)
        info, _ = self.manager.create_backup('manual')
        original_mtimes = {name: os.stat(os.path.join(self.save_dir, name)).st_mtime_ns
                           for name in ('PROFSAVE', 'PROFSAVE_tmp', 'PROFSAVE_profile')}
        self.write_save('PROFSAVE_tmp', b'progress lost', BASE_TIME + 500 * 10 ** 9)
        self.write_save('PROFSAVE_profile', b'changed settings', BASE_TIME + 501 * 10 ** 9)
        self.write_save('PROFSAVE_new_file', b'not in backup', BASE_TIME + 502 * 10 ** 9)
        os.remove(os.path.join(self.save_dir, 'sub', 'inner.bin'))

        count = self.manager.restore_backup(info.path)
        self.assertEqual(count, 4)
        contents = self.backup_contents(info)
        for name, data in contents.items():
            self.assertEqual(read_file(os.path.join(self.save_dir, name)), data, name)
        self.assertTrue(os.path.exists(os.path.join(self.save_dir, 'PROFSAVE_new_file')))   # 不在备份里的文件不动
        for name in original_mtimes:                                                     # 修改时间也还原
            self.assertEqual(os.stat(os.path.join(self.save_dir, name)).st_mtime_ns,
                             original_mtimes[name], name)
        self.assertEqual(sorted(os.listdir(self.save_dir)),
                         ['PROFSAVE', 'PROFSAVE_new_file', 'PROFSAVE_profile', 'PROFSAVE_tmp', 'sub'])

    def test_restore_rejects_path_traversal(self):
        for member in ('../escaped.txt', 'sub/../../escaped.txt', '/abs.txt', 'C:/abs.txt', 'a\\..\\b.txt'):
            evil = os.path.join(self.root, 'evil.zip')
            with zipfile.ZipFile(evil, 'w') as zf:
                zf.writestr(core.META_NAME, '{}')
                zf.writestr(member, b'x')
            with self.assertRaises(ValueError, msg=member):
                self.manager.restore_backup(evil)
        self.assertFalse(os.path.exists(os.path.join(self.root, 'escaped.txt')))
        self.assertEqual(sorted(os.listdir(self.save_dir)), ['PROFSAVE', 'PROFSAVE_profile', 'PROFSAVE_tmp'])

    @staticmethod
    def _corrupt(zip_path, member):
        """把 zip 里某个成员的数据改坏（改中央目录里的 CRC 和一个数据字节）。"""
        data = bytearray(read_file(zip_path))
        with zipfile.ZipFile(zip_path) as zf:
            offset = zf.getinfo(member).header_offset
        name_len, extra_len = struct.unpack_from('<HH', data, offset + 26)
        data[offset + 30 + name_len + extra_len] ^= 0xFF                 # 压缩数据的第一个字节
        pos = data.find(b'PK\x01\x02')
        while pos != -1:
            crc, _, _, name_length, extra_length, comment_length = struct.unpack_from('<IIIHHH', data, pos + 16)
            name = bytes(data[pos + 46:pos + 46 + name_length]).decode('ascii')
            if name == member:
                data[pos + 16] ^= 0xFF                                    # 中央目录里的 CRC
                break
            pos = data.find(b'PK\x01\x02', pos + 4)
        else:
            raise AssertionError('找不到成员 ' + member)
        with open(zip_path, 'wb') as f:
            f.write(data)

    def test_restore_writes_nothing_when_backup_is_corrupt(self):
        info, _ = self.manager.create_backup('manual')
        self._corrupt(info.path, 'PROFSAVE_tmp')
        before = {name: read_file(os.path.join(self.save_dir, name)) for name in os.listdir(self.save_dir)}
        with self.assertRaises(zipfile.BadZipFile):
            self.manager.restore_backup(info.path)
        after = {name: read_file(os.path.join(self.save_dir, name)) for name in os.listdir(self.save_dir)}
        self.assertEqual(after, before)
        self.assertEqual(sorted(after), sorted(before))                  # 也没有留下临时文件

    def test_read_meta_survives_corruption_that_restore_detects(self):
        """损坏的备份在列表里不能让程序崩溃：meta 读不出来就当作没有。"""
        info, _ = self.manager.create_backup('manual')
        self._corrupt(info.path, core.META_NAME)
        self.assertIn(info, self.manager.list_backups())
        self.assertIsNone(self.manager.fingerprint_of(info))


PROFILE_HEADER = b'FBCHUNKS\x01\x00\x08\x00\x00\x00\x00\x80'     # 真实存档的文件头


def profile_image(state):
    """一个仿真的存档镜像：文件头 + 状态 + 填充，总长固定，和真实存档一样「定长」。"""
    return PROFILE_HEADER + state.encode('ascii').ljust(32, b'\0') + bytes(1000)


class FinalizeTests(TempDirs):
    """把临时存档里的进度写成正式存档（游戏退出后必须做，否则下一局读不到进度）。"""

    def setUp(self):
        super().setUp()
        self.set_save('PROFSAVE', 'old', BASE_TIME)
        self.set_save('PROFSAVE_tmp', 'new', BASE_TIME + 5 * 10 ** 9)

    def set_save(self, name, state, mtime):
        self.write_save(name, profile_image(state), mtime)

    def test_temp_newer_than_profile_means_progress_is_pending(self):
        self.assertTrue(self.manager.temp_save_pending())
        self.set_save('PROFSAVE_tmp', 'new', BASE_TIME)             # 时间相同：说明已经写入过正式存档
        self.assertFalse(self.manager.temp_save_pending())
        self.set_save('PROFSAVE_tmp', 'new', BASE_TIME - 10 ** 9)   # 临时存档更旧：没什么可写
        self.assertFalse(self.manager.temp_save_pending())
        os.remove(os.path.join(self.save_dir, 'PROFSAVE_tmp'))
        self.assertFalse(self.manager.temp_save_pending())
        os.remove(os.path.join(self.save_dir, 'PROFSAVE'))
        self.set_save('PROFSAVE_tmp', 'new', BASE_TIME - 10 ** 9)   # 连正式存档都没有：临时存档就是进度
        self.assertTrue(self.manager.temp_save_pending())

    def test_finalize_writes_temp_into_profile_and_keeps_the_game_save_time(self):
        self.write_save('PROFSAVE_profile', b'settings', BASE_TIME + 10 ** 9)
        changed, message = self.manager.finalize_temp_save()
        self.assertTrue(changed)
        self.assertIn('游戏最后保存于', message)
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), profile_image('new'))
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE_tmp')), profile_image('new'))   # 临时存档留着不动
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE_profile')), b'settings')
        temp_stat = os.stat(os.path.join(self.save_dir, 'PROFSAVE_tmp'))
        profile_stat = os.stat(os.path.join(self.save_dir, 'PROFSAVE'))
        self.assertEqual(profile_stat.st_mtime_ns, temp_stat.st_mtime_ns)
        self.assertFalse(self.manager.temp_save_pending())
        self.assertEqual(sorted(os.listdir(self.save_dir)),
                         ['PROFSAVE', 'PROFSAVE_profile', 'PROFSAVE_tmp'])        # 没有留下临时文件

    def test_finalize_does_nothing_when_profile_is_already_up_to_date(self):
        self.set_save('PROFSAVE', 'new', BASE_TIME + 5 * 10 ** 9)
        before = os.stat(os.path.join(self.save_dir, 'PROFSAVE'))
        self.assertEqual(self.manager.finalize_temp_save(), (False, '正式存档已经是最新的，不需要写入'))
        after = os.stat(os.path.join(self.save_dir, 'PROFSAVE'))
        self.assertEqual((after.st_mtime_ns, after.st_size), (before.st_mtime_ns, before.st_size))

    def test_finalize_does_nothing_without_temp_save(self):
        os.remove(os.path.join(self.save_dir, 'PROFSAVE_tmp'))
        before = read_file(os.path.join(self.save_dir, 'PROFSAVE'))
        self.assertEqual(self.manager.finalize_temp_save(), (False, '没有找到临时存档，不需要写入'))
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), before)

    def test_finalize_creates_missing_profile(self):
        os.remove(os.path.join(self.save_dir, 'PROFSAVE'))
        changed, _ = self.manager.finalize_temp_save()
        self.assertTrue(changed)
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), profile_image('new'))

    def test_finalize_rejects_truncated_temp_save(self):
        """游戏被强行结束时临时存档可能只写了一半：这种情况不能拿去覆盖正式存档。"""
        self.write_save('PROFSAVE_tmp', profile_image('new')[:-400], BASE_TIME + 5 * 10 ** 9)   # 文件头还在，结尾缺了一截
        before = read_file(os.path.join(self.save_dir, 'PROFSAVE'))
        with self.assertRaisesRegex(ValueError, '不完整'):
            self.manager.finalize_temp_save()
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), before)
        self.assertFalse([name for name in os.listdir(self.save_dir) if name.endswith('.bfv5tmp')])   # 没有留下临时文件

    def test_finalize_rejects_files_that_are_not_save_games(self):
        for bad in (b'not a save game'.ljust(len(profile_image('x')), b'\0'),             # 没有文件头
                    b'',                                                                    # 空文件
                    b'FBCHUNKS\x02' + profile_image('x')[9:]):                             # 版本不一样
            self.write_save('PROFSAVE_tmp', bad, BASE_TIME + 5 * 10 ** 9)
            before = read_file(os.path.join(self.save_dir, 'PROFSAVE'))
            with self.assertRaises(ValueError):
                self.manager.finalize_temp_save()
            self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), before)

    def test_finalize_retries_while_another_program_has_the_file_open(self):
        real_replace = self.manager._replace_file
        attempts = []

        def flaky_replace(path, data, mtime_ns=None):
            attempts.append(path)
            if len(attempts) <= 2:
                raise PermissionError('另一个程序正在使用此文件')
            real_replace(path, data, mtime_ns)

        with mock.patch.object(self.manager, '_replace_file', side_effect=flaky_replace), \
                mock.patch.object(core.time, 'sleep') as sleep:
            changed, _ = self.manager.finalize_temp_save()
        self.assertTrue(changed)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), profile_image('new'))

    def test_finalize_gives_up_when_the_file_stays_locked(self):
        before = read_file(os.path.join(self.save_dir, 'PROFSAVE'))
        with mock.patch.object(self.manager, '_replace_file', side_effect=PermissionError('busy')) as replace, \
                mock.patch.object(core.time, 'sleep'):
            with self.assertRaises(PermissionError):
                self.manager.finalize_temp_save()
        self.assertEqual(replace.call_count, core.FINALIZE_RETRIES)
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), before)

    def test_finalize_refuses_a_temp_save_that_is_still_being_written(self):
        """游戏还没完全退出时临时存档还在变：读了半天读到的是半截数据，这种情况不能写。"""
        real_read = open
        grows = {'n': 0}

        def growing_open(path, *args, **kwargs):
            handle = real_read(path, *args, **kwargs)
            if str(path).endswith('PROFSAVE_tmp'):
                original_read = handle.read

                def read(*a):
                    data = original_read(*a)
                    grows['n'] += 1                              # 读完之后文件「变大了」
                    return data
                handle.read = read
            return handle

        def growing_stat(path, *args, **kwargs):
            stat = real_stat(path, *args, **kwargs)
            if str(path).endswith('PROFSAVE_tmp') and grows['n']:
                return os.stat_result(stat[:6] + (stat.st_size + 1,) + stat[7:])
            return stat

        real_stat = os.stat
        before = read_file(os.path.join(self.save_dir, 'PROFSAVE'))
        with mock.patch.object(core, 'open', create=True, side_effect=growing_open), \
                mock.patch.object(core.os, 'stat', side_effect=growing_stat):
            with self.assertRaises(IOError):
                self.manager.finalize_temp_save()
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), before)

    def test_restore_then_finalize_brings_back_the_saved_progress(self):
        """界面上「恢复所选」做的事：先恢复备份，再把备份里的进度写入正式存档。"""
        self.set_save('PROFSAVE_tmp', 'checkpoint', BASE_TIME + 5 * 10 ** 9)
        backup, _ = self.manager.create_backup('manual')
        self.set_save('PROFSAVE_tmp', 'progress lost', BASE_TIME + 500 * 10 ** 9)
        self.manager.restore_backup(backup.path)
        self.assertTrue(self.manager.temp_save_pending())
        changed, _ = self.manager.finalize_temp_save()
        self.assertTrue(changed)
        self.assertEqual(read_file(os.path.join(self.save_dir, 'PROFSAVE')), profile_image('checkpoint'))
        self.assertFalse(self.manager.temp_save_pending())


class HousekeepingTests(TempDirs):
    def test_delete_uses_given_deleter(self):
        deleted = []
        manager = core.BackupManager(self.config, delete_file=deleted.append)
        info, _ = manager.create_backup('hotkey')
        manager.delete_backup(info.path)
        self.assertEqual(deleted, [info.path])
        self.assertTrue(os.path.exists(info.path))             # 这里只是记录，没有真的删

    def test_clean_temp_files(self):
        stale = os.path.join(self.backup_dir, 'bfv5_save_20261128_184210_hotkey.zip.part')
        keep = os.path.join(self.backup_dir, 'bfv5_save_20261128_184210_hotkey.zip')
        os.makedirs(self.backup_dir)
        for path in (stale, keep):
            open(path, 'wb').close()
        self.manager.clean_temp_files()
        self.assertEqual(os.listdir(self.backup_dir), [os.path.basename(keep)])

    def test_notes_round_trip(self):
        self.assertEqual(self.manager.load_notes(), {})
        info, _ = self.manager.create_backup('hotkey')
        notes = self.manager.load_notes()
        notes[info.name] = '坦克关之前'
        self.manager.save_notes(notes)
        self.assertEqual(core.BackupManager(self.config).load_notes(), {info.name: '坦克关之前'})
        with open(os.path.join(self.backup_dir, core.NOTES_NAME), 'w', encoding='utf-8') as f:
            f.write('not json')
        self.assertEqual(self.manager.load_notes(), {})

    def test_read_meta_tolerates_garbage(self):
        self.assertEqual(core.read_meta(os.path.join(self.root, 'missing.zip')), {})
        junk = os.path.join(self.root, 'junk.zip')
        with zipfile.ZipFile(junk, 'w') as zf:
            zf.writestr('PROFSAVE', b'x')
        self.assertEqual(core.read_meta(junk), {})
        with open(os.path.join(self.root, 'broken.zip'), 'wb') as f:
            f.write(b'PK\x03\x04garbage')
        self.assertEqual(core.read_meta(os.path.join(self.root, 'broken.zip')), {})
        self.assertEqual(core.BackupManager(self.config).list_backups(), [])


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'config.json')

    def test_missing_file_gives_defaults_and_save_writes_them(self):
        config = core.Config(self.path)
        self.assertEqual(config.get('hotkey'), 'f9')
        self.assertEqual(config.get('skip_unchanged'), True)
        self.assertEqual(config.data, dict(core.DEFAULT_CONFIG))
        config.set('hotkey', 'ctrl+f9')
        self.assertEqual(core.Config(self.path).get('hotkey'), 'ctrl+f9')
        self.assertEqual(sorted(os.listdir(self._tmp.name)), ['config.json'])

    def test_partial_file_is_completed_and_unknown_keys_are_dropped(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump({'sound': False, 'save_dir': r'D:\文档\Battlefield V\settings', 'whatever': 1}, f,
                      ensure_ascii=False)
        config = core.Config(self.path)
        self.assertFalse(config.get('sound'))
        self.assertEqual(config.save_dir, r'D:\文档\Battlefield V\settings')
        self.assertEqual(config.get('toast'), True)
        self.assertNotIn('whatever', config.data)
        config.save()
        self.assertNotIn('whatever', json.load(open(self.path, encoding='utf-8')))

    def test_corrupt_file_falls_back_to_defaults(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write('{not json')
        self.assertEqual(core.Config(self.path).data, dict(core.DEFAULT_CONFIG))
        self.assertEqual(core.Config(os.path.join(self._tmp.name, 'sub', 'none.json')).data,
                         dict(core.DEFAULT_CONFIG))

    def test_default_dirs(self):
        config = core.Config(self.path)
        self.assertEqual(config.backup_dir, os.path.join(core.app_dir(), 'backups'))
        self.assertTrue(config.save_dir.endswith(os.path.join('Battlefield V', 'settings')))


class HotkeyParsingTests(unittest.TestCase):
    def test_parse_hotkey(self):
        self.assertEqual(hotkey.parse_hotkey('f9'), [VK_F9])
        self.assertEqual(hotkey.parse_hotkey(' F12 '), [0x7B])
        self.assertEqual(hotkey.parse_hotkey('ctrl+shift+f9'), [VK_CTRL, 0x10, VK_F9])
        self.assertEqual(hotkey.parse_hotkey('Ctrl+Alt+B'), [VK_CTRL, 0x12, 0x42])
        self.assertEqual(hotkey.parse_hotkey('alt+f24'), [0x12, 0x87])
        self.assertEqual(hotkey.parse_hotkey('ctrl+7'), [VK_CTRL, 0x37])

    def test_parse_hotkey_rejects_bad_input(self):
        for bad in ('', '   ', 'ctrl', 'f9+f10', 'ctrl+', 'hello', 'f0', 'f25', 'ctrl+banana', None, 12):
            with self.assertRaises(ValueError, msg=repr(bad)):
                hotkey.parse_hotkey(bad)

    def test_key_to_vk(self):
        self.assertEqual(hotkey.key_to_vk('F1'), 0x70)
        self.assertEqual(hotkey.key_to_vk('a'), 0x41)
        self.assertEqual(hotkey.key_to_vk('0'), 0x30)
        self.assertIsNone(hotkey.key_to_vk('f13x'))
        self.assertIsNone(hotkey.key_to_vk(''))

    def test_hotkey_display(self):
        self.assertEqual(hotkey.hotkey_display('f9'), 'F9')
        self.assertEqual(hotkey.hotkey_display('ctrl+shift+f12'), 'Ctrl + Shift + F12')


class HotkeyListenerTests(unittest.TestCase):
    """用假的按键状态/前台窗口驱动监听线程，不需要真的按键。"""

    GAME_PID = 4242

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = {'keys': set(), 'foreground': 1111, 'game_pids': [self.GAME_PID]}
        self.triggers = []
        self.config = core.Config(os.path.join(self._tmp.name, 'config.json'))
        patches = mock.patch.multiple(hotkey.win32,
                                      is_key_down=lambda vk: vk in self.state['keys'],
                                      foreground_pid=lambda: self.state['foreground'],
                                      find_process_ids=lambda name: list(self.state['game_pids']))
        patches.start()
        self.addCleanup(patches.stop)
        self.listener = hotkey.HotkeyListener(self.config, lambda: self.triggers.append(1))
        self.listener.POLL_INTERVAL = 0.005
        self.listener.GAME_SCAN_INTERVAL = 0.05
        self.listener.start()
        self.addCleanup(self.listener.stop)
        self.assertTrue(wait_until(lambda: self.listener.game_running))

    def tearDown(self):
        self.listener.stop()
        self.listener.join(2)
        self.assertFalse(self.listener.is_alive())

    def press(self, *vks):
        for vk in vks:
            self.state['keys'].add(vk)

    def release_all(self):
        self.state['keys'].clear()

    def test_only_triggers_in_game_on_press_edge(self):
        self.press(VK_F9)                       # 游戏不在前台：按 F9 不触发（这个键留给别的程序）
        time.sleep(0.06)
        self.release_all()
        time.sleep(0.06)
        self.assertEqual(self.triggers, [])

        self.state['foreground'] = self.GAME_PID
        self.press(VK_F9)                       # 游戏在前台：按下时触发一次，按住不放不会连发
        self.assertTrue(wait_until(lambda: self.triggers))
        time.sleep(0.08)
        self.assertEqual(self.triggers, [1])
        self.release_all()
        time.sleep(0.03)

        self.press(VK_F9)                       # 松开再按：再触发一次
        self.assertTrue(wait_until(lambda: len(self.triggers) == 2))
        self.release_all()

    def test_modifier_must_be_held(self):
        self.config.set('hotkey', 'ctrl+f9')
        self.state['foreground'] = self.GAME_PID
        self.press(VK_F9)                       # 没按 Ctrl
        time.sleep(0.06)
        self.assertEqual(self.triggers, [])
        self.release_all()
        time.sleep(0.03)
        self.press(VK_CTRL, VK_F9)              # Ctrl + F9
        self.assertTrue(wait_until(lambda: self.triggers))
        self.release_all()

    def test_hotkey_change_takes_effect_without_restart(self):
        self.config.set('hotkey', 'f10')
        self.state['foreground'] = self.GAME_PID
        self.press(VK_F9)                       # 旧的 F9 已经不起作用
        time.sleep(0.06)
        self.assertEqual(self.triggers, [])
        self.release_all()
        time.sleep(0.03)
        self.press(VK_F10)
        self.assertTrue(wait_until(lambda: self.triggers))
        self.release_all()

    def test_invalid_hotkey_is_ignored_without_crashing(self):
        self.config.set("hotkey", "banana")
        self.state['foreground'] = self.GAME_PID
        self.press(VK_F9)
        time.sleep(0.06)
        self.assertEqual(self.triggers, [])
        self.assertTrue(self.listener.is_alive())
        self.assertEqual(self.listener._hotkey_keys(), [])
        self.release_all()

    def test_game_state_follows_process_list(self):
        self.assertTrue(self.listener.game_running)
        self.assertFalse(self.listener.game_in_foreground())      # 游戏在运行，但不在前台
        self.state['game_pids'] = []
        self.assertTrue(wait_until(lambda: not self.listener.game_running))
        self.state['game_pids'] = [9999]
        self.assertTrue(wait_until(lambda: self.listener.game_running))
        self.state['foreground'] = 9999
        self.assertTrue(self.listener.game_in_foreground())


class FormatTests(unittest.TestCase):
    def test_format_size(self):
        self.assertEqual(core.format_size(512), '512 B')
        self.assertEqual(core.format_size(1024), '1.0 KB')
        self.assertEqual(core.format_size(39_068), '38.2 KB')
        self.assertEqual(core.format_size(8 * 1024 * 1024), '8.0 MB')


if __name__ == '__main__':
    unittest.main()
