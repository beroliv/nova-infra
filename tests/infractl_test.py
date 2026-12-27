#!/usr/bin/env python3
import contextlib
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/infractl'
loader = importlib.machinery.SourceFileLoader('infractl', str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
ctl = importlib.util.module_from_spec(spec)
sys_dont_write_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
loader.exec_module(ctl)
sys.dont_write_bytecode = sys_dont_write_bytecode


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / 'stick'
        self.stage = base / 'stage'
        self.root.mkdir()
        self.stage.mkdir()
        self.yaml = base / 'AdGuardHome.yaml'
        self.conf = base / 'wg0.conf'
        self.db = base / 'wg-easy.db'
        self.yaml.write_text('password: PRIVATE-YAML\n')
        self.conf.write_text('PrivateKey = PRIVATE-KEY\n')
        self.connection = sqlite3.connect(self.db)
        self.addCleanup(self.connection.close)
        self.connection.execute('PRAGMA journal_mode=WAL')
        self.connection.execute('CREATE TABLE clients (name TEXT)')
        self.connection.execute("INSERT INTO clients VALUES ('PRIVATE-SQL')")
        self.connection.commit()
        self.artifacts = ((self.yaml, 'backup/adguard/AdGuardHome.yaml', False),
                          (self.conf, 'backup/wg-easy/wg0.conf', False),
                          (self.db, 'backup/wg-easy/wg-easy.db', True))
        self.override = patch.object(ctl, 'ARTIFACTS', self.artifacts)
        self.override.start()
        self.addCleanup(self.override.stop)

    def sync(self, write=False):
        # Use a new staging directory for each invocation, as production does.
        with tempfile.TemporaryDirectory(dir=self.stage) as stage:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                result = ctl.sync_artifacts(self.root, Path(stage), write)
        self.assertNotIn('PRIVATE-', output.getvalue())
        return result, output.getvalue()

    def test_check_sync_wal_idempotence_and_changed_files_only(self):
        self.assertEqual(self.sync()[0], 3)
        self.assertFalse((self.root / 'backup').exists())
        self.assertEqual(self.sync(True)[0], 0)
        targets = [self.root / item[1] for item in self.artifacts]
        before = [p.stat().st_mtime_ns for p in targets]
        with contextlib.closing(sqlite3.connect(targets[2])) as db:
            self.assertEqual(db.execute('SELECT name FROM clients').fetchone()[0], 'PRIVATE-SQL')
        listing = sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*'))
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(listing, sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*')))
        self.assertEqual(self.sync(True)[0], 0)
        self.assertEqual(before, [p.stat().st_mtime_ns for p in targets])
        self.yaml.write_text('password: PRIVATE-CHANGED\n')
        self.connection.execute("INSERT INTO clients VALUES ('second')")
        self.connection.commit()
        self.assertEqual(self.sync()[0], 3)
        self.assertEqual(self.sync(True)[0], 0)
        self.assertEqual(before[1], targets[1].stat().st_mtime_ns)
        self.assertEqual(self.sync()[0], 0)
        self.conf.write_text('PrivateKey = PRIVATE-NEW-KEY\n')
        self.connection.execute('PRAGMA user_version=7')
        self.assertEqual(self.sync()[0], 3)
        self.assertEqual(self.sync(True)[0], 0)
        self.assertEqual(self.sync()[0], 0)
        with contextlib.closing(sqlite3.connect(targets[2])) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 7)
        for target in targets:
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_missing_source_prevents_all_writes(self):
        self.conf.unlink()
        with self.assertRaises(ctl.RecoveryError):
            self.sync(True)
        self.assertFalse((self.root / 'backup').exists())

    def test_symlink_parent_and_dangling_target_rejected(self):
        (self.root / 'backup').symlink_to(self.stage, target_is_directory=True)
        with self.assertRaises(ctl.RecoveryError):
            self.sync(True)
        (self.root / 'backup').unlink()
        (self.root / 'backup/adguard').mkdir(parents=True)
        (self.root / self.artifacts[0][1]).symlink_to(self.stage / 'absent')
        with self.assertRaises(ctl.RecoveryError):
            self.sync(True)
        self.assertFalse((self.stage / 'absent').exists())

    def test_corrupt_sql_prevents_all_writes(self):
        self.connection.close()
        self.db.write_text('not SQLite')
        with self.assertRaises(sqlite3.Error):
            self.sync(True)
        self.assertFalse((self.root / 'backup').exists())

    def test_database_target_sidecars_rejected_before_writes(self):
        self.sync(True)
        yaml_target = self.root / self.artifacts[0][1]
        before = yaml_target.read_bytes()
        self.yaml.write_text('changed')
        sidecar = Path(str(self.root / self.artifacts[2][1]) + '-wal')
        sidecar.write_bytes(b'old WAL')
        with self.assertRaises(ctl.RecoveryError):
            self.sync(True)
        self.assertEqual(yaml_target.read_bytes(), before)

    def test_atomic_failure_preserves_existing_target(self):
        self.sync(True)
        target = self.root / self.artifacts[0][1]
        previous = target.read_bytes()
        self.yaml.write_text('new')
        with patch.object(ctl.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.sync(True)
        self.assertEqual(target.read_bytes(), previous)
        self.assertFalse(list(target.parent.glob('.infractl-*')))


class MountTests(unittest.TestCase):
    def result(self, text='', status=0):
        return subprocess.CompletedProcess([], status, text, '')

    def test_absent_ambiguous_and_wrong_filesystem(self):
        for text in ('', '/dev/a\n/dev/b\n'):
            with patch.object(ctl.subprocess, 'run', return_value=self.result(text)):
                with self.assertRaises(ctl.RecoveryError):
                    with ctl.recovery_medium():
                        self.fail('unsafe medium yielded')
        with patch.object(ctl.subprocess, 'run', return_value=self.result('/dev/a\n')):
            with patch.object(ctl, 'run', side_effect=['uuid', 'vfat']):
                with self.assertRaises(ctl.RecoveryError):
                    with ctl.recovery_medium():
                        self.fail('wrong filesystem yielded')

    def test_existing_mount_read_only_sync_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            entry = {'target': root, 'uuid': 'uuid', 'fstype': 'ext4', 'options': 'ro,nodev'}
            for write in (False, True):
                results = [self.result('/dev/a\n'), self.result(json.dumps({'filesystems': [entry]}))]
                with patch.object(ctl.subprocess, 'run', side_effect=results):
                    with patch.object(ctl, 'run', side_effect=['uuid', 'ext4']) as run:
                        if write:
                            with self.assertRaises(ctl.RecoveryError):
                                with ctl.recovery_medium(True):
                                    self.fail('read-only mount yielded for writing')
                        else:
                            with ctl.recovery_medium() as actual:
                                self.assertEqual(actual, Path(root))
                        self.assertEqual(run.call_count, 2)  # never remount/unmount another actor's mount

    def test_owned_mount_cleanup_on_failure(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base) / 'mount'
            root.mkdir()
            entry = {'target': str(root), 'uuid': 'uuid', 'fstype': 'ext4', 'options': 'rw,nodev'}
            results = [self.result('/dev/a\n'), self.result('', 1)]
            with patch.object(ctl.subprocess, 'run', side_effect=results):
                with patch.object(ctl.tempfile, 'mkdtemp', return_value=str(root)):
                    with patch.object(ctl, 'run', side_effect=['uuid', 'ext4', '',
                                      json.dumps({'filesystems': [entry]}), '']) as run:
                        with self.assertRaisesRegex(RuntimeError, 'test failure'):
                            with ctl.recovery_medium(True):
                                raise RuntimeError('test failure')
                        self.assertEqual(run.call_args.args, ('umount', '--', str(root)))
            self.assertFalse(root.exists())


class CommandTests(unittest.TestCase):
    def test_menu_returns_after_error_and_eof(self):
        with patch('builtins.input', side_effect=['bad', '2', '', EOFError()]):
            with patch.object(ctl, 'execute', return_value=1) as execute:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(ctl.menu(), 0)
                execute.assert_called_once_with('recovery-check')

    def test_sync_confirmation_default_is_no(self):
        with patch('builtins.input', side_effect=['3', '', '0']):
            with patch.object(ctl, 'execute') as execute:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(ctl.menu(), 0)
                execute.assert_not_called()

    def test_automatic_sudo_preserves_command(self):
        with patch.object(ctl.sys, 'argv', [str(SCRIPT), 'recovery-check']):
            with patch.object(ctl.os, 'geteuid', return_value=1000):
                with patch.object(ctl.os, 'execvp', side_effect=SystemExit) as elevate:
                    with self.assertRaises(SystemExit):
                        ctl.main()
                    elevate.assert_called_once_with('sudo', ['sudo', '--', str(SCRIPT), 'recovery-check'])


class InstallerTests(unittest.TestCase):
    def test_helper_install_is_idempotent_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'infractl'
            command = '\n'.join((
                'set -Eeuo pipefail',
                'source "$1/lib/phase1.sh"',
                'source "$1/lib/phase12.sh"',
                'chown() { :; }',
                'nova_phase12_install_helper "$1/scripts/infractl" "$2"',
            ))
            args = ['bash', '-c', command, 'test', str(SCRIPT.parents[1]), str(target)]
            subprocess.run(args, check=True, capture_output=True)
            before = target.stat().st_mtime_ns
            subprocess.run(args, check=True, capture_output=True)
            self.assertEqual(target.stat().st_mtime_ns, before)
            self.assertEqual(target.read_bytes(), SCRIPT.read_bytes())
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
            target.unlink()
            target.symlink_to(Path(directory) / 'absent')
            result = subprocess.run(args, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(directory) / 'absent').exists())


if __name__ == '__main__':
    unittest.main()
