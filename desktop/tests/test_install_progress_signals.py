"""Install progress carries byte counts past 2 GB.

A three-disc PS1 set for PSIO is a ~2.2 GB zip.  A ``pyqtSignal(int, int)`` is
a 32-bit C int and wraps (2.3 GB arrived as -1994967296), so the status lost
its total and the count looked like it restarted from zero.

conftest.py replaces PyQt6 with mocks, so the check runs real Qt in a child
interpreter.
"""

import subprocess
import sys
from pathlib import Path

import pytest

DESKTOP_ROOT = Path(__file__).resolve().parents[1]

_CHECK = """
import sys
from PyQt6.QtCore import QCoreApplication
from tabs.rom_installer_tab import InstallWorker
from tabs.sync_tab import GameInstallWorker
app = QCoreApplication([])
for cls in (InstallWorker, GameInstallWorker):
    worker = cls([])
    got = []
    worker.progress.connect(lambda d, t: got.append((d, t)))
    worker.progress.emit(2_300_000_000, 4_400_000_000)
    assert got == [(2_300_000_000, 4_400_000_000)], (cls.__name__, got)
print("ok")
"""


def test_progress_signal_keeps_counts_over_2gb():
    probe = subprocess.run([sys.executable, "-c", "import PyQt6.QtCore"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("needs PyQt6 installed")
    result = subprocess.run(
        [sys.executable, "-c", _CHECK],
        cwd=DESKTOP_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
