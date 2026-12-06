"""Destination-based trip planning: where do I need to charge on the way, and is it safe?

Pipeline (one stateless call, `plan(TripRequest)`):

  1. destination text → coordinates          chargewise/geocode.py  (Nominatim → Photon, free)
  2. origin → destination driving route       chargewise/routing.py  (OSRM route, per-segment speeds)
  3. energy and time along the route           chargewise/energy.py   (speed-aware Wh/km for the chosen car)
  4. charging stations in a corridor           chargewise/providers.py (OpenStreetMap via Overpass, + OCM key)
  5. detour per station                        OSRM table: junction on the route ↔ station, both ways
  6. ranking                                   chargewise/ranking.py   (the existing engine, fed the route
                                                                         km + detour of every station)
  7. stops                                     greedy: reach as far as is safe, prefer high scores, charge
                                               only as much as the rest of the trip needs (≤ target %)

During a ride the browser calls it again with the same `route` and `stations` (no re-download) plus the new
position and estimated battery, and with stations the driver reported as broken in `avoid_ids`.

Every battery figure is an ESTIMATE (distance × speed-aware consumption), never read from the car, and no
open data source verifies that a charger is free or working right now. The response says so.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from . import data, energy, geocode
from .enrich import enrich
from .geo import Polyline, haversine_km
from .providers import corridor_queries, corridor_stations, OVERPASS_URLS
from .ranking import CHARGE_EFF, SAFETY, Approach, RankRequest, StationIn, _charge_minutes, rank
from . import routing
from .routing import CITY_TRAFFIC, detour_table, drive_route

MAX_STOPS = 8
OFF_ROUTE_KM = 0.6        # further than this from the planned route ⇒ re-route from here
DETOUR_LOOKUPS = 24       # stations whose detour is measured on real roads (OSRM table)
TIGHT_PCT = 5             # arriving within this many % of the reserve is "tight", even with no stop needed
DISCLAIMERS = [
    "Battery levels are estimates from distance, speed and the car model, not read from your car. "
    "Correct them with your dashboard reading (say \"battery is 40 percent\").",
    "Charger availability is not verified: open data has no live plug status in India. "
    "Confirm in the operator's app before you rely on a stop.",
]


class RouteIn(BaseModel):
    """A route the server returned earlier, sent back during a ride so it isn't fetched again."""
    path: List[Tuple[float, float]] = Field(min_length=2, max_length=6000)
    speed_kmh: List[float] = Field(min_length=1, max_length=6000)
    source: Literal["osrm", "estimate"] = "osrm"
    destination: Optional[Dict] = None
    progress_km: Optional[float] = Field(None, ge=0, description="how far along this route the driver already is")


class TripRequest(BaseModel):
    lat: Optional[float] = Field(None, ge=-90, le=90, description="current position (origin)")
    lng: Optional[float] = Field(None, ge=-180, le=180)
    origin_query: Optional[str] = Field(None, max_length=200, description="origin as text, if no position")
    dest_lat: Optional[float] = Field(None, ge=-90, le=90)
    dest_lng: Optional[float] = Field(None, ge=-180, le=180)
    destination_query: Optional[str] = Field(None, max_length=200)
    destination_name: Optional[str] = Field(None, max_length=200)
    soc: float = Field(60, ge=0, le=100, description="ESTIMATED battery % right now")
    vehicle_id: str = "mg-zs-ev"
    reserve_pct: float = Field(10, ge=0, le=50, description="never plan to go below this")
    target_pct: float = Field(80, ge=10, le=100, description="usual charge-up-to (DC slows above 80%)")
    preset: Literal["balanced", "fastest", "cheapest", "reliable"] = "balanced"
    ac: bool = True
    highway_kmh: Optional[float] = Field(None, ge=40, le=160, description="your cruising speed on fast roads")
    hour: int = Field(12, ge=0, le=23)
    minute: int = Field(0, ge=0, le=59)
    day: int = Field(2, ge=0, le=6)
    corridor_km: float = Field(20, ge=1, le=50)
    charge_below_pct: float = Field(20, ge=0, le=60, description="plan a charging stop if the battery would drop below this")
    want_stop: bool = Field(False, description="the driver asked for a charger on the way, even if not needed")
    route: Optional[RouteIn] = None
    stations: Optional[List[StationIn]] = Field(None, max_length=3000)
    stations_label: str = Field("provided", max_length=80)
    synthetic_fallback: bool = True
    avoid_ids: List[str] = Field([], max_length=200)
    sticky_next_id: Optional[str] = None
    live: bool = True


class Profile:
    """Cumulative km, minutes and kWh along the route, for O(log n) 'from a to b' lookups."""

    def __init__(self, path: List[Tuple[float, float]], speed: List[float], vehicle_id: str, ac: bool,
                 highway_kmh: Optional[float]):
        self.line = Polyline(path)
        seg_km = [b - a for a, b in zip(self.line.cum, self.line.cum[1:])]
        speed = (list(speed) + [speed[-1]] * len(seg_km))[:len(seg_km)]
        eff = []
        for s in speed:
            if highway_kmh and s >= 70:
                s = highway_kmh
            elif s < 60:
                s = s * CITY_TRAFFIC
            eff.append(max(5.0, s))
        self.speed = eff
        self.km = self.line.cum
        self.min = [0.0]
        for d, s in zip(seg_km, eff):
            self.min.append(self.min[-1] + d / s * 60)
        self.kwh = energy.segment_energy_kwh(vehicle_id, seg_km, eff, ac, SAFETY)
        self.length = self.line.length_km

    def _at(self, arr: List[float], d: float) -> float:
        d = min(max(d, 0.0), self.length)
        i = min(max(bisect_right(self.km, d) - 1, 0), len(self.km) - 2)
        seg = self.km[i + 1] - self.km[i]
        f = 0.0 if seg <= 0 else (d - self.km[i]) / seg
        return arr[i] + (arr[i + 1] - arr[i]) * f

    def kwh_between(self, a: float, b: float) -> float:
        return max(0.0, self._at(self.kwh, b) - self._at(self.kwh, a))

    def min_between(self, a: float, b: float) -> float:
        return max(0.0, self._at(self.min, b) - self._at(self.min, a))

    def speed_at(self, d: float) -> float:
        i = min(max(bisect_right(self.km, d) - 1, 0), len(self.speed) - 1)
        return self.speed[i]


def _clock(day: int, total_min: float) -> Tuple[int, int, int, str]:
    total = int(round(total_min))
    d, h, m = (day + total // 1440) % 7, (total // 60) % 24, total % 60
    return d, h, m, f"{h:02d}:{m:02d}"


def _place(q: str, near: Optional[Tuple[float, float]], what: str) -> Tuple[Dict, List[Dict], Optional[str]]:
    g = geocode.geocode(q, near)
    if not g["results"]:
        raise LookupError(f"Couldn't find the {what} \"{q}\". Try adding the city, e.g. \"{q}, Gurugram\".")
    return g["results"][0], g["results"][1:], " ".join(x for x in (g.get("note"), g["warning"]) if x) or None


def _station_dicts(req: TripRequest, line: Polyline, warnings: List[str]) -> Tuple[List[Dict], str, Optional[Dict]]:
    """(stations near the route, label, browser fallback for Overpass or None)."""
    if req.stations is not None:
        return [s.model_dump() for s in req.stations], req.stations_label, None
    radius = req.corridor_km
    found, used, errors = corridor_stations(line.points, radius)
    for wider in (35.0, 50.0):            # nothing near the route: widen the search circle
        if found or errors or wider <= radius:
            continue
        radius = wider
        found, used, errors = corridor_stations(line.points, radius)
        if found:
            warnings.append(f"No chargers close to the route: searched up to {radius:.0f} km away.")
    req.corridor_km = radius
    fallback = None
    if errors:
        warnings.append("Some station data couldn't be loaded (" + "; ".join(errors)[:200] + ").")
        fallback = {"urls": OVERPASS_URLS, "queries": corridor_queries(line.points, req.corridor_km, only_missing=True)}
    if found:
        return found, " + ".join(used), fallback
    if req.synthetic_fallback:
        syn = [s for s in data.stations() if line.project((s["lat"], s["lng"]))[1] <= req.corridor_km]
        if syn:
            warnings.append("Real station data unavailable: showing the synthetic demo network (Bengaluru).")
            return syn, "synthetic", fallback
    return [], "none", fallback


def plan(req: TripRequest) -> Dict:
    if req.vehicle_id not in data.VEHICLES:
        raise ValueError(f"Unknown vehicle '{req.vehicle_id}'")
    v = data.VEHICLES[req.vehicle_id]
    cap = v["battery_kwh"]
    warnings: List[str] = []
    candidates: List[Dict] = []

    # 1. origin and destination
    if req.lat is not None and req.lng is not None:
        origin = {"name": "Your position", "lat": req.lat, "lng": req.lng}
    elif req.origin_query:
        origin, _, w = _place(req.origin_query, None, "start")
        warnings += [w] if w else []
    else:
        raise ValueError("Need your position (lat/lng) or a start place (origin_query).")
    here = (origin["lat"], origin["lng"])
    dest: Optional[Dict] = None
    if req.route is not None and req.route.destination:
        dest = dict(req.route.destination)
    elif req.dest_lat is not None and req.dest_lng is not None:
        dest = {"name": req.destination_name or "Destination", "lat": req.dest_lat, "lng": req.dest_lng}
    elif req.destination_query:
        dest, candidates, w = _place(req.destination_query, here, "destination")
        warnings += [w] if w else []
    else:
        raise ValueError("Need a destination (dest_lat/dest_lng or destination_query).")
    dest_pt = (dest["lat"], dest["lng"])

    # 2. route (reuse the one the browser already has unless we're off it)
    rerouted, progress = False, 0.0
    route_src, steps = None, None          # steps: turn-by-turn, only sent when the route is (re)fetched
    if req.route is not None:
        line = Polyline(req.route.path)
        along, lateral = line.project(here, req.route.progress_km)
        if lateral <= OFF_ROUTE_KM:
            path, speeds, route_src, progress = list(req.route.path), list(req.route.speed_kmh), req.route.source, along
        else:
            rerouted = True
    if route_src is None:
        if haversine_km(here, dest_pt) < 0.2:
            raise ValueError("You're already at the destination.")
        r, w = drive_route(here, dest_pt)
        warnings += [w] if w else []
        path, speeds, route_src = r["points"], r["speed_kmh"], r["source"]
        steps = r.get("steps") or []
    prof = Profile(path, speeds, req.vehicle_id, req.ac, req.highway_kmh)
    remaining_km = max(0.0, prof.length - progress)
    remaining_min = prof.min_between(progress, prof.length)
    need_kwh = prof.kwh_between(progress, prof.length)
    arrival_no_charge = req.soc - need_kwh / cap * 100
    avg_whkm = need_kwh / remaining_km * 1000 / SAFETY if remaining_km > 0.05 else energy.wh_per_km(req.vehicle_id, 50, req.ac)
    range_km = max(0.0, (req.soc - req.reserve_pct) / 100 * cap) / (avg_whkm * SAFETY / 1000)

    # 3. stations along the route
    raw, label, browser_fb = _station_dicts(req, prof.line, warnings)
    data_complete = browser_fb is None
    avoid = set(req.avoid_ids)
    stations: List[Dict] = []
    for st in raw:
        if st["id"] in avoid:
            continue
        along, lateral = prof.line.project((st["lat"], st["lng"]))
        if lateral > req.corridor_km * 1.25 or along < progress - 0.3:
            continue
        st = enrich(dict(st))
        st["road"] = "highway" if prof.speed_at(along) >= 65 else "city"
        st["_along"], st["_lateral"] = along, lateral
        stations.append(st)

    # 4. detours: measured on real roads for the stations that matter, estimated for the rest
    usable = [s for s in stations if s["status"] != "offline" and s["access"] != "private"
              and (not s["connectors"] or set(s["connectors"]) & set(v["connectors"]))]
    bins: Dict[int, List[Dict]] = {}
    for s in sorted(usable, key=lambda s: (not s["connectors"], s["_lateral"])):
        bins.setdefault(int((s["_along"] - progress) // 20), []).append(s)
    picks = [s for _, group in sorted(bins.items()) for s in group[:2]][:DETOUR_LOOKUPS]
    measured = detour_table([(prof.line.point_at(s["_along"])[0], (s["lat"], s["lng"])) for s in picks]) \
        if route_src == "osrm" and picks else {}
    detour: Dict[str, Tuple[float, float, str]] = {}
    for i, s in enumerate(picks):
        if i in measured:
            detour[s["id"]] = (measured[i][0], measured[i][1], "road")
    for s in stations:
        if s["id"] not in detour:
            km = 2 * s["_lateral"] * data.ROAD_FACTOR["city"]
            detour[s["id"]] = (km, km / 25 * 60, "estimate")

    def leg_rank(from_km: float, soc: float, clock_min: float, sticky: Optional[str]) -> List[Dict]:
        """Rank every station ahead of from_km with the existing engine, given the route approach to each."""
        ahead = [s for s in stations if s["_along"] >= from_km - 0.3]
        if not ahead:
            return []
        appr = {}
        for s in ahead:
            dkm, dmin, src = detour[s["id"]]
            on = max(0.0, s["_along"] - from_km)
            appr[s["id"]] = Approach(
                road_km=round(on + dkm / 2, 3), drive_min=prof.min_between(from_km, s["_along"]) + dmin / 2,
                energy_kwh=prof.kwh_between(from_km, s["_along"]) + dkm / 2 * energy.interp(req.vehicle_id, 30, req.ac) / 1000 * SAFETY,
                detour_km=round(dkm, 2), along_km=round(on, 2), source="road" if (src == "road" and route_src == "osrm") else "estimate")
        d, h, m, _ = _clock(req.day, clock_min)
        pt = prof.line.point_at(from_km)[0]
        res = rank(RankRequest(lat=pt[0], lng=pt[1], soc=max(0.0, min(100.0, soc)), vehicle_id=req.vehicle_id,
                               reserve_pct=req.reserve_pct, target_pct=req.target_pct, preset=req.preset, radius_km=1,
                               hour=h, minute=m, day=d, limit=200, live=req.live, sticky_id=sticky,
                               stations=[StationIn(**{k: x for k, x in s.items() if not k.startswith("_")}) for s in ahead],
                               stations_label=label, approach=appr, wh_per_km=avg_whkm))
        by_id = {s["id"]: s for s in ahead}
        for r in res["stations"]:
            r["along_km"] = round(by_id[r["id"]]["_along"], 2)
            r["detour_source"] = detour[r["id"]][2]
        return res["stations"]

    # 5. stops: greedy, as far as is safe, preferring good scores
    clock0 = req.hour * 60 + req.minute
    stops: List[Dict] = []
    first_ranked: List[Dict] = []
    cur_km, cur_soc, clock, total_cost, charging_min = progress, req.soc, clock0, 0.0, 0.0
    status = "ok"
    for leg in range(MAX_STOPS + 1):
        need = prof.kwh_between(cur_km, prof.length) / cap * 100
        ranked = leg_rank(cur_km, cur_soc, clock, req.sticky_next_id if leg == 0 else None)
        if leg == 0:
            first_ranked = ranked
        threshold = max(req.reserve_pct, req.charge_below_pct)
        if cur_soc - need >= threshold + 1 and not (req.want_stop and leg == 0 and not stops):
            clock += prof.min_between(cur_km, prof.length)
            break
        if leg == MAX_STOPS:
            status = "infeasible"; warnings.append("More than 8 stops needed: check the plan.")
            break
        ok = [r for r in ranked if r["eligibility"] != "excluded" and r["arrival_pct"] >= req.reserve_pct
              and r["along_km"] < prof.length - 1 and (leg == 0 or r["along_km"] > cur_km + 1.5)]
        pool = [r for r in ok if r["eligibility"] == "eligible"] or ok
        if not pool and leg == 0:
            # battery already too low to keep the reserve: go to the nearest charger you can still reach
            hard = ("No compatible", "Reported offline", "Private", "Closed")
            pool = sorted([r for r in ranked if not any(c.startswith(hard) for c in r.get("cons", [])) and r["arrival_pct"] > 2
                           and r["along_km"] < prof.length - 1], key=lambda r: r["road_km"])[:1]
            if pool:
                warnings.append(f"Battery is very low: go straight to {pool[0]['name']} "
                                f"({pool[0]['road_km']:.0f} km); you'd arrive with about {pool[0]['arrival_pct']:.0f}%.")
        if not pool:
            status = "infeasible"
            reach = cur_km + max(0.0, (cur_soc - req.reserve_pct) / 100 * cap) / (avg_whkm * SAFETY / 1000)
            warnings.append(f"No usable charger within reach after km {cur_km:.0f} (estimated reach ≈ km "
                            f"{min(reach, prof.length):.0f} of {prof.length:.0f}). Charge before you leave, lower the "
                            "reserve, or drive slower.")
            break
        far = max(r["along_km"] for r in pool)
        span = max(1.0, far - cur_km)
        optional = leg == 0 and cur_soc - need >= threshold + 1      # asked for, not needed
        def merit(r: Dict) -> float:     # far enough along, good, and close to the road (a long detour costs)
            return r["score"] + 25 * (r["along_km"] - cur_km) / span - 2.5 * (r.get("detour_km") or 0)
        late = [r for r in pool if r["along_km"] >= cur_km + 0.45 * span] or pool
        best = max(late, key=merit)
        if optional:                     # a top-up you asked for: the best charger with the smallest detour
            best = max(pool, key=lambda r: r["score"] - 4 * (r.get("detour_km") or 0))
        if leg == 0 and req.sticky_next_id and not optional:
            keep = next((r for r in late if r["id"] == req.sticky_next_id), None)
            if keep and merit(keep) >= merit(best) - 6:
                best = keep
        s_along = best["along_km"]
        dkm, dmin, _ = detour[best["id"]]
        back_kwh = dkm / 2 * energy.interp(req.vehicle_id, 30, req.ac) / 1000 * SAFETY
        rest_need = (prof.kwh_between(s_along, prof.length) + back_kwh) / cap * 100
        arrive_pct = best["arrival_pct"]
        want = rest_need + max(req.reserve_pct, req.charge_below_pct) + 8   # +8%: the battery is only an estimate
        charge_to = min(req.target_pct, math.ceil(want / 5) * 5) if want <= req.target_pct else req.target_pct
        if want > req.target_pct:
            # can the next leg find a stop if we only go to the target? if not, charge more (up to 100%)
            reach_after = (req.target_pct - req.reserve_pct) / 100 * cap - back_kwh
            nxt = [s for s in stations if s_along + 2 < s["_along"] and s["id"] != best["id"]
                   and prof.kwh_between(s_along, s["_along"]) <= reach_after and s["status"] != "offline"
                   and s["access"] != "private" and set(s["connectors"]) & set(v["connectors"])]
            if not nxt:
                charge_to = min(100.0, max(req.target_pct, math.ceil(want / 5) * 5))
        charge_to = max(charge_to, min(100.0, arrive_pct + 5))
        dc = (best["charge_kw"] or 0) > v["max_ac_kw"] + 0.1
        kw, kw_assumed = best["charge_kw"] or 0, False
        if not kw:      # power/plug not listed: plan for the slow case (7.4 kW AC) rather than guess fast
            kw, kw_assumed, dc = min(7.4, v["max_ac_kw"]), True, False
        cmin = _charge_minutes(max(arrive_pct, 0), charge_to, cap, kw, dc)
        delivered = max(0.0, charge_to - arrive_pct) / 100 * cap / CHARGE_EFF
        cost = round(delivered * best["price_per_kwh"]) if best["price_per_kwh"] is not None else None
        arrive_clock = clock + best["drive_min"]
        depart_clock = arrive_clock + best["wait_min"] + (cmin or 0)
        _, _, _, arr_txt = _clock(req.day, arrive_clock)
        _, _, _, dep_txt = _clock(req.day, depart_clock)
        stops.append({
            "n": len(stops) + 1, "station": best, "along_km": round(s_along, 1),
            "km_from_here": round(s_along - progress + dkm / 2, 1), "arrival_pct": round(arrive_pct, 1),
            "charge_to_pct": round(charge_to), "charge_min": round(cmin) if cmin is not None else None,
            "wait_min": round(best["wait_min"]), "cost_inr": cost, "price_estimated": best.get("price_estimated"),
            "detour_km": round(dkm, 1), "detour_source": detour[best["id"]][2],
            "arrive_clock": arr_txt, "depart_clock": dep_txt,
            "reason": (best["reasons"] or ["best balance of distance, charging speed and reliability"])[0],
            "charge_kw": round(kw, 1), "charge_kw_assumed": kw_assumed, "optional": optional,
            "unconfirmed": best["eligibility"] == "verify" or best.get("data_quality") != "confirmed",
        })
        if best["eligibility"] == "verify":
            warnings.append(f"Stop {len(stops)} ({best['name']}) is unconfirmed: plug type or status isn't listed. "
                            "Check it in the operator's app before relying on it.")
        total_cost += cost or 0
        charging_min += best["wait_min"] + (cmin or 0)
        clock = depart_clock + dmin / 2
        cur_soc = charge_to - back_kwh / cap * 100
        cur_km = s_along
        status = "needs_charging"
    if status == "ok" and stops:
        status = "needs_charging"

    final_pct = cur_soc - prof.kwh_between(cur_km, prof.length) / cap * 100
    _, _, _, eta_txt = _clock(req.day, clock)
    total_min = clock - clock0

    # 6. alert + what to say out loud
    dest_name = dest.get("name") or "your destination"
    if status == "infeasible" and not data_complete:
        alert = {"level": "plan", "message": "Charging-station data for part of this route couldn't be loaded "
                                             "(OpenStreetMap servers are busy). Fetching it from your device…"}
        speech = "I couldn't load all the charging stations on this route yet. Trying again."
    elif status == "infeasible":
        alert = {"level": "stranded", "message": warnings[-1] if warnings else "This trip isn't feasible on the current charge."}
        speech = f"Careful. {alert['message']}"
    elif not stops and final_pct - req.reserve_pct < TIGHT_PCT:
        alert = {"level": "plan", "message": f"Tight: you'd reach {dest_name} with only about {final_pct:.0f}% "
                                             f"(estimated, reserve {req.reserve_pct:.0f}%). A short top-up on the way "
                                             "is safer; driving slower or A/C off also helps."}
        speech = (f"Route to {dest_name} is {remaining_km:.0f} kilometres, about {_dur(remaining_min)}. You can make it "
                  f"without charging, but it's tight: about {final_pct:.0f} percent on arrival, estimated. "
                  "A short top-up on the way would be safer.")
        nearest = next((r for r in first_ranked if r["eligibility"] == "eligible"), None)
        if nearest:
            alert["message"] += f" Good option: {nearest['name']} ({nearest['road_km']:.0f} km)."
    elif not stops:
        alert = {"level": "ok", "message": f"No charging needed: you should reach {dest_name} with about "
                                           f"{final_pct:.0f}% (estimated)."}
        speech = (f"Route to {dest_name} is {remaining_km:.0f} kilometres, about {_dur(remaining_min)}. "
                  f"No charging needed. You should arrive with about {final_pct:.0f} percent, estimated.")
    else:
        s1 = stops[0]
        low = s1["arrival_pct"] - req.reserve_pct < 6
        alert = {"level": "charge_now" if low else "plan",
                 "message": (f"Charging stop added, as you asked: {s1['station']['name']} in {s1['km_from_here']:.0f} km "
                             f"({s1['detour_km']:.1f} km detour)." if s1.get("optional") else
                             f"{len(stops)} charging stop{'s' if len(stops) > 1 else ''} needed. First: "
                             f"{s1['station']['name']} in {s1['km_from_here']:.0f} km.")}
        speech = (f"Route to {dest_name} is {remaining_km:.0f} kilometres. You need {len(stops)} charging "
                  f"stop{'s' if len(stops) > 1 else ''}. First, {s1['station']['name']}, in {s1['km_from_here']:.0f} "
                  f"kilometres; you'd arrive with about {s1['arrival_pct']:.0f} percent and charge to "
                  f"{s1['charge_to_pct']} percent. Estimated arrival at {dest_name} {eta_txt}.")
        if s1.get("optional"):
            speech = (f"Okay, I've added a charging stop: {s1['station']['name']}, in {s1['km_from_here']:.0f} kilometres, "
                      f"about {s1['detour_km']:.0f} kilometres off your route. Estimated arrival at {dest_name} {eta_txt}.")
    corridor = [{k: r[k] for k in ("id", "name", "operator", "lat", "lng", "power_kw", "connectors", "count",
                                     "price_per_kwh", "price_estimated", "price_source", "eligibility", "score", "road_km",
                                     "arrival_pct", "wait_min", "charge_min", "cost_inr", "detour_km", "along_km",
                                     "data_quality", "inferred", "network", "reasons", "cons", "live", "source",
                                     "detour_source", "status", "uptime", "hours", "access", "amenities")}
                for r in first_ranked]
    out = {
        "status": status, "alert": alert, "speech": speech,
        "origin": origin, "destination": dest, "destination_candidates": candidates[:4],
        "vehicle": {"id": req.vehicle_id, "name": v["name"], "battery_kwh": cap},
        "route": {"path": [[round(a, 5), round(b, 5)] for a, b in path], "speed_kmh": speeds, "source": route_src,
                  "distance_km": round(prof.length, 1), "progress_km": round(progress, 2),
                  "remaining_km": round(remaining_km, 1), "remaining_min": round(remaining_min), "rerouted": rerouted,
                  "destination": dest, **({"steps": steps} if steps is not None else {})},
        "energy": {"soc_now": req.soc, "soc_is_estimate": True, "wh_per_km_avg": round(avg_whkm),
                   "kwh_needed": round(need_kwh, 1), "arrival_pct_without_charging": round(arrival_no_charge, 1),
                   "range_km": round(range_km), "ac": req.ac, "highway_kmh": req.highway_kmh,
                   "model": "speed-aware estimate (route speeds × car model)"},
        "stops": stops,
        "arrival": {"pct": round(final_pct, 1), "clock": eta_txt, "total_min": round(total_min),
                    "charging_min": round(charging_min), "cost_inr": round(total_cost)},
        "corridor": {"radius_km": req.corridor_km, "count": len(stations), "source": label, "stations": corridor, "complete": data_complete},
        "warnings": list(dict.fromkeys(w for w in warnings if w)), "disclaimers": DISCLAIMERS,
        "google_maps_url": _gmaps(here, dest_pt, [(s["station"]["lat"], s["station"]["lng"]) for s in stops]),
    }
    if browser_fb:
        out["browser_fallback"] = browser_fb
    _route_via_stops(out, prof, here, dest_pt, req, warnings)
    return out


VIA_KM = 0.15     # a stop further than this from the drawn route ⇒ the route is re-drawn through it


def _route_via_stops(out: Dict, prof: "Profile", here, dest_pt, req: TripRequest, warnings: List[str]) -> None:
    """If a charging stop is off the planned line (a detour), fetch the real road route that goes through every
    stop, so the map, the simulated drive and the progress tracking all drive *to* the charger and on to the
    destination. Idempotent: on the next re-plan the stops are on the route already and nothing is fetched."""
    stops = out["stops"]
    if not stops or out["route"]["source"] != "osrm":
        return
    pts = [(s["station"]["lat"], s["station"]["lng"]) for s in stops]
    if all(prof.line.project(p)[1] <= VIA_KM for p in pts):
        return
    try:
        r, w = routing.drive_route_via([here] + pts + [dest_pt])
    except Exception:  # noqa: BLE001 - keep the straight-through route; stops still show their detour
        return
    if r.get("source") != "osrm" or len(r["points"]) < 2:
        return
    p2 = Profile(r["points"], r["speed_kmh"], req.vehicle_id, req.ac, req.highway_kmh)
    for st in stops:
        along = p2.line.project((st["station"]["lat"], st["station"]["lng"]))[0]
        st["along_km"] = round(along, 1)
        st["km_from_here"] = round(along, 1)
        st["station"]["along_km"] = round(along, 2)
        st["on_route"] = True
    rt = out["route"]
    rt.update(path=[[round(a, 5), round(b, 5)] for a, b in r["points"]], speed_kmh=r["speed_kmh"],
              distance_km=round(p2.length, 1), progress_km=0.0, remaining_km=round(p2.length, 1),
              remaining_min=round(p2.min_between(0, p2.length)), path_changed=True, via_stops=True,
              steps=r.get("steps") or [])
    if w:
        out["warnings"].append(w)


def _dur(minutes: float) -> str:
    h, m = divmod(int(round(minutes)), 60)
    return f"{h} hour{'s' if h != 1 else ''} {m} minutes" if h else f"{m} minutes"


def _gmaps(a, b, stops) -> str:
    url = (f"https://www.google.com/maps/dir/?api=1&origin={a[0]:.6f},{a[1]:.6f}"
           f"&destination={b[0]:.6f},{b[1]:.6f}&travelmode=driving")
    if stops:
        url += "&waypoints=" + "%7C".join(f"{la:.6f},{ln:.6f}" for la, ln in stops)
    return url
