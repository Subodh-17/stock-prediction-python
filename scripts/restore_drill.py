"""Restore drill: prove that a backup file can really be restored, without touching any real data.

    python scripts/restore_drill.py path/to/workstation-backup.json

Starts the app the way production does (wsgi.py, sign-in on, live trading off) on an empty temporary folder, signs in
with a throwaway password, restores the file, exports a new backup and compares the two. Exit code 0 means every section
came back identical. The backup file is only read. Run it before every deploy that may erase the server's disk.
"""
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECTIONS = ("stores", "paper_portfolio", "trade_log")


def _isolate(folder: Path) -> str:
    """Point every setting that names a file or a service at the temporary folder. Returns the throwaway password."""
    from werkzeug.security import generate_password_hash
    password = secrets.token_urlsafe(24)
    for key in [k for k in os.environ if k.endswith("_PATH") or k.endswith(("_API_KEY", "_ACCESS_TOKEN"))]:
        del os.environ[key]
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1", FLASK_ENV="production", WEBAPP_AUTH_ENABLED="true", ENABLE_LIVE_TRADING="false", WARMUP_ON_START="false",
        WEBAPP_SECRET_KEY=secrets.token_urlsafe(48), WEBAPP_ADMIN_PASSWORD_HASH=generate_password_hash(password),
        WORKSTATION_DATA_DIR=str(folder), PAPER_PORTFOLIO_PATH=str(folder / "paper.json"), TRADE_LOG_PATH=str(folder / "trades.csv"),
        LIVE_ORDER_LEDGER_PATH=str(folder / "ledger.json"), OUTPUT_DIR=str(folder), CHECKPOINT_DIR=str(folder / "checkpoints"))
    os.chdir(folder)            # relative default paths, and a .env in the working directory, resolve here
    return password


def differences(before, after, where: str) -> list[str]:
    """Names of the places that differ. Never the values: this output may be shared."""
    if isinstance(before, dict) and isinstance(after, dict):
        return [d for k in sorted(before.keys() | after.keys()) for d in differences(before.get(k), after.get(k), f"{where}.{k}")]
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [d for i, (a, b) in enumerate(zip(before, after)) for d in differences(a, b, f"{where}[{i}]")]
    return [] if before == after else [f"{where} differs"]


def drill(backup: dict, folder: Path) -> list[str]:
    """Restore `backup` into the empty `folder`. Returns the problems found (empty list = success)."""
    password = _isolate(folder)
    sys.path.insert(0, str(ROOT))
    import wsgi
    client = wsgi.app.test_client()

    def call(method, path, body=None):
        token = client.get("/api/v2/auth/status", base_url="https://localhost").get_json()["csrf_token"]
        return client.open(path, method=method, json=body, base_url="https://localhost", headers={"X-CSRF-Token": token, "Origin": "https://localhost"})

    if call("GET", "/api/v2/workstation/backup").status_code != 401:
        return ["the backup can be downloaded without signing in"]
    signed_in = call("POST", "/api/v2/auth/login", {"username": "admin", "password": password})
    if signed_in.status_code != 200:
        return [f"sign-in failed: {signed_in.status_code}"]
    restored = call("POST", "/api/v2/workstation/restore", {"backup": backup, "replace": True})
    if restored.status_code != 200:
        return [f"restore answered {restored.status_code}: {restored.get_data(as_text=True)[:400]}"]
    after = call("GET", "/api/v2/workstation/backup").get_json()
    # A restore raises each store's change counter on purpose, so that a page opened earlier cannot overwrite it.
    counters = {f"stores.{name}.revision differs" for name in backup.get("stores", {})}
    return [d for name in SECTIONS if name in backup for d in differences(backup[name], after.get(name), name) if d not in counters]


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    backup = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    home = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="restore-drill-", ignore_cleanup_errors=True) as tmp:
        problems = drill(backup, Path(tmp))
        os.chdir(home)          # Windows cannot remove the current directory
    held = [n for n in SECTIONS if n in backup]
    print(f"Backup of {backup.get('exported_at')}, format version {backup.get('version')}. Holds: {', '.join(held)}.")
    if "paper_portfolio" not in backup:
        print("Note: this file has no paper portfolio or trade log. Make a full backup in Settings to include them.")
    print("PASS: restored into an empty server; every record came back identical." if not problems else "FAIL: " + "; ".join(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
