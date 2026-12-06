"""Place name → coordinates, with free geocoders only.

  1. Nominatim (OpenStreetMap): free, no key; policy = max 1 request/second + an identifying User-Agent,
     which chargewise.net enforces. Results are cached for a day.
  2. Photon (komoot, also OpenStreetMap data): free, no key; used when Nominatim fails or finds nothing.

Spoken destinations are messy ("Gurgaon sector 65 at Suncity"), so we try a few variants of the query
(old city names → current ones, "A at B" → "B, A") and bias results towards the user's position.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Tuple

from . import net
from .geo import haversine_km

NOMINATIM_URL = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org").rstrip("/")
PHOTON_URL = os.environ.get("PHOTON_URL", "https://photon.komoot.io").rstrip("/")
TTL_S = 86400

# old / colloquial names → names in OpenStreetMap
ALIASES = {
    "gurgaon": "gurugram", "bangalore": "bengaluru", "bombay": "mumbai", "calcutta": "kolkata",
    "madras": "chennai", "mysore": "mysuru", "poona": "pune", "baroda": "vadodara", "trivandrum":
    "thiruvananthapuram", "cochin": "kochi", "mangalore": "mangaluru", "belgaum": "belagavi",
    "allahabad": "prayagraj", "simla": "shimla", "pondicherry": "puducherry", "ncr": "delhi",
}


def variants(query: str) -> List[str]:
    """A few rewrites of a spoken place, most specific first, without duplicates."""
    q = re.sub(r"\s+", " ", query).strip(" .,")
    out: List[str] = []

    def add(x: str) -> None:
        x = re.sub(r"\s+", " ", x).strip(" ,.")
        if x and x.lower() not in (o.lower() for o in out):
            out.append(x)

    def alias(x: str) -> str:
        return re.sub(r"\b(" + "|".join(ALIASES) + r")\b", lambda m: ALIASES[m.group(1).lower()], x, flags=re.I)

    # "Gurgaon sector 65 at suncity" → "suncity, Gurgaon sector 65"
    m = re.match(r"(.+?)\s+(?:at|near|in|opposite|behind)\s+(.+)$", q, re.I)
    if m:
        a, b = m.group(1), m.group(2)
        add(f"{alias(b)}, {alias(a)}")
        add(f"{b}, {a}")
        add(alias(a)); add(alias(b))
    add(alias(q)); add(q)
    # "sector 65 gurugram" also as "sector 65, gurugram"
    for x in list(out):
        m2 = re.match(r"(.*\bsector\s*\d+[a-z]?)\s+(.+)$", x, re.I)
        if m2:
            add(f"{m2.group(1)}, {m2.group(2)}")
    return out[:6]


def _nominatim(q: str, near: Optional[Tuple[float, float]], country: Optional[str], box_deg: float = 0) -> List[Dict]:
    params = {"q": q, "format": "jsonv2", "limit": 6, "addressdetails": 1}
    if box_deg:                    # search only inside a city (± box_deg around its centre)
        params.update(viewbox=f"{near[1] - box_deg},{near[0] + box_deg},{near[1] + box_deg},{near[0] - box_deg}", bounded=1)
        near = None
    if country:
        params["countrycodes"] = country
    if near:
        lat, lng = near            # prefer (not restrict to) results within ~150 km
        params["viewbox"] = f"{lng - 1.5},{lat + 1.5},{lng + 1.5},{lat - 1.5}"
    r = net.get_json(f"{NOMINATIM_URL}/search", params=params, ttl=TTL_S, timeout=8, retries=1)
    return [{"name": x.get("name") or x.get("display_name", "").split(",")[0], "address": x.get("display_name", ""),
             "lat": float(x["lat"]), "lng": float(x["lon"]), "type": x.get("type") or x.get("category"),
             "importance": float(x.get("importance") or 0), "source": "Nominatim (OpenStreetMap)",
             "stale": r.stale} for x in r.data]


INDIA_BBOX = "68.1,6.5,97.5,35.7"


def _photon(q: str, near: Optional[Tuple[float, float]], country: Optional[str] = None) -> List[Dict]:
    params = {"q": q, "limit": 6, "lang": "en"}
    if country == "in":
        params["bbox"] = INDIA_BBOX
    if near:
        params.update({"lat": near[0], "lon": near[1]})
    r = net.get_json(f"{PHOTON_URL}/api/", params=params, ttl=TTL_S, timeout=8, retries=1)
    out = []
    for f in r.data.get("features", []):
        p, (lng, lat) = f.get("properties", {}), f["geometry"]["coordinates"][:2]
        addr = ", ".join(x for x in (p.get("name"), p.get("street"), p.get("district"), p.get("city"), p.get("state"),
                                     p.get("country")) if x)
        out.append({"name": p.get("name") or addr.split(",")[0], "address": addr, "lat": lat, "lng": lng,
                    "type": p.get("osm_value"), "importance": 0.3, "source": "Photon (OpenStreetMap)", "stale": r.stale})
    return out


STOPWORDS = {"at", "near", "in", "the", "of", "to", "opposite", "behind", "road", "city", "and"}


JOINED = re.compile(r"(market|cyber|sun|green|high|tech|food|mega|star|city)(city|hub|park|street|mall|plaza|square|court|tower|centre|center|point|walk)\b")


def _tokens(q: str) -> List[str]:
    q = JOINED.sub(r"\1 \2", q.lower())          # "marketcity" is "market city" on the map
    t = re.sub(r"\b(" + "|".join(ALIASES) + r")\b", lambda m: ALIASES[m.group(1).lower()], q.lower())
    return [w for w in re.findall(r"[a-z0-9]+", t) if w not in STOPWORDS and len(w) > 1]


def _match(query: str, r: Dict) -> float:
    """How much of what the user said is in the result's address: numbers (sector 65) count triple."""
    toks = _tokens(query)
    if not toks:
        return 0.0
    addr = set(re.findall(r"[a-z0-9]+", (r.get("address", "") + " " + r.get("name", "")).lower()))
    got = sum((3 if w.isdigit() else 1) for w in toks if w in addr)
    return got / sum((3 if w.isdigit() else 1) for w in toks)


def _order(results: List[Dict], near: Optional[Tuple[float, float]], query: str) -> List[Dict]:
    seen, uniq = set(), []
    for r in results:
        k = (round(r["lat"], 4), round(r["lng"], 4))
        # same place twice (exact spot, or the same name within 3 km): keep the first
        if k in seen or any(u["name"].lower() == (r.get("name") or "").lower() and
                            haversine_km((u["lat"], u["lng"]), (r["lat"], r["lng"])) < 3 for u in uniq):
            continue
        seen.add(k); uniq.append(r)
    for r in uniq:
        r["distance_km"] = round(haversine_km(near, (r["lat"], r["lng"])), 1) if near else None
        r["match"] = round(_match(query, r), 2)
        r["name_match"] = round(_match(query, {"name": r.get("name", "")}), 2)
        city = _city_in(query)
        r["city_ok"] = not city or city in (r.get("address", "") + " " + r.get("name", "")).lower()
    # words the user said matter most (in the place's own name above all: "Phoenix Marketcity" is the mall,
    # not a shop inside it); then relevance; a far-away namesake loses to a nearby one
    airport_q = bool(re.search(r"\b(airport|terminal|aerodrome)\b", query.lower()))
    for r in uniq:      # "airport" means the airport itself, not the airport bus stop or bus depot
        r["_air"] = (1.5 + (0.8 if "international" in r.get("name", "").lower() else 0)) \
            if airport_q and r.get("type") in ("aerodrome", "terminal", "airport") else 0.0
    uniq.sort(key=lambda r: -(2.0 * r["match"] + 1.5 * r["name_match"] + r["importance"] + r["_air"] + (0 if r["city_ok"] else -2.0) +
                              (0.6 / (1 + (r["distance_km"] or 0) / 60) if near else 0)))
    for r in uniq:
        r.pop("_air", None)
    return uniq


def _to_terminal(r: Dict, country: Optional[str]) -> Dict:
    """An airport's map point is the middle of the airfield (runways), so a car route would end on the airside.
    Drive to the passenger terminal instead (the nearest one in OpenStreetMap, within ~5 km)."""
    if r.get("type") not in ("aerodrome", "airport"):
        return r
    try:
        terms = [t for t in _nominatim("terminal", (r["lat"], r["lng"]), country, box_deg=0.05)
                 if t.get("type") in ("terminal", "aerodrome", "building") and "terminal" in t["name"].lower()]
        terms += [t for t in _nominatim(f"{r['name']} departures", (r["lat"], r["lng"]), country, box_deg=0.05)
                  if haversine_km((t["lat"], t["lng"]), (r["lat"], r["lng"])) < 6]
    except net.UpstreamError:
        terms = []
    if not terms:       # Nominatim busy (1 request a second): ask Photon instead
        try:
            terms = [t for t in _photon(f"{r['name']} terminal", (r["lat"], r["lng"]), country)
                     if "terminal" in t["name"].lower() and not re.search(r"bus|shuttle|cargo|gate|pillar", t["name"].lower()) and haversine_km((t["lat"], t["lng"]), (r["lat"], r["lng"])) < 6]
        except net.UpstreamError:
            return r
    if not terms:
        return r
    t = max(terms, key=lambda t: (t.get("importance") or 0) + (0.5 if re.search(r"\b(1|3|t1|t3)\b", t["name"].lower()) else 0))
    return dict(r, lat=t["lat"], lng=t["lng"], address=f"{t['name']}, {r['address']}", terminal=t["name"])


CITIES = {"delhi", "new delhi", "mumbai", "bengaluru", "chennai", "kolkata", "hyderabad", "pune", "gurugram", "noida",
          "mysuru", "jaipur", "ahmedabad", "chandigarh", "lucknow", "kochi", "goa", "indore", "bhopal", "nagpur", "surat",
          "vadodara", "coimbatore", "visakhapatnam", "faridabad", "ghaziabad", "thiruvananthapuram", "mangaluru", "agra",
          "dehradun", "amritsar", "ludhiana", "patna", "ranchi", "bhubaneswar", "guwahati", "nashik", "madurai"}


def _city_in(query: str) -> Optional[str]:
    t = " ".join(_tokens(query))
    return next((c for c in sorted(CITIES, key=len, reverse=True) if re.search(rf"\b{c}\b", t)), None)


def _in_city(query: str, city: str, country: Optional[str]) -> List[Dict]:
    """The place searched for inside the city the user named (e.g. the Bengaluru mall, not the Mumbai one)."""
    try:
        c = _nominatim(city, None, country)
        if not c:
            return []
        rest = re.sub(rf"\b{city}\b", " ", " ".join(_tokens(query))).strip() or query
        return _nominatim(rest, (c[0]["lat"], c[0]["lng"]), country, box_deg=0.4)
    except net.UpstreamError:
        return []


def geocode(query: str, near: Optional[Tuple[float, float]] = None, country: Optional[str] = None) -> Dict:
    """Places in India by default (GEOCODE_COUNTRY="" searches worldwide).
    {"query", "results": [...best first], "used": variants that answered, "note", "warning"}"""
    if country is None:
        country = os.environ.get("GEOCODE_COUNTRY", "in") or None
    errors: List[str] = []
    answered, found, used, stale = False, [], [], False
    for q in variants(query)[:4]:
        for name, fn in (("Nominatim", lambda: _nominatim(q, near, country)), ("Photon", lambda: _photon(q, near, country))):
            try:
                res = fn()
            except net.UpstreamError as e:
                errors.append(f"{name}: {e.reason}")
                continue
            answered = True
            if res:
                found += res; used.append(q); stale = stale or res[0]["stale"]
                if max(_match(query, {"name": r.get("name", "")}) for r in res) >= 0.99:
                    break                   # the name itself matches: no need to ask the second provider
        if found and max(_match(query, r) for r in found) >= 0.99:
            break                           # everything the user said is matched: stop asking
    city = _city_in(query)
    if city:                                   # also look inside the city the user named
        inside = _in_city(query, city, country)
        if inside:
            found = inside + found; answered = True
    if near and re.search(r"\b(airport|aerodrome)\b", query.lower()) and not any(r.get("type") == "aerodrome" for r in found):
        try:        # "take me to the airport": the nearest real airport, not a bus stop called "Airport"
            air = [r for r in _nominatim(query, near, country, box_deg=0.6) if r.get("type") == "aerodrome"]
            found = air + found; answered = answered or bool(air)
        except net.UpstreamError:
            pass
    if not answered:
        raise net.UpstreamError("geocoder", "; ".join(dict.fromkeys(errors)))
    ordered = _order(found, near, query)[:5]
    if ordered:
        ordered[0] = _to_terminal(ordered[0], country)
    note = None
    if ordered and ordered[0]["match"] < 0.99:
        note = (f"Couldn't find exactly \"{query}\" in OpenStreetMap; using {ordered[0]['name']} "
                f"({ordered[0]['address'][:80]}). Pick another below if that's wrong.")
    return {"query": query, "used": used, "results": ordered, "note": note,
            "warning": "Showing a saved result (geocoder unreachable)." if stale else None}
