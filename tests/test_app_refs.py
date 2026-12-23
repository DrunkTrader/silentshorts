"""Every name reached through the app module still lives in app.py.

Routes moved to silentshorts/api/routes/ read shared names as core.NAME, and
tests patch app_module.NAME. A name that moved out of app.py breaks both
silently for monkeypatch-free callers, so check them all statically."""
import os
import subprocess
import sys

import pytest

pytest.importorskip("silentshorts.api.app")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_no_reference_to_a_name_app_py_no_longer_has():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "ops", "check_app_refs.py")],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout
