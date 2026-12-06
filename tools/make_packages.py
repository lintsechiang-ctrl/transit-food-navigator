"""Build the two deployment ZIPs next to the project folder.

  雙北通_手機雲端部署包_<日期>.zip  — for Cloud Shell / Cloud Run (NO .env)
  雙北通_家裡電腦完整包_<日期>.zip  — for the home PC (includes .env: keep private)

Usage (from anywhere):  python tools/make_packages.py [cloud|home]   (default: both)
"""

import datetime
import pathlib
import zipfile

SRC = pathlib.Path(__file__).resolve().parent.parent
OUT = SRC.parent
STAMP = datetime.datetime.now().strftime("%Y%m%d_%H%M")  # time too: same-day ZIPs never share a name

SKIP_DIRS = {"__pycache__", ".cache", ".venv", "venv", ".firebase", ".git", ".claude", "logs", "文件"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def files(include_env: bool):
    for p in sorted(SRC.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(SRC)
        if any(part in SKIP_DIRS for part in rel.parts) or p.suffix in SKIP_SUFFIXES:
            continue
        if rel.name == ".env" and not include_env:
            continue
        if rel.name == "firebase-debug.log":
            continue
        # Never ship files that hold keys in plain text (e.g. the Cloud Shell deploy command)
        if "金鑰" in rel.name:
            continue
        yield p, rel


def build(name: str, include_env: bool, prefix: str = "") -> pathlib.Path:
    target = OUT / name
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for p, rel in files(include_env):
            arc = f"{prefix}/{rel.as_posix()}" if prefix else rel.as_posix()
            zf.write(p, arc)
    return target


if __name__ == "__main__":
    import sys

    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    built = []
    if which in ("cloud", "both"):
        built.append(build(f"雙北通_手機雲端部署包_{STAMP}.zip", include_env=False))
    if which in ("home", "both"):
        built.append(build(f"雙北通_家裡電腦完整包_{STAMP}.zip", include_env=True, prefix=SRC.name))
    for z in built:
        with zipfile.ZipFile(z) as zf:
            names = zf.namelist()
            has_env = any(n == ".env" or n.endswith("/.env") for n in names)
            print(f"{z.name}: {len(names)} files, {z.stat().st_size // 1024} KB, .env included={has_env}")
