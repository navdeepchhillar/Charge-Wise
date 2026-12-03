# Validation

What is checked, how, and what is NOT claimed.

## Automated (`pytest`, 163 tests)

| Area | What the tests prove |
|---|---|
| Moving vehicle (the original bug) | A recommendation exists from 5 points along each of the 4 routes; distances change as the car moves; same input gives the same output. |
| Safety rules | The best station is always reachable with the reserve left; out-of-reach, offline, private, wrong-connector (CHAdeMO-only) and closed-at-arrival stations are excluded; unknown-status stations are "check first", never best. |
| Alerts | `stranded` when nothing is reachable, `charge_now` when low, `plan` when the route can't be finished on the current charge. |
| Scoring | Presets change the pick (cheapest is cheaper, fastest is faster than the median); on a route, stations ahead win over ones behind (highway U-turn cost); the current pick is sticky unless another station is clearly better; DC taper above 80%; AC is slow. |
| Simulator | Starts at the route start; never goes backwards; battery only drains; finishes; strands on the highway with 25%; a new leg after charging continues from the same km; rush hour is slower; the clock rolls over midnight and the day changes. |
| Live feed | Free plugs stay within 0..total, stable inside a 5-minute tick, change across ticks, are busier at rush hour; faults happen and exclude the station; `live=false` disables it. |
| Real stations | OpenStreetMap tags map to the schema (sockets → CCS2/Type 2/CHAdeMO, power, capacity, opening hours); 2-wheeler and battery-swap stations are dropped; unlisted power is assumed and flagged; Open Charge Map merges in with a key (duplicates within 60 m dropped); one provider failing still gives real data; all failing falls back to synthetic with a warning; results and failures are cached per area; client-supplied stations are ranked. Network mocked. |
| Road routing | OSRM distances/times replace estimates (with rush-hour slowdown), confirmed stations are routed first, one call per position (cached), failure falls back to estimates with a warning. |
| Gap filling | Known networks get likely CCS2 + Type 2 and a typical power (name or operator field); tagged data is kept and stays confirmed; only missing fields are filled; EESL/BESCOM stay unknown with a Bharat DC-001 note; missing prices are estimated by charger type and labelled; published prices kept; likely stations are usable but lose to an equally placed confirmed one; enrichment is idempotent. |
| Unconfirmed best | With no confirmed station nearby the best unconfirmed one is shown and flagged; a confirmed one always wins. |
| API | Every endpoint, 404/422 validation, page served, `/api/ride/state` under 150 ms. |
| **v3 · Intent parser** | 22 spoken/typed sentences (English + basic Hinglish): destination incl. "from A to B", battery vs reserve vs charge-to never confused, car by alias, preference, A/C, cruise speed, voice on/off, start/stop, report a broken charger, questions (battery, range, ETA, next stop); small talk is "unknown". |
| **v3 · Energy model** | Every car matches its mixed Wh/km at 50 km/h; consumption rises with speed (≈1.1–1.5× at 100 km/h); a crawl costs more than steady city driving; A/C off saves; an aerodynamic car (BYD Seal) suffers less at speed than a boxy SUV. |
| **v3 · Reliability layer** | 503 is retried, the answer is cached, an expired entry is served stale when the host fails; 3 failures open the circuit (no more calls to a dead host); 404 is not retried. |
| **v3 · Geocoding** | Spoken variants ("Gurgaon sector 65 at Suncity" → "Suncity, gurugram sector 65", …); the result that matches the sector number wins and the response says the exact place wasn't found; Photon is used when Nominatim fails; all failing raises a clean 503. |
| **v3 · Trip planner** | Low battery ⇒ a reachable first stop and arrival with the reserve; full battery ⇒ no stop; 120 km/h cruise needs >20% more energy, A/C off less; a hopeless trip is "infeasible" with the reason; a reported station is avoided; a re-plan reuses the route (no router call) and re-routes when 3 km off it; the sticky next stop is kept when close; missing station data is never reported as "infeasible" (browser fallback offered); destination by name returns alternatives. |
| **v3 · Status re-check** | Never `verified`; a station gone from OpenStreetMap is "offline"; a failed re-check is "unknown" (not "fine"); simulated faults are reported. |
| **v3 · Open data** | Price parsing (₹/kWh, Rs/unit, free; per-minute and foreign currencies ignored); OSM `charge` tag becomes a real price; polyline encoding matches Google's reference; corridor boxes cover the whole route. |

## Manual (browser)

- Onboarding: 4 steps (welcome, car, battery, mode), Back/Skip/Escape, remembered per browser.
- Simulated ride: Mysuru highway at 35%: warned at km 0 that the route can't be finished, auto-paused at ~17%, "Charge here" took it to 80% and the car finished with ~50%. Without charging it strands at km ~98.
- Live GPS with real data (fed positions, real OpenStreetMap + OSRM): Connaught Place, Delhi at 18%: 117 real stations loaded in ~9 s; best = EESL 60 kW DC (CCS2/CHAdeMO/Type 2), 9.1 km / 13 min by road, "Charge now"; distance updated as the car moved. Koramangala, Bengaluru: 29 stations; 2-wheeler chargers (Ola, Ather, swap stations) removed.
- Live GPS: real clock, battery estimate drops with distance, Navigate opens Google Maps directions from the device's location.
- Phone width (375 px): no horizontal scroll.

## Manual (browser, v3, real free services)

- Typed "From India Gate to Gurgaon sector 65 at Suncity. I have 25% battery": intent parsed, Nominatim/Photon geocoded, OSRM route 22.6 km / 29 min, 75 real OpenStreetMap chargers within 5 km of the route, "No charging needed, arrive ~17% (estimated)" spoken.
- "From MG Road Bengaluru to Mysore Palace, I have 30% battery" (Nexon): 142 km OSRM route, 167 Wh/km average at route speeds, one stop planned. Public Overpass servers were overloaded (HTTP 429/502/504): the planner used partial real data or the labelled synthetic network, said so, and the browser tried the missing areas itself.
- 🎬 Simulate at 120×: car followed the route, estimated battery drained at the speed-dependent rate (≈170 Wh/km at 80 km/h), simulated charge at the stop, re-plan ("you no longer need to charge"), approach status check, "arrived with ~30%, estimated".
- Mid-ride commands: "the charger is not working" (stop avoided, re-planned, announced), "battery is 40 percent" (re-planned), "how much battery do I have" (answer says estimated), "mute".
- Phone width (375 px): assistant, plan card and buttons fit.
- Not testable here: microphone and speech output (the test browser has no audio). Both use the browser's built-in Web Speech API; voice input works in Chrome, Edge and Safari (HTTPS or localhost).

## Not claimed

- Stations, prices, traffic, plug availability and faults are **synthetic** (deterministic, seeded). The queue model was trained on simulated sessions (`ml/train.py`, metrics in `data/metrics.json`): test MAE 5.06 min vs 5.22 baseline. It is not validated on real chargers.
- Routes are polylines between real place coordinates, not turn-by-turn road routing.
- Open Charge Map has not been exercised with a real key. OpenStreetMap coverage and tag quality vary by city.
- Real prices and live occupancy are not available from open data. Where OpenStreetMap (`charge` tag) or Open Charge Map (`UsageCost`) lists a ₹/kWh price it is used and labelled with its source; otherwise prices are typical-tariff estimates.
- **Battery during a trip is an estimate** (start value × distance × speed-aware consumption). It is not read from the car and drifts with wind, slopes, temperature, load and driving style; the driver can correct it by voice at any time.
- **Charger status is never verified**: OpenStreetMap re-checks only catch stations removed/disused/made private; Open Charge Map status is community-reported. The app says "reported", never "available".
- Public OSRM / Nominatim / Overpass servers are free but rate-limited and sometimes overloaded; production use should point `OSRM_URL`, `NOMINATIM_URL`, `OVERPASS_URLS` at own or paid-hosted instances and add a free `OCM_API_KEY`.
