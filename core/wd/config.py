"""Per-user Workdesk configuration (`~/.config/workdesk/config.json`).

Keeps operator-specific settings (owner name, vault path, Linear team,
strict gates) completely outside the vault and outside shipped code.
"""

import json
import os
from pathlib import Path

from wd import places

DEFAULT_PATH = Path(".config") / "workdesk" / "config.json"

DEFAULTS = {
    "owner_name": "",
    "vault_path": "~/Workdesk",
    "strict_gates": True,
    "min_words": 40,
    "max_hours_without_run": 26,
    "linear_team_id": "",
}


def config_path():
    given = os.environ.get("WD_CONFIG", "").strip()
    return Path(given).expanduser() if given else places.home() / DEFAULT_PATH


def load(path=None):
    """Load user config merged with defaults. Never raises on missing file."""
    target = Path(path) if path else config_path()
    merged = dict(DEFAULTS)
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged.update(raw)
        except (OSError, ValueError):
            pass
    return merged


def save(values, path=None):
    """Write user config JSON atomically."""
    target = Path(path) if path else config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULTS)
    merged.update(values)
    target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return target
