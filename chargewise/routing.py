"""Real road distance and drive time (OSRM), for the few stations that matter.

One OSRM `table` request gives road km and free-flow minutes from the car to up to N stations. Used for the
nearest candidates in live mode; everything else (and any failure) uses the straight-line x road-factor
estimate. Results are cached per ~100 m car position for 2 minutes, so a moving car makes at most one call
every few seconds. Set OSRM_URL to your own server for production (the public demo server is rate-limited).
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Dict, Optional, Sequence, Tuple

OSRM_URL = os.environ.get("OSRM_URL", "https://router.project-osrm.org").rstrip("/")
OSRM_TIMEOUT_S = float(os.environ.get("OSRM_TIMEOUT_S", "4"))
MAX_DESTINATIONS = 12
CACHE_TTL_S = 120
_cache: Dict[Tuple, Tuple[float, Dict[str, Tuple[float, float]]]] = {}
_lock = threading.Lock()


def _fetch(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "chargewise/2.0 (EV charging demo)"})
    with urllib.request.urlopen(req, timeout=OSRM_TIMEOUT_S) as r:
        return json.loads(r.read().decode())


def road_table(origin: Tuple[float, float], stations: Sequence[Dict]) -> Tuple[Dict[str, Tuple[float, float]], Optional[str]]:
    """{station id: (road km, free-flow minutes)} for up to MAX_DESTINATIONS stations, plus a warning or None."""
    stations = list(stations)[:MAX_DESTINATIONS]
    if not stations:
        return {}, None
    key = (round(origin[0], 3), round(origin[1], 3), tuple(s["id"] for s in stations))
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_S:
            return hit[1], None
    coords = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in [origin] + [(s["lat"], s["lng"]) for s in stations])
    url = f"{OSRM_URL}/table/v1/driving/{coords}?sources=0&annotations=distance,duration"
    try:
        try:
            j = _fetch(url)
        except (OSError, ValueError):     # one quick retry: the public server drops the odd request
            time.sleep(0.3)
            j = _fetch(url)
        if j.get("code") != "Ok":
            raise ValueError(j.get("code"))
        out: Dict[str, Tuple[float, float]] = {}
        for s, dist, dur in zip(stations, j["distances"][0][1:], j["durations"][0][1:]):
            if dist is not None and dur is not None:
                out[s["id"]] = (dist / 1000, dur / 60)
    except Exception as e:  # noqa: BLE001 - fall back to estimates
        return {}, f"Road routing unavailable ({type(e).__name__}); distances are estimates."
    with _lock:
        _cache[key] = (now, out)
    return out, None


# ── Trip routing (OSRM route + detour table), through chargewise.net for caching/retries/circuit breaker ──
from typing import List  # noqa: E402

from . import net  # noqa: E402
from .geo import haversine_km  # noqa: E402

ROUTE_TTL_S = 1800
CITY_TRAFFIC = 0.8        # OSRM's free-flow speeds are optimistic in Indian city traffic
STRAIGHT_FACTOR = 1.25    # road km per straight km when no router is available


def _route_from_osrm(j: Dict) -> Dict:
    r = j["routes"][0]
    pts = [(lat, lng) for lng, lat in r["geometry"]["coordinates"]]
    dist, dur = [], []
    for leg in r["legs"]:
        a = leg.get("annotation") or {}
        dist += [d / 1000 for d in a.get("distance", [])]
        dur += list(a.get("duration", []))
    if len(dist) != len(pts) - 1:       # no annotations: spread the totals evenly by geometry
        seg = [haversine_km(a, b) for a, b in zip(pts, pts[1:])]
        tot = sum(seg) or 1.0
        dist = [x * r["distance"] / 1000 / tot for x in seg]
        dur = [x * r["duration"] / tot * 1000 for x in dist]
    speeds = [min(140.0, max(5.0, d / (t / 3600))) if t > 0 else 50.0 for d, t in zip(dist, dur)]
    return {"points": pts, "dist_km": dist, "speed_kmh": speeds, "source": "osrm", "steps": steps_from_osrm(r)}


def _ord(n: int) -> str:
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")


def step_text(m: Dict, name: str, ref: str, dest: str = "") -> str:
    """Plain-English turn instruction for one OSRM maneuver, like Google Maps."""
    t, mod = m.get("type", ""), (m.get("modifier") or "").replace("sharp ", "sharp ").strip()
    road = name or ref
    on = f" onto {road}" if road else ""
    side = mod if mod in ("left", "right") else ""
    if t == "depart":
        return f"Head {_compass(m.get('bearing_after', 0))}" + (f" on {road}" if road else "")
    if t == "arrive":
        return "Arrive at " + (dest or "your destination") + (f", on the {side}" if side else "")
    if t in ("roundabout", "rotary", "roundabout turn"):
        n = m.get("exit")
        return f"At the roundabout, take the {_ord(n)} exit{on}" if n else f"Go through the roundabout{on}"
    if t == "exit roundabout" or t == "exit rotary":
        return f"Exit the roundabout{on}"
    if t in ("merge",):
        return f"Merge{(' ' + mod) if mod else ''}{on}"
    if t in ("on ramp",):
        return f"Take the ramp{(' on the ' + side) if side else ''}{on}"
    if t in ("off ramp",):
        return f"Take the exit{(' on the ' + side) if side else ''}{on}"
    if t == "fork":
        return f"Keep {side or 'straight'} at the fork{on}"
    if t == "end of road":
        return f"At the end of the road, turn {side or mod}{on}"
    if mod in ("uturn",):
        return f"Make a U-turn{on}"
    if mod == "straight" or not mod:
        return f"Continue straight{on}" if t != "new name" else f"Continue{on}"
    if t in ("continue", "new name") and mod.startswith("slight"):
        return f"Keep {side or mod.split()[-1]}{on}"
    return f"Turn {mod}{on}"


def _compass(b: float) -> str:
    return ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"][int((b + 22.5) % 360 // 45)]


def steps_from_osrm(r: Dict) -> List[Dict]:
    """Turn-by-turn list: where each maneuver is (lat,lng and km from the start), what to do, and how far
    the stretch after it runs. Tiny 'new name' steps are folded into the one before."""
    out: List[Dict] = []
    at = 0.0
    legs = r.get("legs") or []
    for li, leg in enumerate(legs):
        for st in leg.get("steps") or []:
            m = st.get("maneuver") or {}
            t = m.get("type", "")
            if t == "arrive" and li < len(legs) - 1:
                t, text = "waypoint", "Arrive at your charging stop"
            elif t == "depart" and li > 0:
                at += st.get("distance", 0) / 1000
                continue
            else:
                text = step_text(m, st.get("name", ""), st.get("ref", ""))
            km = st.get("distance", 0) / 1000
            lng, lat = (m.get("location") or [0, 0])[:2]
            if out and (t in ("exit roundabout", "exit rotary") or
                        (t in ("new name", "continue") and m.get("modifier") in (None, "straight"))):
                out[-1]["km"] = round(out[-1]["km"] + km, 3); at += km
                continue
            out.append({"text": text, "type": t, "modifier": m.get("modifier") or "", "road": st.get("name") or st.get("ref") or "",
                        "lat": round(lat, 6), "lng": round(lng, 6), "at_km": round(at, 3), "km": round(km, 3),
                        "min": round(st.get("duration", 0) / 60, 1)})
            at += km
    return out


def straight_route(a: Tuple[float, float], b: Tuple[float, float]) -> Dict:
    """Fallback when no router answers: a densified straight line, stretched to typical road length."""
    n = max(2, int(haversine_km(a, b) / 2))
    pts = [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]
    dist = [haversine_km(p, q) * STRAIGHT_FACTOR for p, q in zip(pts, pts[1:])]
    return {"points": pts, "dist_km": dist, "speed_kmh": [55.0] * len(dist), "source": "estimate"}


def _turn_deg(a, b, c) -> float:
    """Heading change at b (degrees) for the path a → b → c."""
    import math
    k = math.cos(math.radians(b[0]))
    h1 = math.atan2(b[0] - a[0], (b[1] - a[1]) * k)
    h2 = math.atan2(c[0] - b[0], (c[1] - b[1]) * k)
    d = abs(math.degrees(h2 - h1)) % 360
    return 360 - d if d > 180 else d


def compact(route: Dict, step_km: float = 0.12, max_points: int = 5000) -> Dict:
    """Merge tiny segments so the route is light enough to send to the browser and back (keeps speeds).
    Bends are kept (any turn over 12°), so the drawn line and the simulated drive follow the road instead of
    cutting across corners; only long straight stretches are thinned."""
    pts_in = route["points"]
    total = sum(route["dist_km"])
    step = max(step_km, total / max_points)
    min_bend_km = max(0.005, total / max_points / 2)
    n = len(pts_in)
    while True:
        pts, dist, spd = [pts_in[0]], [], []
        acc_d = acc_t = 0.0
        for i, (p, d, s) in enumerate(zip(pts_in[1:], route["dist_km"], route["speed_kmh"]), start=1):
            acc_d += d; acc_t += d / max(s, 1.0)
            bend = i < n - 1 and acc_d >= min_bend_km and _turn_deg(pts[-1], p, pts_in[i + 1]) > 3
            if acc_d >= step or bend:
                pts.append(p); dist.append(acc_d); spd.append(acc_d / acc_t if acc_t else 50.0)
                acc_d = acc_t = 0.0
        if acc_d > 0 or len(pts) == 1:
            pts.append(pts_in[-1]); dist.append(acc_d); spd.append(acc_d / acc_t if acc_t else 50.0)
        if len(pts) <= max_points:
            break
        min_bend_km *= 2; step *= 1.5
    return {"points": pts, "dist_km": dist, "speed_kmh": [round(x, 1) for x in spd], "source": route["source"],
            "steps": route.get("steps", [])}


def drive_route(a: Tuple[float, float], b: Tuple[float, float]) -> Tuple[Dict, Optional[str]]:
    """Driving route a → b with per-segment km and speed. Falls back to an estimate with a warning."""
    return drive_route_via([a, b])


def drive_route_via(points: List[Tuple[float, float]]) -> Tuple[Dict, Optional[str]]:
    """Driving route through every point in order (start, charging stops…, destination)."""
    coords = ";".join(f"{p[1]:.6f},{p[0]:.6f}" for p in points)
    url = f"{OSRM_URL}/route/v1/driving/{coords}"
    try:
        res = net.get_json(url, params={"overview": "full", "geometries": "geojson", "annotations": "distance,duration",
                                        "steps": "true", "alternatives": "false"}, ttl=ROUTE_TTL_S, timeout=12, retries=1)
        if res.data.get("code") != "Ok" or not res.data.get("routes"):
            raise net.UpstreamError("osrm", str(res.data.get("code")))
        out = compact(_route_from_osrm(res.data))
        return out, ("Using a saved route (router unreachable)." if res.stale else None)
    except (net.UpstreamError, KeyError, ValueError, TypeError, IndexError) as e:
        reason = e.reason if isinstance(e, net.UpstreamError) else type(e).__name__
        if len(points) > 2:
            raise
        return straight_route(points[0], points[-1]), f"Road routing unavailable ({reason}): distances and times are estimates."


def detour_table(pairs: List[Tuple[Tuple[float, float], Tuple[float, float]]]) -> Dict[int, Tuple[float, float]]:
    """For (junction on route, station) pairs: {index: (extra km there and back, extra minutes)} via one OSRM
    table call per 12 pairs. Pairs that fail are simply missing (the caller keeps its estimate)."""
    out: Dict[int, Tuple[float, float]] = {}
    for start in range(0, len(pairs), 12):
        batch = pairs[start:start + 12]
        n = len(batch)
        coords = ";".join(f"{p[1]:.6f},{p[0]:.6f}" for p in [j for j, _ in batch] + [s for _, s in batch])
        try:
            res = net.get_json(f"{OSRM_URL}/table/v1/driving/{coords}", params={"annotations": "distance,duration"},
                               ttl=ROUTE_TTL_S, timeout=8, retries=1)
            if res.data.get("code") != "Ok":
                continue
            D, T = res.data["distances"], res.data["durations"]
            for i in range(n):
                go, back = D[i][n + i], D[n + i][i]
                tgo, tback = T[i][n + i], T[n + i][i]
                if None not in (go, back, tgo, tback):
                    out[start + i] = ((go + back) / 1000, (tgo + tback) / 60)
        except (net.UpstreamError, KeyError, IndexError, TypeError):
            continue
    return out
