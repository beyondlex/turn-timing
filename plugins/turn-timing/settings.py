"""Read turn-timing settings from the Codex config."""

import os
import re
from pathlib import Path


VALID_SCOPES = ("turn", "session")
_CACHE = {}


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _read_toml(path):
    try:
        import tomllib
    except ImportError:
        return _read_toml_fallback(path)
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except (OSError, ValueError):
        return {}


def _read_toml_fallback(path):
    """Minimal reader for the handful of keys this plugin needs."""
    result = {}
    section = None
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"^\[(.+)\]$", line)
        if match:
            section = match.group(1).strip().strip('"')
            continue
        match = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"', line)
        if match and section:
            result.setdefault(section, {})[match.group(1)] = match.group(2)
    return result


def _config_paths(profile=None):
    home = codex_home()
    paths = [home / "config.toml"]
    if profile:
        paths.append(home / f"{profile}.config.toml")
    return paths


def _load_scope(path):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    cached = _CACHE.get(path)
    if cached and cached[0] == stat.st_mtime:
        return cached[1]
    data = _read_toml(path)
    scope = None
    section = data.get("turn_timing")
    if isinstance(section, dict):
        value = section.get("scope")
        if isinstance(value, str):
            scope = value
    plugins = data.get("plugins")
    if scope is None and isinstance(plugins, dict):
        for name, entry in plugins.items():
            if str(name).startswith("turn-timing") and isinstance(entry, dict):
                value = entry.get("statusline_scope")
                if isinstance(value, str):
                    scope = value
    _CACHE[path] = (stat.st_mtime, scope)
    return scope


def scope(profile=None):
    """Return the configured scope: 'turn' (default) or 'session'."""
    override = os.environ.get("TURN_TIMING_SCOPE", "").strip().lower()
    if override in VALID_SCOPES:
        return override
    # Later files win, so the profile can override the base config.
    result = "turn"
    for path in _config_paths(profile):
        value = _load_scope(path)
        if value in VALID_SCOPES:
            result = value
    return result
