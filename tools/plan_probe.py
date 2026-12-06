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
}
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
    t = time.time()
    data = get(f"{BASE}/api/transit/plan?from_lat={fl}&from_lon={fo}&to_lat={tl}&to_lon={to}&priority=fastest")
    print(f"\n=== {label}  ({time.time() - t:.1f}s, {len(data.get('plans', []))} plans)")
    for i, p in enumerate(data.get("plans", []), 1):
        legs = []
        for leg in p["legs"]:
            if leg["type"] == "walk":
                legs.append(f"走{leg['distance_m']}m")
            elif leg["type"] == "bus_pole":
                legs.append(f"[{leg['pole']['name']}] " + "/".join(r["route_name"] for r in leg["routes"][:6]))
            elif leg["type"] == "mrt":
                legs.append(f"捷運 {leg['from_station']['name']}->{leg['to_station']['name']}")
        print(f"{i}. {p['total_min']}分 轉{p['transfers']} {p['kind_label']} :: " + " > ".join(legs))
