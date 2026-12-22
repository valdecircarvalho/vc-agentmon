"""Optional user configuration (~/.config/agent-top/config.toml)."""

from __future__ import annotations

import copy
import logging
import os
import tomllib
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULTS: dict[str, dict] = {
    "storage": {"samples_retention_hours": 48, "samples_downsample_after_hours": 6},
    "web": {"allowed_hosts": []},
    "pricing": {},
    "context_window": {},
    "alerts": {
        "enabled": False,
        "wait_seconds": 120,
        "context_pct": 85,
        "quota_remaining_pct": 10,
        "desktop": True,
        "webhook_url": "",
    },
}


def config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "agent-top" / "config.toml"


def load_config(path: Path) -> dict[str, dict]:
    """Merge the file over DEFAULTS. A missing or invalid file yields the defaults."""
    cfg = copy.deepcopy(DEFAULTS)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return cfg
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        log.warning("ignoring invalid config %s: %s", path, exc)
        return cfg
    for section, values in data.items():
        if section not in cfg or not isinstance(values, dict):
            log.warning("ignoring unknown config section [%s]", section)
            continue
        for key, value in values.items():
            default = DEFAULTS[section].get(key)
            if default is not None:
                ok = isinstance(value, bool) if isinstance(default, bool) else (
                    isinstance(value, (int, float)) and not isinstance(value, bool)
                    if isinstance(default, int)
                    else isinstance(value, type(default))
                )
                if not ok:
                    log.warning("ignoring [%s].%s: wrong type", section, key)
                    continue
            cfg[section][key] = value
    return cfg


@lru_cache(maxsize=1)
def get_config() -> dict[str, dict]:
    return load_config(config_path())
