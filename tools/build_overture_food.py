"""建立本機台灣餐飲店家比對資料（Overture Maps）。

用 overturemaps 套件（requirements-tools.txt）直接讀 Overture 雲端的 Parquet（只抓台灣範圍、不下載整份），
取出餐飲類店家的座標、正規化店名與營業狀態，寫成 backend/data/overture_food_tw.json.gz。
後端 backend/services/overture_local.py 用它核對 OSM 店家是否還在（找不到就標「可能已歇業」）。

只有建置時需要 overturemaps，雲端執行時只讀產生的 .json.gz。Overture 每月發布一次，每月重建即可。

用法：
    .venv\\Scripts\\python.exe tools\\build_overture_food.py
    .venv\\Scripts\\python.exe tools\\build_overture_food.py --if-older-than-days 30

資料 © Overture Maps Foundation，CDLA-Permissive-2.0（https://docs.overturemaps.org/attribution/）。
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SKIP_WARMUP", "1")

from backend.config import DATA_DIR  # noqa: E402
from backend.services.overture_local import ATTRIBUTION, norm_name  # noqa: E402

# (西, 南, 東, 北)。本島與澎湖的框不含對岸；金門、馬祖的框會碰到福建沿海，只收地址國別是 TW 的店。
AREAS = [
    ("本島", (119.90, 21.85, 122.10, 25.35), False),
    ("澎湖", (119.30, 23.10, 119.75, 23.80), False),
    ("金門", (118.18, 24.36, 118.50, 24.56), True),
    ("馬祖", (119.85, 25.90, 120.55, 26.40), True),
]
FOOD_TOP = "food_and_drink"


def _names(row: dict) -> list[str]:
    out = []
    names = row.get("names") or {}
    out.append(names.get("primary") or "")
    common = names.get("common")
    if isinstance(common, dict):
        out.extend(common.values())
    elif isinstance(common, list):  # pyarrow map -> list of (key, value)
        out.extend(v for _, v in common)
    brand = ((row.get("brand") or {}).get("names") or {}).get("primary")
    if brand:
        out.append(brand)
    seen, res = set(), []
    for n in out:
        k = norm_name(n or "")
        if k and k not in seen:
            seen.add(k)
            res.append(k)
    return res


def extract(release: str | None) -> tuple[list[list], str]:
    from overturemaps import core

    release = release or core.get_latest_release()
    rows: list[list] = []
    seen: set[str] = set()
    cols = ["id", "names", "brand", "addresses", "taxonomy", "operating_status", "bbox"]
    for label, bbox, tw_only in AREAS:
        t0 = time.time()
        reader = core.record_batch_reader("place", bbox=bbox, release=release)
        if reader is None:
            raise RuntimeError(f"{label}：讀不到 Overture 資料")
        kept = 0
        for batch in reader:
            for row in batch.select(cols).to_pylist():
                hier = ((row.get("taxonomy") or {}).get("hierarchy")) or []
                if hier and hier[0] != FOOD_TOP:
                    continue  # 沒有分類的也收（有些餐廳缺分類），只拿來比對
                if row["id"] in seen:
                    continue
                if tw_only:
                    countries = {(a or {}).get("country") for a in row.get("addresses") or []}
                    if "TW" not in countries:
                        continue
                names = _names(row)
                b = row.get("bbox") or {}
                if not names or b.get("ymin") is None:
                    continue
                seen.add(row["id"])
                lat = round((b["ymin"] + b["ymax"]) / 2, 6)
                lon = round((b["xmin"] + b["xmax"]) / 2, 6)
                status = row.get("operating_status") or ""
                rows.append([lat, lon, names, status] if status and status != "open" else [lat, lon, names])
                kept += 1
        print(f"{label}：{kept} 家（{time.time() - t0:.0f} 秒）", flush=True)
    return rows, release


def write(rows: list[list], out: Path, release: str) -> None:
    """Line format (format 2): first line = metadata JSON, then "lat\tlon\tstatus\tname\x1fname" per shop,
    so the server can load it line by line without holding the whole file as JSON."""
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "format": 2,
        "attribution": ATTRIBUTION,
        "license": "CDLA-Permissive-2.0",
        "release": release,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    tmp = out.with_suffix(".gz.part")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as fh:
        fh.write(json.dumps(meta, ensure_ascii=False) + "\n")
        for row in rows:
            names = [n.replace("\t", "").replace("\n", "").replace("\x1f", "") for n in row[2]]
            names = [n for n in names if n]
            if not names:
                continue
            status = row[3] if len(row) > 3 and row[3] else ""
            fh.write(f"{row[0]}\t{row[1]}\t{status}\t{chr(31).join(names)}\n")
    os.replace(tmp, out)
    print(f"已寫入 {out}（{out.stat().st_size / 1e6:.1f} MB，{len(rows)} 家，release {release}）")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=Path(DATA_DIR) / "overture_food_tw.json.gz")
    ap.add_argument("--release", help="Overture release（預設最新）")
    ap.add_argument("--if-older-than-days", type=float, default=0.0, help="輸出檔比這個天數新就不做事")
    args = ap.parse_args(argv)

    if args.if_older_than_days and args.out.exists():
        age_days = (time.time() - args.out.stat().st_mtime) / 86400
        if age_days < args.if_older_than_days:
            print(f"{args.out.name} 才 {age_days:.1f} 天，不重建")
            return 0
    rows, release = extract(args.release)
    if len(rows) < 10000:  # 防呆：資料異常時不覆蓋舊檔
        print(f"只取到 {len(rows)} 家，資料可能異常，不覆蓋輸出檔", file=sys.stderr)
        return 2
    write(rows, args.out, release)
    return 0


if __name__ == "__main__":
    sys.exit(main())
