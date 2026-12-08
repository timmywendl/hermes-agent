"""Real processes exercise the scoped No-Cron Kanban transport."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.platforms('posix')
def test_no_cron_grant_worker_owner_lifecycle(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'hermes'
    env = {**os.environ, 'HOME': str(tmp_path), 'HERMES_HOME': str(home),
           'HERMES_KANBAN_HOME': str(home), 'HERMES_INSTALL_ROOT': str(root),
           'HERMES_RUNTIME_DIR': str(home), 'PYTHONPATH': str(root), 'PYTHONDONTWRITEBYTECODE': '1'}
    env.pop('HERMES_TUI_GATEWAY_URL', None)
    result = subprocess.run([sys.executable, str(root/'tests/gateway/fixtures/no_cron_kanban_probe.py')],
                            cwd=root, env=env, text=True, capture_output=True, timeout=160, check=False)
    assert result.returncode == 0, result.stdout + '\n' + result.stderr
    assert 'PASS owner idle exit' in result.stdout
