"""Wave 2 real Owner and Worker qualification with SIMULATED external CLIs."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.platforms('posix')
def test_wave2_reviewer_uses_no_cron_recovery(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'hermes'
    env = {**os.environ, 'HOME': str(tmp_path), 'HERMES_HOME': str(home),
           'HERMES_KANBAN_HOME': str(home), 'HERMES_INSTALL_ROOT': str(root),
           'HERMES_RUNTIME_DIR': str(home), 'PYTHONPATH': str(root), 'PYTHONDONTWRITEBYTECODE': '1'}
    env.pop('HERMES_TUI_GATEWAY_URL', None)
    result = subprocess.run([sys.executable, str(root/'tests/gateway/fixtures/wave2_no_cron_probe.py')],
                            cwd=root, env=env, text=True, capture_output=True, timeout=240, check=False)
    assert result.returncode == 0, result.stdout + '\n' + result.stderr
    assert 'PASS WAVE2 REVIEW AND RECOVERY' in result.stdout
