"""Stable Hermes cron entry. Use the installed skill and its workflow lock."""
import os
import runpy
from pathlib import Path

if __name__ == "__main__":
    script = Path(__file__).resolve().parents[1] / "skills/devops/credential-pool-sync/scripts/sync_credential_pool.py"
    os.environ["HERMES_POOL_HIDE_RECORDS"] = "1"
    runpy.run_path(str(script), run_name="__main__")
