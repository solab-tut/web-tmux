"""Exercise a Python version migration without downloading anything."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class SetupMigrationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='web-tmux-setup-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.bin = self.directory / 'bin'
        self.bin.mkdir()
        self.venv_python = self.directory / '.venv/bin/python'
        self.venv_python.parent.mkdir(parents=True)
        self.write_executable(self.venv_python, 'exit 1\n')
        self.replacement = self.directory / 'replacement-python'
        self.write_executable(self.replacement, '''
case "$1" in
  -m) [ "${FAIL_INSTALL:-0}" = 0 ] ;;
  tailscale_setup.py) echo "Tailscale setup reached" ;;
esac
''')
        for tool in ('bash', 'cp', 'dirname', 'mkdir', 'mktemp', 'mv', 'rm', 'rmdir'):
            (self.bin / tool).symlink_to(shutil.which(tool))
        shutil.copyfile(ROOT / 'setup.sh', self.directory / 'setup.sh')
        self.env = {'PATH': str(self.bin), 'HOME': str(self.directory)}

    def write_executable(self, path, text):
        path.write_text('#!/bin/sh\n' + text)
        path.chmod(0o755)

    def setup(self, **env):
        return subprocess.run(['bash', str(self.directory / 'setup.sh')],
                              env={**self.env, **env}, text=True, capture_output=True,
                              timeout=10)

    def test_uv_replaces_old_venv_then_reuses_the_new_one(self):
        self.write_executable(self.bin / 'uv', '''
case "$1" in
  venv)
    [ "$2 $3 $4" = ".venv --python >=3.11" ] || exit 2
    mkdir -p .venv/bin
    cp replacement-python .venv/bin/python
    ;;
  sync) [ "$2 $3 $4" = "--frozen --python .venv/bin/python" ] ;;
  *) exit 2 ;;
esac
''')
        for expected in ('Recreating .venv', 'Using the existing .venv'):
            result = self.setup()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(expected, result.stdout)
            self.assertIn('Tailscale setup reached', result.stdout)
        self.assertEqual(list(self.directory.glob('.venv.backup.*')), [])

    def test_pip_migration_restores_previous_venv_if_install_fails(self):
        self.write_executable(self.bin / 'python3.11', '''
if [ "$1 $2 $3" = "-m venv .venv" ]; then
  mkdir -p .venv/bin
  cp replacement-python .venv/bin/python
fi
''')
        old_python = self.venv_python.read_bytes()
        result = self.setup(FAIL_INSTALL='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Restored the previous .venv', result.stderr)
        self.assertEqual(self.venv_python.read_bytes(), old_python)
        self.assertEqual(list(self.directory.glob('.venv.backup.*')), [])

        result = self.setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Tailscale setup reached', result.stdout)
        self.assertEqual(self.venv_python.read_bytes(), self.replacement.read_bytes())
