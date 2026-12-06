"""
app.py — Chargewise web app (FastAPI). Also the Vercel entry point.
--------------------------------------------------------------------
Run:  uvicorn app:app --port 8000      then open http://127.0.0.1:8000

Endpoints
  GET  /                    the live ride map (ui/index.html)
  GET  /api/health          status, model version, counts
  GET  /api/vehicles        vehicle profiles
  GET  /api/routes          ride routes (summary); /api/routes/{id} adds the full path
  GET  /api/stations        the synthetic station network
  GET  /api/stations/near   real stations around a point (OpenStreetMap / Open Charge Map)
  POST /api/stations/map    map OpenStreetMap elements the browser fetched itself (fallback)
  POST /api/recommend       rank stations from any position + battery level
  POST /api/ride/state      simulated car after N seconds + best station from there
  GET  /api/model-metrics   queue-wait model metrics (ml/train.py output)

  Trip assistant (v3)
  POST /api/intent          understand a spoken/typed sentence (destination, battery, reserve, car, commands)
  GET  /api/geocode         place name → coordinates (Nominatim, Photon fallback; free)
  POST /api/trip/plan       destination route + chargers along it + detours + stops (also re-plans mid-ride)
  POST /api/stations/status re-check stations during a ride (never claims "verified")
  GET  /api/energy/{id}     speed-aware consumption curve for a car
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response

from chargewise import data, energy, geocode, intent, llm, net, status, tts
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from chargewise.providers import FETCH_RADIUS_KM, OVERPASS_URLS, map_osm_elements, ocm_enabled, overpass_query, real_stations
from chargewise.queue_model import version as model_version
from chargewise.ranking import RankRequest, rank
from chargewise.simulator import RideRequest, ride_state
from chargewise.ranking import StationIn
from chargewise.trip import DISCLAIMERS, TripRequest, plan

ROOT = Path(__file__).parent
STARTED = time.time()

app = FastAPI(title="Chargewise", version="3.1.0",
              description="EV trip assistant: destination routing, charging stops along the route, voice control "
                          "and live re-planning. Battery levels and charger availability are estimates.")
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(ROOT / "ui" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    return {"status": "ok", "model_version": model_version(), "stations": len(data.stations()),
            "routes": len(data.ROUTES), "vehicles": len(data.VEHICLES), "uptime_s": round(time.time() - STARTED, 1),
            "data": "synthetic", "real_stations": ocm_enabled(), "version": app.version,
            "upstreams": net.status(), "disclaimers": DISCLAIMERS, "ai_fallback": llm.enabled(), "voice": {"server": tts.enabled(), "last_error": tts.last_error}}


@app.get("/api/vehicles")
def vehicles():
    return [{"id": k, **v, "consumption": energy.public_curve(k)} for k, v in data.VEHICLES.items()]


@app.get("/api/routes")
def routes():
    return [{k: x for k, x in data.route_public(rid).items() if k != "path"} for rid in data.ROUTES]


@app.get("/api/routes/{route_id}")
def route_detail(route_id: str):
    if route_id not in data.ROUTES:
        raise HTTPException(404, f"Unknown route '{route_id}'")
    return data.route_public(route_id)


@app.get("/api/stations")
def stations():
    return data.stations()


@app.get("/api/stations/near")
def stations_near(lat: float = Query(ge=-90, le=90), lng: float = Query(ge=-180, le=180)):
    """Real stations around a point (OpenStreetMap, + Open Charge Map with a key). Slow on a cold area (Overpass);
    the browser calls this once per area in the background and caches the answer."""
    try:
        found, used = real_stations(lat, lng)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, {"message": "Real station data unavailable from the server right now.",
                                  "error": f"{type(e).__name__}: {e}"[:300],
                                  # the browser can ask OpenStreetMap itself and send the result to /api/stations/map
                                  "browser_fallback": {"urls": OVERPASS_URLS, "query": overpass_query(lat, lng, 20)}})
    return {"stations": found, "sources": used, "count": len(found), "lat": lat, "lng": lng,
            "attribution": "© OpenStreetMap contributors (ODbL)" + (", Open Charge Map" if "Open Charge Map" in used else "")}


class OsmElements(BaseModel):
    elements: List[Dict] = Field(max_length=5000)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


@app.post("/api/stations/map")
def stations_map(body: OsmElements):
    """Map raw OpenStreetMap (Overpass) elements the browser fetched itself into our station schema."""
    found = map_osm_elements(body.elements)
    return {"stations": found, "sources": ["OpenStreetMap"], "count": len(found), "lat": body.lat, "lng": body.lng,
            "attribution": "© OpenStreetMap contributors (ODbL)", "radius_km": FETCH_RADIUS_KM, "via": "browser"}


@app.post("/api/recommend")
def recommend(req: RankRequest):
    if req.route_id is not None and req.route_id not in data.ROUTES:
        raise HTTPException(422, f"Unknown route '{req.route_id}'")
    try:
        return rank(req)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.post("/api/ride/state")
def ride(req: RideRequest):
    try:
        return ride_state(req)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/model-metrics")
def model_metrics():
    return json.loads((ROOT / "data" / "metrics.json").read_text())


# ── Trip assistant ──────────────────────────────────────────────────────────
class IntentIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    context: Optional[Dict] = Field(None, description='app state: {"awaiting": "battery"|"destination"|"confirm", '
                                                       '"has_plan": bool, "trip_active": bool, "destination": str}')


@app.post("/api/intent")
def parse_intent(body: IntentIn):
    """Rule-based (free, offline) understanding of what the driver said; an optional AI model (Gemini free tier
    or any OpenAI-compatible API, see chargewise/llm.py) only for sentences the rules don't understand."""
    ctx = {k: v for k, v in (body.context or {}).items()
           if k in ("awaiting", "has_plan", "trip_active", "destination", "mode") and isinstance(v, (str, bool))}
    r = intent.parse(body.text, ctx)
    r["understood_by"] = "rules"
    if llm.enabled() and _needs_ai(r):
        ai = llm.parse(body.text, ctx)
        if ai:
            guessed = r["confidence"] < 0.5
            rule_slots = {} if guessed else r["slots"]
            rule_intents = [] if guessed or r["intents"] == ["unknown"] else r["intents"]
            # the AI fills gaps; anything the rules parsed exactly wins
            slots = {**ai["slots"], **rule_slots}
            intents = list(dict.fromkeys(rule_intents + ai["intents"])) or ["unknown"]
            r.update(intents=intents, slots=slots, confidence=0.75, understood_by="ai" if not rule_intents else "rules+ai")
        elif r["confidence"] < 0.5 and not _short_place(r):
            # the rules only guessed and the AI didn't back the guess: ask again rather than act on it
            r.update(intents=["unknown"], slots={}, confidence=0.2)
    if r["intents"] == ["unknown"]:
        r["reply"] = "Sorry, I couldn't fully understand that. Could you say it again?"
    return r


def _short_place(r: Dict) -> bool:
    return len(r["normalized"].split()) <= 3


_PLACE_HINT = re.compile(r"\b(to|towards|before|till|until|reach|reaching|for|near|jana|jaana|pahunch\w*)\b", re.I)


def _needs_ai(r: Dict) -> bool:
    """Only ask the AI when the rules didn't understand, only guessed, or likely missed a place name."""
    if r["intents"] == ["unknown"] or r["confidence"] < 0.5:
        return True
    words = len(r["normalized"].split())
    return "destination" not in r["slots"] and words >= 6 and bool(_PLACE_HINT.search(r["normalized"]))


class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    applied: str = Field("", max_length=1500, description="what the app just did / its rule-based reply")
    state: Optional[Dict] = Field(None, description="battery, range, destination, route options, next stop, rerouted")


@app.post("/api/chat")
def chat(body: ChatIn):
    """Conversation mode ("Chiku"): a reply of at most 2 sentences from the free LLM, using only facts in `state`.
    No key, a 6 s timeout or a 429 -> the rule-based reply (`applied`) so the mode keeps working."""
    state = body.state if body.state and len(json.dumps(body.state)) <= 4000 else {}
    reply = llm.chat(body.text, body.applied, state)
    if reply:
        return {"reply": reply, "source": "ai"}
    return {"reply": body.applied or "Sorry, I didn't catch that. Could you say it again?", "source": "rules"}


class TtsIn(BaseModel):
    text: str = Field(min_length=1, max_length=600)


@app.post("/api/tts")
def text_to_speech(body: TtsIn):
    """Chiku's voice as WAV (free Groq / Gemini TTS). 503 = no voice available: the page uses the browser's voice."""
    audio = tts.speak(body.text)
    if not audio:
        raise HTTPException(503, "server voice unavailable")
    return Response(audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.get("/api/geocode")
def geocode_place(q: str = Query(min_length=2, max_length=200), lat: Optional[float] = Query(None, ge=-90, le=90),
                  lng: Optional[float] = Query(None, ge=-180, le=180)):
    try:
        return geocode.geocode(q, (lat, lng) if lat is not None and lng is not None else None)
    except net.UpstreamError as e:
        raise HTTPException(503, f"Place search is unavailable right now ({e.reason}). Try again in a minute.")


@app.post("/api/trip/plan")
def trip_plan(req: TripRequest):
    try:
        return plan(req)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except net.UpstreamError as e:
        raise HTTPException(503, f"Place search is unavailable right now ({e.reason}). Try again in a minute.")
    except ValueError as e:
        raise HTTPException(422, str(e))


class StatusIn(BaseModel):
    stations: List[StationIn] = Field(min_length=1, max_length=30)
    hour: int = Field(12, ge=0, le=23)
    minute: int = Field(0, ge=0, le=59)
    day: int = Field(2, ge=0, le=6)


@app.post("/api/stations/status")
def stations_status(body: StatusIn):
    return {"status": status.check(body.stations, body.day, body.hour, body.minute),
            "disclaimer": "Reported status only: no open source verifies that a charger is free or working right now."}


@app.get("/api/energy/{vehicle_id}")
def energy_curve(vehicle_id: str, speed: Optional[float] = Query(None, ge=0, le=200), ac: bool = True):
    if vehicle_id not in data.VEHICLES:
        raise HTTPException(404, f"Unknown vehicle '{vehicle_id}'")
    out = {"vehicle_id": vehicle_id, **energy.public_curve(vehicle_id), "estimate": True}
    if speed is not None:
        out["wh_per_km"] = energy.interp(vehicle_id, speed, ac)
    return out
