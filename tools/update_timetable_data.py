"""把 build_transit_data.py 的輸出放進 backend/data（公車班表、捷運首末班、新車站）。

用法：py tools/update_timetable_data.py <build_transit_data.py 的輸出資料夾>
- 公車／公路客運班表：複製到 backend/data/timetable/
- 捷運：首末班與班距寫成 backend/data/timetable/metro.json.gz；
  mrt_stations.json 只補上新車站，mrt_travel_times.json 更新官方站間與轉乘時間。
"""
import gzip
import json
import shutil
import sys
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "backend" / "data"
# TDX operator -> system shown in the app. 環狀線 and 三鶯線 are run by 新北捷運 but belong to the Taipei network.
SYSTEM = {"NTMC": "TRTC"}
LINE = {("TMRT", "G"): "G_TM", ("KRTC", "R"): "KR_R", ("KRTC", "O"): "KR_O", ("KLRT", "C"): "KL_C"}
COLOR = {"LB": "#79bde8", "V": "#d0607a", "K": "#a08c4a", "R": "#e3002c"}


def prefix(code: str) -> str:
    return "".join(c for c in code if c.isalpha() and c.isupper())


def main() -> None:
    src = Path(sys.argv[1])
    out = DATA / "timetable"
    out.mkdir(parents=True, exist_ok=True)
    for f in sorted(src.glob("bus_*.json.gz")):
        shutil.copyfile(f, out / f.name)
    m = json.loads(gzip.decompress((src / "metro.json.gz").read_bytes()))

    st_path = DATA / "mrt_stations.json"
    stations = json.loads(st_path.read_text(encoding="utf-8"))
    known = {(s, c["code"]) for s, rows in stations.items() for r in rows for c in r["codes"]}
    added = []
    for _, op, code, name, lat, lon, *_ in m["stations"]:
        sys_id = SYSTEM.get(op, op)
        if (sys_id, code) in known:
            continue
        line = LINE.get((op, prefix(code)), prefix(code.rstrip("ABab")))
        if line not in COLOR:
            print("略過（不認得路線）", op, code, name)
            continue
        stations.setdefault(sys_id, []).append(
            {"uid": code, "name": name, "lat": lat, "lon": lon,
             "codes": [{"code": code, "line": line, "color": COLOR[line]}]}
        )
        added.append(f"{code} {name}")
    st_path.write_text(json.dumps(stations, ensure_ascii=False, indent=2), encoding="utf-8")

    tt_path = DATA / "mrt_travel_times.json"
    times = json.loads(tt_path.read_text(encoding="utf-8"))
    for op, a, b, sec, _ in m["hops"]:
        sys_id = SYSTEM.get(op, op)
        if sys_id != "KLRT":  # every station pair of the light-rail loop; neighbours are estimated by distance
            times["hop_seconds"].setdefault(sys_id, {})[f"{a}>{b}"] = sec
    for op, a, b, minutes in m["transfers"]:
        if SYSTEM.get(op, op) == "TRTC":
            times["trtc_transfer_walk_min"][f"{a}>{b}"] = float(minutes)
    tt_path.write_text(json.dumps(times, ensure_ascii=False, indent=2), encoding="utf-8")

    slim = {
        "generatedAt": m["generatedAt"], "source": m["source"],
        "firstLast": [[SYSTEM.get(r[0], r[0]), *r[2:]] for r in m["firstLast"]],
        "headways": [[SYSTEM.get(r[0], r[0]), LINE.get((r[0], r[1]), r[1]), *r[2:]] for r in m["headways"]],
    }
    raw = json.dumps(slim, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (out / "metro.json.gz").write_bytes(gzip.compress(raw, 9, mtime=0))
    print("新增車站：", "、".join(added) or "無")
    print("班表檔：", len(list(out.glob("*.gz"))), "個，", sum(f.stat().st_size for f in out.glob("*.gz")) // 1024, "KB")


if __name__ == "__main__":
    main()
