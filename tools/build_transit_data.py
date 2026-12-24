"""把 TDX 原始檔整理成全台公車班表、捷運首末班與高鐵資料（免費開放資料）。

用法：py tools/build_transit_data.py <TDX 原始檔資料夾> <輸出資料夾>
原始檔是 TDX 各資料集的 JSON（gzip），檔名如 sor_Taichung.json.gz、sch_Taichung.json.gz。
輸出：bus_<縣市>.json.gz、metro.json.gz、thsr.json.gz、說明.json
之後執行 tools/update_timetable_data.py <輸出資料夾> 放進 backend/data。
資料來源：交通部 TDX 運輸資料流通服務平臺。
"""
import datetime
import gzip
import json
import re
import sys
from collections import Counter
from pathlib import Path

RAW, OUT = Path(sys.argv[1]), Path(sys.argv[2])
CITIES = {
    "Taoyuan": "桃園市", "Taichung": "臺中市", "Tainan": "臺南市", "Kaohsiung": "高雄市",
    "Keelung": "基隆市", "Hsinchu": "新竹市", "HsinchuCounty": "新竹縣", "MiaoliCounty": "苗栗縣",
    "ChanghuaCounty": "彰化縣", "NantouCounty": "南投縣", "YunlinCounty": "雲林縣", "Chiayi": "嘉義市",
    "ChiayiCounty": "嘉義縣", "PingtungCounty": "屏東縣", "YilanCounty": "宜蘭縣", "HualienCounty": "花蓮縣",
    "TaitungCounty": "臺東縣", "PenghuCounty": "澎湖縣", "KinmenCounty": "金門縣",
    "LienchiangCounty": "連江縣", "InterCity": "公路客運",
}
SYSTEMS = {
    "TRTC": "台北捷運", "NTMC": "新北捷運", "TYMC": "桃園機場捷運", "TMRT": "台中捷運",
    "KRTC": "高雄捷運", "KLRT": "高雄輕軌", "NTDLRT": "淡海輕軌", "NTALRT": "安坑輕軌",
}
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "NationalHolidays"]
SKIP_ROUTE = ("測試", "公車式小黃", "預約")
TIME = re.compile(r"^\d{1,2}:\d{2}")


def load(name):
    f = RAW / f"{name}.json.gz"
    if not f.exists():
        return []
    d = json.loads(gzip.decompress(f.read_bytes()))
    if isinstance(d, dict):
        d = max((v for v in d.values() if isinstance(v, list)), key=len, default=[])
    return d


def zh(v):
    return ((v or {}).get("Zh_tw") or "").strip() if isinstance(v, dict) else str(v or "").strip()


def days(sd):
    """Mon=1, Tue=2 ... Sun=64, national holidays=128. No service-day info means every day."""
    if not sd:
        return 255
    mask = sum(1 << i for i, d in enumerate(DAYS) if sd.get(d))
    if "NationalHolidays" not in sd and mask & 64:
        mask |= 128  # most counties publish no holiday flag: treat a holiday like a Sunday
    return mask or 255


def hhmm(t):
    m = TIME.match(str(t or ""))
    return m.group(0).zfill(5) if m else ""


def pos(p):
    lat, lon = (p or {}).get("PositionLat"), (p or {}).get("PositionLon")
    ok = lat and lon and 21.5 <= lat <= 26.6 and 117.9 <= lon <= 122.3
    return (round(lat, 5), round(lon, 5)) if ok else None


def build_bus(city):
    sched = {}
    for r in load(f"sch_{city}"):
        key = (r.get("SubRouteUID") or r.get("RouteUID"), r.get("Direction") or 0)
        t, f = sched.setdefault(key, (set(), set()))
        for row in r.get("Timetables") or []:
            st = sorted(row.get("StopTimes") or [], key=lambda s: s.get("StopSequence") or 0)
            dep = hhmm((st[0].get("DepartureTime") or st[0].get("ArrivalTime")) if st else "")
            if dep:
                t.add((dep, days(row.get("ServiceDay"))))
        for row in r.get("Frequencys") or []:
            a, b, hi = hhmm(row.get("StartTime")), hhmm(row.get("EndTime")), row.get("MaxHeadwayMins")
            lo = row.get("MinHeadwayMins") or hi
            if a and b and (hi or lo):
                f.add((a, b, lo or hi, hi or lo, days(row.get("ServiceDay"))))
    info = {}
    for r in load(f"route_{city}"):
        price = (r.get("TicketPriceDescriptionZh") or "").strip()
        for s in r.get("SubRoutes") or [{}]:
            info[(s.get("SubRouteUID") or r.get("RouteUID"), s.get("Direction") or 0)] = (
                hhmm(s.get("FirstBusTime")), hhmm(s.get("LastBusTime")), price[:60])
    ix, stops, routes, seen = {}, [], [], set()
    for r in load(f"sor_{city}"):
        uid = r.get("SubRouteUID") or r.get("RouteUID")
        d = r.get("Direction") or 0
        name, sub = zh(r.get("RouteName")), zh(r.get("SubRouteName"))
        if not uid or (uid, d) in seen or any(k in name + sub for k in SKIP_ROUTE):
            continue
        seq, no_on, no_off = [], [], []
        for s in sorted(r.get("Stops") or [], key=lambda s: s.get("StopSequence") or 0):
            sid, p = s.get("StopUID"), pos(s.get("StopPosition"))
            if not sid or not p:
                continue
            if sid not in ix:
                ix[sid] = len(stops)
                stops.append([sid, zh(s.get("StopName")) or sid, *p])
            if s.get("StopBoarding") == -1:
                no_on.append(len(seq))
            elif s.get("StopBoarding") == 1:
                no_off.append(len(seq))
            seq.append(ix[sid])
        if len(seq) < 2:
            continue
        seen.add((uid, d))
        item = {"id": uid, "route": r.get("RouteUID") or uid, "n": name, "d": d, "s": seq}
        if sub and sub != name:
            item["sn"] = sub
        if no_on:
            item["nb"] = no_on
        if no_off:
            item["na"] = no_off
        t, f = sched.get((uid, d), (set(), set()))
        if t:
            item["t"] = [list(x) for x in sorted(t)]
        if f:
            item["f"] = [list(x) for x in sorted(f)]
        first, last, price = info.get((uid, d), ("", "", ""))
        if first or last:
            item["fl"] = [first, last]
        if price:
            item["p"] = price
        routes.append(item)
    return {"city": city, "name": CITIES[city], "stops": stops, "routes": routes}


def build_metro():
    out = {"systems": SYSTEMS, "stations": [], "hops": [], "transfers": [], "firstLast": [], "headways": []}
    known = set()
    for op in SYSTEMS:
        for s in load(f"metro_Station_{op}"):
            p, code = pos(s.get("StationPosition")), s.get("StationID")
            uid = f"{op}-{code}"
            if p and code and uid not in known:
                known.add(uid)
                out["stations"].append([uid, op, code, zh(s.get("StationName")), *p, (s.get("StationAddress") or "")[:60]])
    names = {s[0]: s[3] for s in out["stations"]}
    for op in SYSTEMS:
        best = {}
        for r in load(f"metro_S2STravelTime_{op}"):
            for h in r.get("TravelTimes") or []:
                a, b, run = h.get("FromStationID"), h.get("ToStationID"), h.get("RunTime") or 0
                sec = run + (h.get("StopTime") or 0)
                if not a or not b or run <= 0 or f"{op}-{a}" not in known or f"{op}-{b}" not in known:
                    continue
                if (a, b) not in best or sec < best[(a, b)][0]:
                    best[(a, b)] = (sec, r.get("LineID") or "", r.get("TrainType") or 0)
        out["hops"] += [[op, a, b, v[0], v[1]] for (a, b), v in best.items()]
        for r in load(f"metro_LineTransfer_{op}"):
            a, b = r.get("FromStationID"), r.get("ToStationID")
            if a and b:
                out["transfers"].append([op, a, b, r.get("TransferTime") or 4])
        for r in load(f"metro_FirstLastTimetable_{op}"):
            a, dest, dest_name = r.get("StationID"), r.get("DestinationStaionID"), zh(r.get("DestinationStationName"))
            if a == dest:  # 官方把小碧潭支線（G03 七張、G03A 小碧潭）的終點寫成自己
                dest = a[:-1] if a.endswith("A") else a + "A"
                dest_name = names.get(f"{op}-{dest}", "")
            out["firstLast"].append([op, r.get("LineID"), a, dest, dest_name, hhmm(r.get("FirstTrainTime")),
                                     hhmm(r.get("LastTrainTime")), days(r.get("ServiceDay"))])
        for r in load(f"metro_Frequency_{op}"):
            for h in r.get("Headways") or []:
                out["headways"].append([op, r.get("LineID"), hhmm(h.get("StartTime")), hhmm(h.get("EndTime")),
                                        h.get("MinHeadwayMins"), h.get("MaxHeadwayMins"), days(r.get("ServiceDay"))])
    return out


def build_thsr():
    st = [[s["StationID"], zh(s.get("StationName")), *pos(s.get("StationPosition"))] for s in load("thsr_station")]
    trains = []
    for r in load("thsr_general"):
        g = r.get("GeneralTimetable") or r
        inf = g.get("GeneralTrainInfo") or {}
        trains.append({"no": inf.get("TrainNo"), "d": inf.get("Direction"), "days": days(g.get("ServiceDay")),
                       "s": [[s.get("StationID"), hhmm(s.get("ArrivalTime")), hhmm(s.get("DepartureTime"))]
                             for s in sorted(g.get("StopTimes") or [], key=lambda s: s.get("StopSequence") or 0)]})
    fares = {}
    for r in load("thsr_fare"):
        for f in r.get("Fares") or []:
            if f.get("TicketType") == 1 and f.get("FareClass") == 1 and f.get("CabinClass") in (1, 2, 3):
                key = f"{r['OriginStationID']}-{r['DestinationStationID']}"
                fares.setdefault(key, {})[{1: "標準", 2: "商務", 3: "自由"}[f["CabinClass"]]] = f.get("Price")
    return {"stations": st, "trains": trains, "fares": fares}


def save(name, d):
    raw = json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    (OUT / name).write_bytes(gzip.compress(raw, 9, mtime=0))
    return {"file": name, "gzipBytes": (OUT / name).stat().st_size, "jsonBytes": len(raw)}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    today, files = datetime.date.today().isoformat(), []
    for city in CITIES:
        d = {"generatedAt": today, "source": "交通部 TDX", **build_bus(city)}
        if d["routes"]:
            timed = sum("t" in r or "f" in r for r in d["routes"])
            files.append({**save(f"bus_{city}.json.gz", d), "name": d["name"], "stops": len(d["stops"]),
                          "routes": len(d["routes"]), "routesWithTimes": timed})
    m = {"generatedAt": today, "source": "交通部 TDX", **build_metro()}
    if m["stations"]:
        files.append({**save("metro.json.gz", m), "stations": dict(Counter(s[1] for s in m["stations"])),
                      "hops": dict(Counter(h[0] for h in m["hops"]))})
    t = {"generatedAt": today, "source": "交通部 TDX", **build_thsr()}
    if t["trains"]:
        files.append({**save("thsr.json.gz", t), "stations": len(t["stations"]), "trains": len(t["trains"]),
                      "fares": len(t["fares"])})
    (OUT / "說明.json").write_text(json.dumps({"generatedAt": today, "files": files}, ensure_ascii=False, indent=1), "utf8")
    for f in files:
        print(json.dumps(f, ensure_ascii=False))


if __name__ == "__main__":
    main()
