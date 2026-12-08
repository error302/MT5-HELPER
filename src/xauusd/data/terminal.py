"""Locate the MT5 terminal executable without hardcoding one broker's path.

The package attaches to an *already running, already logged-in* terminal
(PLAN.md section 1), so the only thing a caller needs is the path of the
``terminal64.exe`` that is installed. Hardcoding ``C:\\Program Files\\MetaTrader
5\\terminal64.exe`` silently breaks the moment the owner switches brokers or
installs under a vendor-suffixed folder (e.g. "Five Percent Online MetaTrader
5"), which is exactly what happened to the demo runner.

Resolution order, first match wins:
1. an explicit argument,
2. ``MT5_TERMINAL`` from the environment,
3. a path recorded by a previous resolution,
4. every ``terminal64.exe`` found in the usual Windows install roots.

If more than one distinct terminal is installed the choice is ambiguous: this
function raises rather than guessing, and the owner sets ``MT5_TERMINAL``.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_VAR = "MT5_TERMINAL"
_CACHE = Path("var") / "mt5_terminal_path.txt"

_WINDOWS_ROOTS = (
    r"C:\Program Files",
    r"C:\Program Files (x86)",
)


def _install_roots() -> list[Path]:
    roots: list[Path] = []
    for raw in _WINDOWS_ROOTS:
        p = Path(os.environ.get("ProgramFiles" if "x86" not in raw else "ProgramFiles(x86)", raw))
        if p.is_dir():
            roots.append(p)
    # Per-user installs (no admin rights) also exist in the wild.
    local = os.environ.get("LOCALAPPDATA")
    if local:
        for sub in ("Programs", ""):
            p = Path(local) / sub if sub else Path(local)
            if p.is_dir():
                roots.append(p)
    return roots


def discover_candidates() -> list[Path]:
    """Every plausible ``terminal64.exe``, de-duplicated and sorted."""
    found: list[Path] = []
    for root in _install_roots():
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            name = entry.name.lower()
            if "metatrader" not in name and "mt5" not in name:
                continue
            exe = entry / "terminal64.exe"
            if exe.is_file():
                found.append(exe.resolve())
    return sorted(set(found), key=str)


def discover_terminal_path(explicit: str | Path | None = None) -> str | None:
    """Best terminal path, or ``None`` when this host has no MT5 install.

    ``None`` is a normal answer (Linux CI, no terminal): callers then let the
    MetaTrader5 package try its own default instead of passing a bad path.
    """
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise FileNotFoundError(f"configured MT5 terminal does not exist: {p}")
        return str(p)

    env = os.environ.get(ENV_VAR)
    if env:
        p = Path(env)
        if not p.is_file():
            raise FileNotFoundError(f"{ENV_VAR} points at a missing file: {p}")
        return str(p)

    if _CACHE.is_file():
        cached = _CACHE.read_text(encoding="utf-8").strip()
        if cached and Path(cached).is_file():
            return cached

    candidates = discover_candidates()
    if not candidates:
        return None
    if len(candidates) > 1:
        listing = ", ".join(str(c) for c in candidates)
        raise RuntimeError(
            "multiple MT5 terminals installed; set MT5_TERMINAL to choose one: " + listing
        )
    return str(candidates[0])


def remember_terminal_path(path: str) -> None:
    """Record the resolved path so later runs do not re-scan (best effort)."""
    try:
        _CACHE.parent.mkdir(parents=True, exist_ok=True)
        _CACHE.write_text(str(path), encoding="utf-8")
    except OSError:
        pass
