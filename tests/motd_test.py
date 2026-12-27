#!/usr/bin/env python3
"""Exercise MOTD ordering and installer reruns without accessing USB devices."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ANCHOR = '# ---------- docker ----------'
MARKER = '# infra: vaultwarden-usb-column-v1'


class MotdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.helper = self.base / 'usb-status'
        self.calls = self.base / 'calls'
        source = (ROOT / '10-infra-status').read_text()
        self.source = source
        self.generator = self.base / '10-infra-status'
        self.generator.write_text(source.replace('/usr/local/libexec/vaultwarden-appliance-usb-status',
                                                str(self.helper)))
        self.generator.chmod(0o755)
        # No Docker/systemd calls reach the host; /proc reads are harmless.
        self.stub('systemctl', 'exit 1')
        self.stub('docker', 'exit 1')
        self.env = dict(os.environ, PATH=f'{self.bin}:/usr/bin:/bin')

    def stub(self, name, body):
        script = self.bin / name
        script.write_text('#!/bin/sh\n' + body + '\n')
        script.chmod(0o755)

    def install_helper(self, state='USB STICK DETECTED', fail=False):
        self.helper.write_text('#!/bin/sh\n'
                               f'printf "%s\\n" "$1" >>"{self.calls}"\n'
                               + ('exit 1\n' if fail else
                                  "printf 'USB Backup\\n  " + state +
                                  "\\n  Last seen: saved\\n  Last backup: saved\\n'\n"))
        self.helper.chmod(0o755)

    def output(self):
        result = subprocess.run(['bash', str(self.generator)], env=self.env,
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stderr, '')
        return re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)

    def test_usb_is_rendered_once_between_services_and_docker(self):
        for state in ('USB STICK DETECTED', 'USB STICK NOT FOUND'):
            with self.subTest(state=state):
                self.install_helper(state)
                output = self.output()
                self.assertEqual(output.count('USB Backup'), 1)
                self.assertIn(state, output)
                self.assertLess(output.index('Services'), output.index('USB Backup'))
                self.assertLess(output.index('USB Backup'), output.index('Docker'))
        self.assertEqual(self.calls.read_text().splitlines(), ['compact', 'compact'])

    def test_missing_or_failed_helper_keeps_native_status_working(self):
        for failed in (False, True):
            if failed:
                self.install_helper(fail=True)
            output = self.output()
            self.assertNotIn('USB Backup', output)
            for heading in ('System', 'Resources', 'Services', 'Docker'):
                self.assertIn(heading, output)

    def test_appliance_compatibility_marker_prevents_standalone_duplicate(self):
        self.assertEqual(self.source.count(MARKER), 1)
        self.assertEqual(self.source.count(ANCHOR), 1)
        self.assertLess(self.source.index(MARKER), self.source.index(ANCHOR))
        self.assertIn('fi\n\n' + ANCHOR, self.source)
        # The appliance wrapper uses this exact marker to suppress its footer.
        self.assertIn('USB_STATUS_OUTPUT="$("$USB_STATUS_HELPER" compact 2>/dev/null)"', self.source)

    def test_phase10_reinstall_retains_integration_and_is_idempotent(self):
        target = self.base / 'installed' / '10-infra-status'
        phase = self.base / 'phase10.sh'
        phase.write_text((ROOT / 'lib/phase10.sh').read_text().replace(
            '/etc/update-motd.d/10-infra-status', str(target)))
        command = '\n'.join(('set -Eeuo pipefail', 'source "$1/lib/phase1.sh"',
                              'source "$2"', 'NOVA_INSTALLER_DIR="$1"',
                              'chown() { :; }', 'nova_phase10_main'))
        args = ['bash', '-c', command, 'test', str(ROOT), str(phase)]
        subprocess.run(args, check=True, capture_output=True)
        before = target.stat().st_mtime_ns
        subprocess.run(args, check=True, capture_output=True)
        self.assertEqual(target.stat().st_mtime_ns, before)
        self.assertEqual(target.read_bytes(), (ROOT / '10-infra-status').read_bytes())
        self.assertIn(MARKER, target.read_text())
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)


if __name__ == '__main__':
    unittest.main()
