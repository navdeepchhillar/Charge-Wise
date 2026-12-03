"""Re-check charging stations during a ride (the "is my next stop still OK?" question).

Free sources only, and honest about what each one can tell:

  synthetic / fixture  the simulated live feed (free plugs, faults): demo data.
  openstreetmap        the station is re-read from OpenStreetMap: catches stations that were removed, marked
                       disused/broken or made private since the trip was planned. Community data: it does NOT
                       know whether plugs are free right now.
  openchargemap        Open Charge Map's operational status (needs the free OCM_API_KEY).

No open source in India publishes live plug occupancy, so `verified` is always False: the app shows these as
"reported" and tells the driver to confirm in the operator's app.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Dict, List

from . import providers
from .live import availability
from .ranking import StationIn

CACHE_TTL_S = 600
_cache: Dict[str, tuple] = {}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _osm(ids: List[str]) -> Dict[str, Dict]:
    by_type: Dict[str, List[str]] = {"node": [], "way": [], "relation": []}
    names = {"n": "node", "w": "way", "r": "relation"}
    for sid in ids:
        raw = sid[4:]
        if raw[:1] in names and raw[1:].isdigit():
            by_type[names[raw[0]]].append(raw[1:])
    parts = "".join(f"{t}(id:{','.join(v)});" for t, v in by_type.items() if v)
    if not parts:
        return {}
    els = providers.overpass_elements(f"[out:json][timeout:20];({parts});out center tags;")
    seen = {f"osm-{e.get('type', 'n')[0]}{e.get('id')}": e for e in els}
    if not seen:
        # nothing at all came back: far more likely a failed/overloaded query than every station deleted
        return {sid: {"status": "unknown", "ok": True,
                      "note": "OpenStreetMap returned nothing for this check; last known data kept."} for sid in ids}
    out = {}
    for sid in ids:
        e = seen.get(sid)
        mapped = providers.map_osm(e) if e else None
        if mapped is None:
            out[sid] = {"status": "offline", "ok": False, "note": "No longer listed as a usable car charger in "
                        "OpenStreetMap (removed, disused or 2-wheeler only)."}
        elif mapped["access"] == "private":
            out[sid] = {"status": "private", "ok": False, "note": "Now marked private in OpenStreetMap."}
        else:
            out[sid] = {"status": mapped["status"], "ok": True,
                        "note": "Still listed in OpenStreetMap (community data: live plug use unknown)."}
    return out


def _ocm(ids: List[str]) -> Dict[str, Dict]:
    if not os.environ.get("OCM_API_KEY"):
        return {}
    nums = [i[4:] for i in ids if i[4:].isdigit()]
    if not nums:
        return {}
    url = providers.OCM_URL + "?" + "&".join([f"chargepointid={','.join(nums)}", "output=json", "compact=true",
                                                f"key={os.environ['OCM_API_KEY']}"])
    out = {}
    for poi in providers._http_json(url):
        st = poi.get("StatusType") or {}
        ok = st.get("IsOperational")
        out[f"ocm-{poi.get('ID')}"] = {"status": "operational" if ok else "offline" if ok is False else "unknown",
                                       "ok": ok is not False, "note": f"Open Charge Map: {st.get('Title') or 'status unknown'}"}
    return out


def check(stations: List[StationIn], day: int, hour: int, minute: int) -> Dict[str, Dict]:
    """{station id: {status, ok, note, source, free, total, checked_at, verified: False}}"""
    result: Dict[str, Dict] = {}
    osm_ids, ocm_ids = [], []
    now = time.time()
    for s in stations:
        hit = _cache.get(s.id)
        if hit and now - hit[0] < CACHE_TTL_S and s.source not in ("synthetic", "original fixture"):
            result[s.id] = hit[1]
            continue
        if s.source in ("synthetic", "original fixture"):
            a = availability(s.model_dump(), day, hour, minute)
            st = "fault" if a["fault"] else "busy" if a["free"] == 0 else "available"
            result[s.id] = {"status": st, "ok": not a["fault"], "free": a["free"], "total": a["total"],
                            "note": a["note"] or f"{a['free']} of {a['total']} plugs free (simulated feed {a['updated']})",
                            "source": "simulated live feed (demo)"}
        elif s.id.startswith("osm-"):
            osm_ids.append(s.id)
        elif s.id.startswith("ocm-"):
            ocm_ids.append(s.id)
        else:
            result[s.id] = {"status": "unknown", "ok": True, "note": "No status source for this station.", "source": "none"}
    for fetch, ids, label in ((_osm, osm_ids, "OpenStreetMap"), (_ocm, ocm_ids, "Open Charge Map")):
        if not ids:
            continue
        try:
            got = fetch(ids)
        except Exception as e:  # noqa: BLE001 - a failed re-check is "unknown", never "fine"
            got = {}
            for i in ids:
                result[i] = {"status": "unknown", "ok": True, "source": label,
                             "note": f"Couldn't re-check right now ({type(e).__name__}); last known data kept."}
        for i, v in got.items():
            v["source"] = label
            result[i] = v
            _cache[i] = (now, v)
        for i in ids:
            result.setdefault(i, {"status": "unknown", "ok": True, "source": label, "note": "No status returned."})
    for v in result.values():
        v.setdefault("free", None); v.setdefault("total", None)
        v["checked_at"] = _now()
        v["verified"] = False      # never claim a charger is verified free/working
    return result
