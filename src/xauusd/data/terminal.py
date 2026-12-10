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


# ------------------------------------------------------------------ is it running?


def _default_process_names(terminal_path: str | None) -> list[str]:
    """Executable names that count as "the terminal is running".

    The broker's install folder is vendor-suffixed, but the process name is not,
    so the resolved path is only used to add its own basename - never to guess.
    """
    names = ["terminal64.exe", "terminal.exe"]
    if terminal_path:
        base = Path(terminal_path).name.lower()
        if base not in names:
            names.append(base)
    return names


def terminal_is_running(terminal_path: str | None = None) -> bool:
    """True when an MT5 terminal process is already running.

    The MetaTrader5 package's ``initialize()`` LAUNCHES the terminal if it is not
    running, which is why MT5 kept reopening itself after the operator closed it.
    The feed therefore has to ask this question *before* it initializes, and must
    never initialize when the answer is no.

    On a host where the process list cannot be read the answer is deliberately
    ``True`` (fail-open): a wrong "not running" would block a healthy bot, while
    the operator-visible consequence of a wrong "running" is unchanged from
    today's behaviour. Tests inject their own check, so this only affects hosts
    that are neither Windows nor able to enumerate processes.
    """
    import sys

    if sys.platform != "win32":
        return True
    names = _default_process_names(terminal_path)
    try:
        import subprocess

        out = subprocess.run(
            ["tasklist", "/FI", "STATUS eq RUNNING", "/NH", "/FO", "CSV"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if out.returncode != 0:
            return True
        running = {ln.split(",")[0].strip('"').lower() for ln in out.stdout.splitlines() if ln.strip()}
        return any(n in running for n in names)
    except Exception:
        return True
