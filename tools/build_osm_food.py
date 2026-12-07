"""建立本機台灣餐飲店家資料（OpenStreetMap）。

從 Geofabrik 下載台灣 PBF（約 330MB，每天更新），用 pyosmium 取出有店名的餐飲 POI
（node 與 way 的中心點），寫成 backend/data/osm_food_tw.json.gz，給美食 OSM 備援與店家補充資料用，
不必再依賴常常掛掉的公開 Overpass 伺服器。

只有建置時需要 osmium（requirements-tools.txt），雲端執行時只讀產生的 .json.gz。

用法：
    .venv\\Scripts\\python.exe tools\\build_osm_food.py            # 下載（PBF 超過 1 天才重抓）＋建置
    .venv\\Scripts\\python.exe tools\\build_osm_food.py --pbf X.pbf  # 用現有 PBF，不下載
    .venv\\Scripts\\python.exe tools\\build_osm_food.py --if-older-than-days 7  # 輸出檔夠新就不做事

資料 © OpenStreetMap contributors，ODbL 1.0 授權（https://www.openstreetmap.org/copyright）。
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
sys.path.insert(0, str(ROOT / "backend"))

PBF_URL = "https://download.geofabrik.de/asia/taiwan-latest.osm.pbf"
FOOD_AMENITIES = {"restaurant", "cafe", "fast_food", "food_court", "ice_cream", "bakery", "bar", "pub"}
FOOD_SHOPS = {"bakery", "pastry", "confectionery", "tea", "beverages"}
# 輸出欄位順序（每家一列，省空間）；backend/services/osm_local.py 依此讀取。
FIELDS = [
    "type", "id", "lat", "lon", "name", "amenity", "cuisine",
    "addr:street", "addr:housenumber", "opening_hours",
    "diet:vegetarian", "diet:vegan", "website", "contact:website",
    "shop", "name:zh", "brand",
]
TAG_FIELDS = FIELDS[4:]
ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright)"


def _default_paths() -> tuple[Path, Path]:
    from config import DATA_DIR, LOCAL_CACHE_DIR  # noqa: E402
    return Path(LOCAL_CACHE_DIR) / "osm" / "taiwan-latest.osm.pbf", Path(DATA_DIR) / "osm_food_tw.json.gz"


def download(pbf: Path, max_age_hours: float = 20.0) -> Path:
    if pbf.exists() and time.time() - pbf.stat().st_mtime < max_age_hours * 3600:
        print(f"使用現有 PBF：{pbf}")
        return pbf
    import requests

    pbf.parent.mkdir(parents=True, exist_ok=True)
    tmp = pbf.with_suffix(".pbf.part")
    print(f"下載 {PBF_URL} …")
    with requests.get(PBF_URL, stream=True, timeout=(15, 120),
                      headers={"User-Agent": "tw-transit-food/1.0 (osm food extract)"}) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last = time.time()
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                fh.write(chunk)
                done += len(chunk)
                if time.time() - last > 10:
                    last = time.time()
                    pct = f"{done * 100 / total:.0f}%" if total else ""
                    print(f"  {done >> 20} MB {pct}", flush=True)
    if total and tmp.stat().st_size != total:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("下載不完整")
    os.replace(tmp, pbf)
    return pbf


def _wanted(tags) -> bool:
    return bool(tags.get("name")) and (
        tags.get("amenity") in FOOD_AMENITIES or tags.get("shop") in FOOD_SHOPS
    )


def extract(pbf: Path) -> list[list]:
    import osmium
    from osmium.filter import IdFilter, KeyFilter

    rows: list[list] = []
    ways: list[tuple[int, list[int], dict]] = []
    t0 = time.time()
    # 第 1 輪：有 amenity／shop 的 node 直接收；way 先記節點編號
    for obj in osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY).with_filter(
        KeyFilter("amenity", "shop")
    ):
        tags = obj.tags
        if not _wanted(tags):
            continue
        tag_vals = [tags.get(k) or None for k in TAG_FIELDS]
        if obj.is_node():
            if not obj.location.valid():
                continue
            rows.append(["node", obj.id, round(obj.location.lat, 6), round(obj.location.lon, 6), *tag_vals])
        else:
            refs = [n.ref for n in obj.nodes]
            if refs:
                ways.append((obj.id, refs, tag_vals))
    print(f"第 1 輪：{len(rows)} 個點、{len(ways)} 個 way（{time.time() - t0:.0f} 秒）", flush=True)

    # 第 2 輪：只讀 way 用到的節點座標，算中心點（不在記憶體放全台節點索引）
    need = {ref for _, refs, _ in ways for ref in refs}
    coords: dict[int, tuple[float, float]] = {}
    if need:
        for node in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(IdFilter(need)):
            if node.location.valid():
                coords[node.id] = (node.location.lat, node.location.lon)
    for wid, refs, tag_vals in ways:
        pts = [coords[r] for r in dict.fromkeys(refs) if r in coords]
        if not pts:
            continue
        lat = sum(p[0] for p in pts) / len(pts)
        lon = sum(p[1] for p in pts) / len(pts)
        rows.append(["way", wid, round(lat, 6), round(lon, 6), *tag_vals])
    print(f"第 2 輪完成：共 {len(rows)} 家（{time.time() - t0:.0f} 秒）", flush=True)
    return rows


def write(rows: list[list], out: Path, source_ts: float | None) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format": 1,
        "attribution": ATTRIBUTION,
        "license": "ODbL-1.0",
        "source": PBF_URL,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_time": (datetime.fromtimestamp(source_ts, timezone.utc).isoformat(timespec="seconds")
                        if source_ts else None),
        "fields": FIELDS,
        "rows": rows,
    }
    tmp = out.with_suffix(".gz.part")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, out)
    print(f"已寫入 {out}（{out.stat().st_size / 1e6:.1f} MB）")


def main(argv=None) -> int:
    default_pbf, default_out = _default_paths()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pbf", type=Path, help="使用現有 PBF，不下載")
    ap.add_argument("--out", type=Path, default=default_out)
    ap.add_argument("--if-older-than-days", type=float, default=0.0,
                    help="輸出檔比這個天數新就不做事（家裡主機每週自動重建用）")
    ap.add_argument("--keep-pbf", action="store_true", help="建置完保留下載的 PBF（預設刪掉省空間）")
    args = ap.parse_args(argv)

    if args.if_older_than_days and args.out.exists():
        age_days = (time.time() - args.out.stat().st_mtime) / 86400
        if age_days < args.if_older_than_days:
            print(f"{args.out.name} 才 {age_days:.1f} 天，不重建")
            return 0
    pbf = args.pbf or download(default_pbf)
    rows = extract(pbf)
    if len(rows) < 1000:  # 防呆：資料異常時不覆蓋舊檔
        print(f"只取到 {len(rows)} 家，資料可能異常，不覆蓋輸出檔", file=sys.stderr)
        return 2
    write(rows, args.out, pbf.stat().st_mtime)
    if not args.pbf and not args.keep_pbf:
        pbf.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
