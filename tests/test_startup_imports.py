"""The website must start without loading the training, chart and price libraries."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_web_app_starts_without_training_libraries(tmp_path):
    code = ("import sys, webapp.app; "
            "print([m for m in ('sklearn', 'scipy', 'matplotlib', 'tensorflow', 'reportlab', 'yfinance') if m in sys.modules])")
    env = {**os.environ, "SECRET_KEY": "x" * 40, "DATA_DIR": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "[]"
