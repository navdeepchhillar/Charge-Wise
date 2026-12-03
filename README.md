# Chargewise

**An EV trip assistant: say where you're going, and it plans the charging stops along the real route, watches
your (estimated) battery while you drive, re-checks the chargers, and tells you out loud when something changes.**

> "I'm going to Gurgaon sector 65 at Suncity. I have 25% battery." → route, chargers along it, detours, stops,
> arrival battery, spoken summary. Free services only: Web Speech API, OSRM, OpenStreetMap (Nominatim, Photon,
> Overpass), optional free Open Charge Map key.

## New in v3: trip assistant

| Objective | What it does | How (all free) |
|---|---|---|
| 🎤 **Voice assistant** | Speak or type: destination, battery, reserve, charge-to, car, preference, A/C, cruise speed, start/stop, "charger not working", "how much battery?", "mute". English + basic Hinglish. | Browser **Web Speech API** (Chrome/Edge/Safari) → rule-based **intent parser** (`chargewise/intent.py`, offline, deterministic) → optional **AI fallback** only for sentences the rules miss (`chargewise/llm.py`: free Gemini key, or any OpenAI-compatible API; output validated) |
| 🧭 **Destination routing** | "Take me to …" or type in *To* (with suggestions) → real driving route on the map, Google Maps hand-off with the stops as waypoints. | **Nominatim → Photon** geocoding (`geocode.py`) · **OSRM route** with per-segment speeds (`routing.py`) |
| 🛣️ **Long trips, managed** | Chargers in a 5 km corridor, real-road detour per station, multi-stop plan (as far as is safe, best scores, charge only what the rest of the trip needs). During the ride: GPS → progress on route → re-plan every minute, on leaving the route, on low battery, on a reported problem. | **Overpass** corridor boxes (+ **OCM** polyline with a key) · **OSRM table** for detours · `trip.py` |
| 🔊 **Spoken results** (toggle) | Plan summary, new next stop, re-routing, low battery, approaching a stop, station problems. Never repeats itself within 20 s. | Browser **speechSynthesis** (en-IN voice when available) |
| ⚡ **Speed-aware battery** | Consumption depends on speed (drag ∝ v²), the car (mass, Cd, frontal area), A/C and stop-and-go. GPS speed drives the live estimate; your highway cruise speed drives the plan. 15 Indian/global EVs. | Road-load physics, normalised to each car's real-world figure (`energy.py`) |
| 🌍 **Real-world data** | Real stations (OSM/OCM), real ₹/kWh where listed (OSM `charge`, OCM `UsageCost`), status re-checks during the ride, ML queue estimate, data-quality grades. | `providers.py`, `status.py`, `enrich.py` |
| 🛡️ **Reliability** | Cache, stale-on-error, polite pacing (Nominatim 1 req/s), retries with backoff + `Retry-After`, circuit breaker, partial results, browser-side Overpass fallback, synthetic fallback (labelled). | `chargewise/net.py` |
| ⚠️ **Safety** | Battery is always labelled **estimate**; charger status is **"reported, not verified"**; unknown plugs are "check first"; unknown power is planned at slow AC; plans keep a 10% energy margin + the reserve. | everywhere, in UI, API and speech |

### Pipeline

```
 🎤 "I'm going to Gurgaon sector 65 at Suncity. I have 25% battery."
  │ 1. Speech recognition      Web Speech API (browser) → text
  │ 2. Intent parser           POST /api/intent → {set_battery: 25, plan_trip: "Gurgaon sector 65 at Suncity"}
  │ 3. State update            car / battery / reserve / preference in the UI; GPS fix if needed
  │ 4. Geocoding               Nominatim → Photon, spoken variants, match-scored ("sector 65" must match)
  │ 5. Route                   OSRM route: geometry + per-segment distance & speed
  │ 6. Charger discovery       Overpass corridor boxes (+ OCM polyline) → stations ≤ 5 km from the route
  │ 7. Feasibility & detour    speed-aware energy profile; OSRM table junction ↔ station (both ways)
  │ 8. Ranking                 existing engine (ML queue, live feed, cost, reliability) + route km + detour
  │ 9. Stops + results         greedy multi-stop plan → map, stop cards, spoken summary
  ▼
 ▶ Ride: GPS (or 🎬 simulated) → estimated battery at measured speed → re-plan / re-check → spoken updates
```

Chargewise follows a car along a route (simulated, or your real GPS), watches the battery, and every
second re-ranks every charging station by how quickly, cheaply and safely it gets you charged. It explains
each choice in plain words, warns you before the battery gets critical, and avoids flip-flopping between
near-equal stations.

> **Live GPS mode uses real data:** your phone's location and clock, real charging stations around you from
> OpenStreetMap (worldwide, no key), and real road distance/time from OSRM. **Simulated mode** uses a
> synthetic, seeded Bengaluru network so the demo is repeatable. Prices and live plug occupancy are not
> published openly, so they are missing (real) or simulated (synthetic). Always check before you go.

▶ **How to run it:** [howtorun.md](howtorun.md)

---

## What it does

| | |
|---|---|
| 🚗 **Simulated ride** | A virtual car drives one of four routes (city commute, airport run, Whitefield, Bengaluru → Mysuru highway) at 10×–300× speed, with rush-hour traffic and realistic battery drain. |
| 📍 **Live GPS (real data)** | Your phone's location → real stations within ~15 km from OpenStreetMap (cached per area: the server for 30 min, the phone for 24 h) → real road km/minutes from OSRM for the nearest candidates → ranked. Battery drops as you drive (estimated from distance; correct it with the slider). 2-wheeler and battery-swap stations are filtered out. |
| 🏆 **Best stop, with reasons** | "On your route, 6 km ahead · Fast DC 60 kW · 3 of 4 plugs free right now · 98% uptime", plus warnings such as "Needs a U-turn on the highway". |
| ⚠️ **Alerts** | *Plan*: you can't finish the route on this charge. *Charge now*: battery low; the ride pauses so you can act. *Stranded*: nothing reachable. |
| ⚡ **Charge here** | Simulates the detour, queue and charge (with the DC slow-down above 80%), then continues the ride. |
| 🧭 **Navigate** | Opens Google Maps directions to the chosen station. |
| 📊 **Trip summary & decision log** | Stops, money spent, minutes charging, and every time the pick changed and why. |
| 🗺️ **Check any spot** | While paused, click the map to see the best stop from there. |
| 👋 **Onboarding** | Four "Continue" steps: welcome → your car → battery → simulated or live. |

## Architecture

```
 Browser (ui/index.html, Leaflet + vanilla JS)
   │  every ~0.6 s: POST /api/ride/state {route, car, start battery, elapsed seconds, preference…}
   │  live mode:    POST /api/recommend  {lat, lng, battery, now…}
   ▼
 FastAPI (app.py) ── stateless, one Vercel Python function
   ├─ chargewise/simulator.py   where is the car after N seconds? speed = road × rush hour × traffic;
   │                            energy = km × Wh/km × road factor; strands at 0%
   ├─ chargewise/ranking.py     scores every station from the car's position (below)
   │     ├─ chargewise/routing.py      real road km / minutes (OSRM table API), nearest candidates, cached
   │     ├─ chargewise/live.py         simulated live feed for synthetic stations: free plugs, faults
   │     ├─ chargewise/queue_model.py  ML queue wait (decision tree, data/model.json)
   │     └─ chargewise/providers.py    stations: synthetic network, or real ones (OpenStreetMap via
   │                                   Overpass, + Open Charge Map with a key), cached per ~5 km area
   ├─ chargewise/data.py        routes, vehicle profiles, synthetic station network (seeded)
   └─ chargewise/geo.py         haversine, bearings, polyline position/projection
```

**Live GPS data flow.** On the first fix in an area the browser calls `GET /api/stations/near` once
(Overpass can take 5–30 s; the server races three mirrors) and keeps the answer for 24 h. Every ~4 s it
then sends its position, battery and those stations to `POST /api/recommend`, which adds OSRM road
distances and returns the ranking in under a second. If anything external fails, the app says so and
falls back (estimated distances, or synthetic stations) instead of breaking.

**Stateless by design.** The server keeps no ride session: a ride "leg" is fully described by the route,
car, start km, start battery and start clock, and the browser sends the elapsed time. Any server instance
gives the same answer, which is what makes it work on serverless (Vercel) and scale horizontally. After a
charging stop, the browser just starts a new leg from the current km.

## How a station is ranked

For each station within the search radius, from the car's **current** position:

1. **Distance and time**: real road km and minutes from OSRM for the nearest candidates in live mode (confirmed stations first), plus a rush-hour slowdown; otherwise straight line × road factor (city 1.32, highway 1.12) at a speed by road type and hour.
2. **Energy and arrival battery**: Wh/km × 1.10 safety margin (× 1.12 on highways). Arriving below the reserve ⇒ **excluded**.
3. **Hard filters**: wrong connector, offline, private, closed when you'd arrive, or a live fault ⇒ **excluded**; unknown status/connector ⇒ **check first**. A confirmed station always beats a "check first" one; if *nothing* nearby is confirmed (common in sparse real data) the best unconfirmed one is shown, clearly labelled.
4. **Queue**: the ML model predicts the wait at your arrival hour; the live feed adjusts it (all plugs busy ⇒ at least 8 min; plugs free and you're close ⇒ much shorter).
5. **Charging time**: to your target %, at min(station kW, car kW), with DC dropping to 45% power above 80%.
6. **Cost**: kWh delivered ÷ 0.92 efficiency × ₹/kWh.
7. **Route fit**: on a route only the *extra* driving counts. Stations ahead cost ~0, stations behind cost 2× the way back (+4.5 km U-turn on highways).
8. **Score**: 7 components in 0..1 (travel, wait, charge, cost, battery buffer, reliability/uptime, detour), weighted by the preference:

| Preference | travel | wait | charge | cost | buffer | reliability | detour |
|---|---|---|---|---|---|---|---|
| Balanced | .20 | .15 | .20 | .10 | .10 | .15 | .10 |
| Fastest | .25 | .25 | .30 | – | .05 | .10 | .05 |
| Cheapest | .10 | .10 | .10 | .45 | .10 | .10 | .05 |
| Reliable | .10 | .10 | .10 | .05 | .20 | .35 | .10 |

9. **Stickiness**: the current pick gets +4 points, so it only changes when another station is clearly better.

### Filling gaps in open data (`chargewise/enrich.py`)

Open data rarely has prices and, in India, often lacks plug type and power. Every station gets a grade:

| Grade | Meaning | How it's ranked |
|---|---|---|
| ✓ **confirmed** | plug type and power come from the data | normal |
| ≈ **likely** | filled from the operator: Tata Power EZ Charge, Statiq, ChargeZone, Jio-bp pulse, Zeon, Glida, Shell Recharge, Magenta, car dealerships → CCS2 + Type 2 with a typical power | usable, −3 points, "confirm in the operator's app" |
| ? **unknown** | no plug information | "check first"; shown as best only if nothing better exists |

Missing prices are estimated from typical Indian public tariffs (AC ₹13, DC ₹19, DC ≥50 kW ₹22 per kWh) and
always shown as "est.". EESL/BESCOM chargers stay unknown with a note: many are Bharat DC-001, which most
CCS2 cars can't use.

## API

| Method | Path | |
|---|---|---|
| GET | `/` | the app |
| GET | `/api/health` | status, model version, station count, whether real stations are enabled |
| GET | `/api/vehicles` · `/api/routes` · `/api/routes/{id}` · `/api/stations` | reference data |
| GET | `/api/stations/near?lat=&lng=` | real stations around a point (OpenStreetMap / Open Charge Map) |
| POST | `/api/recommend` | rank stations from any `lat, lng, soc` (+ `route_id`, `progress_km`, `preset`, `source`, `stations`, `road_routing`, …) |
| POST | `/api/ride/state` | simulated telemetry after `elapsed_s` + the recommendation from there |
| GET | `/api/model-metrics` | queue model metrics |
| POST | `/api/intent` | `{text}` → intents + slots (destination, origin, battery_pct, reserve_pct, target_pct, preset, vehicle_id, ac, highway_kmh, voice) |
| GET | `/api/geocode?q=&lat=&lng=` | place → coordinates (Nominatim, Photon fallback), best match first |
| POST | `/api/trip/plan` | origin (`lat,lng` or `origin_query`) + destination (`dest_lat,dest_lng` or `destination_query`) + `soc`, car, reserve, target, preset, `ac`, `highway_kmh` → route, stops, arrival, corridor stations, speech, disclaimers. Mid-ride: send back `route` + `stations`, `avoid_ids`, `sticky_next_id` |
| POST | `/api/stations/status` | re-check up to 30 stations (simulated feed / OpenStreetMap / Open Charge Map); `verified` is always `false` |
| GET | `/api/energy/{vehicle_id}?speed=` | speed-aware consumption curve (Wh/km) |

Interactive docs at `/docs` (FastAPI Swagger UI).

## Project layout

```
app.py                 FastAPI app + Vercel entry point
chargewise/            engine: geo, data, simulator, ranking, live feed, providers, queue model
  intent.py            v3: voice/text → intents + slots (rule-based, free, offline)
  geocode.py           v3: Nominatim → Photon geocoding with spoken-variant rewriting and match scoring
  trip.py              v3: route → energy profile → corridor chargers → detours → ranking → stops
  energy.py            v3: speed-aware Wh/km per car (road-load physics, normalised)
  status.py            v3: station re-checks during a ride (never "verified")
  net.py               v3: cache, pacing, retries, circuit breaker for free public APIs
ui/index.html          single-page app (no build step)
data/                  stations.json (9 fixtures), model.json (queue tree), metrics.json
ml/train.py            retrains the queue model (needs requirements-ml.txt)
tests/                 163 pytest tests (external services mocked)
docs/VALIDATION.md     what is tested and what is not claimed
```

## From the previous version

The original was a ChatGPT "Sites" app (vinext + Cloudflare Workers) that could not deploy to Vercel, and its
Python core only computed distances from one fixed starting point: move more than 300 m and every station lost
its distance, so a moving car never got a recommendation. This version replaces it with a single
FastAPI service + static page, computes everything from the live position, and adds the ride simulator, live
feed, alerts, stickiness, route awareness and live GPS. The trained queue model is reused unchanged.

## Branches and deployments

```
feature/*  ──PR──▶  develop  ──PR (after review)──▶  main
   │                   │                               │
 Vercel preview      Vercel preview = staging         Vercel production
```

- Work happens on `feature/<name>` branches and is merged into `develop` through a pull request.
- Every pushed branch gets its own Vercel **preview** URL, so it can be tested before it goes anywhere.
- `develop` is the staging site. `main` is **production** and only changes when the `develop → main`
  pull request is approved and merged. Nothing is deployed to production directly.

## Roadmap (real-world)

- Real plug availability and prices via OCPI / operator APIs (Tata Power EZ Charge, Statiq, ChargeZone…):
  swap `live.availability()` and fill `price_per_kwh`; nothing else changes.
- Own OSRM / Overpass instances (set `OSRM_URL`, `OVERPASS_URLS`) for production traffic.
- Elevation and temperature in consumption.
- Car telemetry (OBD / manufacturer APIs) instead of distance-based battery estimates.
- Retrain the queue model on real session logs; reliability from real uptime history.
- Accounts: saved cars, favourite networks, charging cards, trip history.
