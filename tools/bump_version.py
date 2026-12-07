"""Bump the frontend cache version everywhere it is written (sw.js, index.html, CLAUDE.md).

Usage (from the project folder):
    .venv\\Scripts\\python.exe tools\\bump_version.py          # next version (v58 -> v59)
    .venv\\Scripts\\python.exe tools\\bump_version.py 61       # a given version

tests/test_release_consistency.py fails when these drift apart.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SW = ROOT / "frontend" / "sw.js"
INDEX = ROOT / "frontend" / "index.html"
CLAUDE_MD = ROOT / "CLAUDE.md"

CACHE_RE = re.compile(r'tw-transit-food-v(\d+)')
CSS_RE = re.compile(r'styles\.css\?v=(\d+)')
RULE_RE = re.compile(r'目前 v(\d+)；`styles\.css\?v=(\d+)`')


def current_version() -> int:
    m = CACHE_RE.search(SW.read_text(encoding="utf-8"))
    if not m:
        raise SystemExit("frontend/sw.js 找不到 CACHE_NAME 版本")
    return int(m.group(1))


def bump(new: int) -> list[str]:
    changed = []
    for path, patterns in (
        (SW, [(CACHE_RE, f"tw-transit-food-v{new}"), (CSS_RE, f"styles.css?v={new}")]),
        (INDEX, [(CSS_RE, f"styles.css?v={new}")]),
        (CLAUDE_MD, [(RULE_RE, f"目前 v{new}；`styles.css?v={new}`")]),
    ):
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        out = text
        for rx, repl in patterns:
            out = rx.sub(repl, out)
        if out != text:
            path.write_text(out, encoding="utf-8")
            changed.append(path.relative_to(ROOT).as_posix())
    return changed


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    old = current_version()
    new = int(sys.argv[1].lstrip("vV")) if len(sys.argv) > 1 else old + 1
    if new <= old:
        raise SystemExit(f"新版本 v{new} 必須大於目前的 v{old}")
    files = bump(new)
    print(f"v{old} -> v{new}：{', '.join(files) or '沒有檔案變動'}")


if __name__ == "__main__":
    main()
