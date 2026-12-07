"""Call a running local server's trip planner and print each plan compactly.

Start the app first (start_local.bat), then:  python tools/plan_probe.py [http://localhost:8080]
If APP_ACCESS_PIN is set, export it as an env var PIN so the request is authorised.
"""

import json
import os
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
TRIPS = {
    "捷運台北車站 -> 捷運市政府站": (25.0463, 121.5175, 25.0412, 121.5652),
    "板橋車站 -> 捷運南港展覽館站": (25.0143, 121.4635, 25.0553, 121.6175),
    # Outside Greater Taipei (city_transit_service)
    "高雄車站 -> 駁二": (22.6394, 120.3025, 22.6197, 120.2818),
    "台中車站 -> 逢甲": (24.1372, 120.6869, 24.1790, 120.6460),
    "台南車站 -> 安平古堡": (22.9971, 120.2126, 23.0015, 120.1606),
    "桃園車站 -> 高鐵桃園站": (24.9890, 121.3134, 25.0128, 121.2149),
    # Bus-only counties
    "新竹車站 -> 清華大學": (24.8016, 120.9716, 24.7961, 120.9967),
    "基隆車站 -> 和平島": (25.1316, 121.7401, 25.1590, 121.7650),
    "屏東車站 -> 長治": (22.6697, 120.4862, 22.6770, 120.5300),
}
ONLY = [a for a in sys.argv[2:]]  # optional name filters, e.g. 高雄 台中
HEADERS = {"X-App-Pin": os.environ["PIN"]} if os.getenv("PIN") else {}


def get(url: str, timeout: int = 120) -> dict:
    req = urllib.request.Request(url, headers=HEADERS)
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


for _ in range(40):  # wait for the bus data warm-up
    try:
        get(f"{BASE}/api/health", timeout=10)
        break
    except Exception:
        time.sleep(2)

for label, (fl, fo, tl, to) in TRIPS.items():
    if ONLY and not any(k in label for k in ONLY):
        continue
    t = time.time()
    data = get(f"{BASE}/api/transit/plan?from_lat={fl}&from_lon={fo}&to_lat={tl}&to_lon={to}&priority=fastest")
    print(f"\n=== {label}  ({time.time() - t:.1f}s, {len(data.get('plans', []))} plans)")
    for i, p in enumerate(data.get("plans", []), 1):
        legs = []
        for leg in p["legs"]:
            if leg["type"] == "walk":
                legs.append(f"走{leg['distance_m']}m")
            elif leg["type"] == "bus_pole":
                best = leg["routes"][0] if leg["routes"] else {}
                eta = (best.get("eta") or {}).get("label", "")
                legs.append(f"[{leg['pole']['name']}] " + "/".join(r["route_name"] for r in leg["routes"][:6]) + f"（{eta}・等{leg['wait_min']}分）")
            elif leg["type"] == "mrt":
                lines = "+".join(sg.get("badge") or sg["line"] for sg in leg.get("segments") or [])
                legs.append(f"捷運{lines} {leg['from_station']['name']}->{leg['to_station']['name']}")
        print(f"{i}. {p['total_min']}分 轉{p['transfers']} {p['kind_label']} :: " + " > ".join(legs))
