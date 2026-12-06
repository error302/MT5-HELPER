"""Integration audit: which modules are actually imported by runtime code?

Scans production code (src/, scripts/, chart_monitor/) versus tests for each
module and prints a matrix. Evidence for docs/INTEGRATION_MATRIX.md - it shows
what participates in the running application, not what merely exists.

Usage:
    .venv\\Scripts\\python scripts/integration_audit.py
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def module_names() -> list[str]:
    names: list[str] = []
    for sub in ("", "data", "execution"):
        for p in (ROOT / "src" / "xauusd" / sub).glob("*.py"):
            if p.stem != "__init__":
                names.append(p.stem)
    return sorted(set(names))


def sources() -> list[Path]:
    out = list((ROOT / "src").rglob("*.py"))
    out += list((ROOT / "scripts").glob("*.py"))
    out += list((ROOT / "chart_monitor").glob("*.py"))
    return out


def test_files() -> list[Path]:
    return list((ROOT / "tests").rglob("test_*.py"))


def imports_module(text: str, name: str) -> bool:
    """True when an import statement pulls in ``name`` (module or attribute)."""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("from ") and " import " in line:
            module_part, names_part = line.split(" import ", 1)
            module_path = module_part.split()[1] if len(module_part.split()) > 1 else ""
            if module_path.split(".")[-1] == name:
                return True
            imported = [n.strip().split(" as ")[0] for n in names_part.split(",")]
            if name in imported:
                return True
        elif line.startswith("import "):
            for item in line[len("import "):].split(","):
                if item.strip().split(".")[-1].split(" as ")[0] == name:
                    return True
    return False


def main() -> int:
    tests = test_files()
    print(f"{'module':26s} {'prod importers':14s} {'test files':10s} importers")
    print("-" * 110)
    for name in module_names():
        prod = [
            str(s.relative_to(ROOT)).replace("\\", "/")
            for s in sources()
            if s.stem != name and imports_module(s.read_text(encoding="utf-8", errors="ignore"), name)
        ]
        n_tests = sum(
            1 for t in tests if imports_module(t.read_text(encoding="utf-8", errors="ignore"), name)
        )
        print(f"{name:26s} {len(prod):<14d} {n_tests:<10d} {', '.join(prod[:5])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())