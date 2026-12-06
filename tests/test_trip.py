"""v3 trip assistant: intent parser, energy model, geocoding, reliability layer, trip planner, status, API.
All external services (Nominatim, Photon, OSRM, Overpass) are mocked: no network."""
import io
import urllib.error

import pytest
from fastapi.testclient import TestClient

from app import app
from chargewise import data, energy, geocode, net, providers, status, trip
from chargewise.intent import parse
from chargewise.ranking import StationIn

client = TestClient(app)


# ── intent parser ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,intents,slots", [
    ("I'm going to Gurgaon sector 65 at suncity. I have 25% battery.", {"set_battery", "plan_trip"},
     {"battery_pct": 25, "destination": "Gurgaon sector 65 at suncity"}),
    ("Take me to Mysore palace with 40 percent battery and keep 15% reserve", {"plan_trip", "set_battery", "set_reserve"},
     {"battery_pct": 40, "reserve_pct": 15, "destination": "Mysore palace"}),
    ("battery is twenty five percent", {"set_battery"}, {"battery_pct": 25}),
    ("my battery is at 62", {"set_battery"}, {"battery_pct": 62}),
    ("charge up to 90%", {"set_target"}, {"target_pct": 90}),
    ("set reserve to 12 percent and charge to 85 percent", {"set_reserve", "set_target"}, {"reserve_pct": 12, "target_pct": 85}),
    ("I drive a Tata Nexon", {"set_vehicle"}, {"vehicle_id": "nexon-ev"}),
    ("switch to ioniq 5", {"set_vehicle"}, {"vehicle_id": "ioniq-5"}),
    ("prefer cheapest chargers", {"set_preset"}, {"preset": "cheapest"}),
    ("turn off the AC", {"set_ac"}, {"ac": False}),
    ("mute", {"set_voice"}, {"voice": False}),
    ("turn on voice", {"set_voice"}, {"voice": True}),
    ("find the nearest charger", {"find_nearby"}, {}),
    ("start the ride", {"start_ride"}, {}),
    ("stop navigation", {"stop_ride"}, {}),
    ("the charger is not working", {"report_issue"}, {}),
    ("how much battery do I have", {"ask_battery"}, {}),
    ("when will I reach", {"ask_eta"}, {}),
    ("from Connaught Place to Cyber Hub Gurgaon", {"plan_trip"}, {"origin": "Connaught Place", "destination": "Cyber Hub Gurgaon"}),
    ("mujhe Noida sector 18 jana hai", {"plan_trip"}, {"destination": "Noida sector 18"}),
    ("drive to Jaipur at 100 km/h, cheapest chargers, reserve 15", {"plan_trip", "set_speed", "set_preset"},
     {"highway_kmh": 100, "preset": "cheapest", "destination": "Jaipur"}),
    ("Connaught Place", {"plan_trip"}, {"destination": "Connaught Place"}),
])
def test_intent_parser(text, intents, slots):
    r = parse(text)
    assert set(r["intents"]) == intents
    for k, v in slots.items():
        assert r["slots"][k] == v, (k, r["slots"])


def test_battery_is_not_confused_with_reserve_or_target():
    s = parse("I have 30% battery, keep 10% reserve and charge up to 90%")["slots"]
    assert (s["battery_pct"], s["reserve_pct"], s["target_pct"]) == (30, 10, 90)


def test_small_talk_is_not_a_place():
    assert parse("hello")["intents"] == ["smalltalk"]
    assert "destination" not in parse("hello")["slots"]


@pytest.mark.parametrize("text", ["cancel everything", "cancel it all", "never mind", "forget it", "stop everything",
                                  "clear the plan", "start over", "cancel", "reset", "cancel the trip to Rajiv Chowk"])
def test_cancel_is_never_a_destination(text):
    r = parse(text)
    assert r["intents"] == ["cancel"] and "destination" not in r["slots"]


@pytest.mark.parametrize("text,pct", [
    ("battery 40", 40), ("40 percent left", 40), ("I'm at 35", 35), ("car is at 60%", 60), ("half battery", 50),
    ("fully charged", 100), ("battery shows 72", 72), ("soc 55", 55), ("I have 30", 30), ("only 18% now", 18),
    ("it's showing forty two percent", 42), ("battery's 64 percent", 64), ("I still have 22 left", 22),
    ("30 percent, keep 10% reserve", 30)])
def test_battery_said_many_ways(text, pct):
    assert parse(text)["slots"].get("battery_pct") == pct


def test_bare_number_answers_the_battery_question():
    assert "battery_pct" not in parse("40")["slots"]
    assert parse("40", {"awaiting": "battery"})["slots"]["battery_pct"] == 40


def test_sentences_are_not_guessed_as_places():
    for t in ("can you do something about this", "what is going on", "I want that one"):
        assert parse(t)["intents"] == ["unknown"]
    assert parse("Mysore Palace")["slots"]["destination"] == "Mysore Palace"
    assert parse("Mysore Palace", {"awaiting": "destination"})["confidence"] > 0.5


# ── energy model ──────────────────────────────────────────────────────────────
def test_mixed_figure_at_reference_speed():
    for vid, v in data.VEHICLES.items():
        assert energy.wh_per_km(vid, 50) == pytest.approx(v["wh_per_km"], rel=0.01)


def test_faster_driving_drains_faster():
    for vid in data.VEHICLES:
        w = [energy.wh_per_km(vid, s) for s in (50, 80, 100, 120)]
        assert w == sorted(w) and 1.1 < w[2] / w[0] < 1.5 and w[3] / w[0] < 1.8


def test_crawl_costs_more_than_steady_city_driving_and_ac_off_saves():
    assert energy.wh_per_km("nexon-ev", 10) > energy.wh_per_km("nexon-ev", 40)
    assert energy.wh_per_km("nexon-ev", 30, ac=False) < energy.wh_per_km("nexon-ev", 30)


def test_aerodynamic_car_suffers_less_at_speed():
    ratio = lambda v: energy.wh_per_km(v, 120) / energy.wh_per_km(v, 50)  # noqa: E731
    assert ratio("byd-seal") < ratio("xuv400")


def test_curve_interpolation_and_cumulative_energy():
    assert energy.interp("mg-zs-ev", 52.5) == pytest.approx((energy.wh_per_km("mg-zs-ev", 50) + energy.wh_per_km("mg-zs-ev", 55)) / 2, abs=0.1)
    cum = energy.segment_energy_kwh("mg-zs-ev", [10, 10], [50, 100])
    assert cum[0] == 0 and cum[2] > cum[1] * 2 - 0.01


# ── reliability layer ─────────────────────────────────────────────────────────
@pytest.fixture
def fresh_net(monkeypatch):
    net.reset()
    monkeypatch.setattr(net.time, "sleep", lambda s: None)
    yield
    net.reset()


def _http_error(code):
    return urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(b""))


def test_cache_retry_and_stale(fresh_net, monkeypatch):
    calls = []

    def flaky(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise _http_error(503)
        return {"ok": len(calls)}
    monkeypatch.setattr(net, "_open", flaky)
    assert net.get_json("https://a.test/x", ttl=60).data == {"ok": 2}          # retried after a 503
    assert net.get_json("https://a.test/x", ttl=60).cached                       # second call from cache
    monkeypatch.setattr(net, "_open", lambda r, t: (_ for _ in ()).throw(_http_error(500)))
    r = net.get_json("https://a.test/x", ttl=0)                                  # expired + failing ⇒ stale answer
    assert r.stale and r.data == {"ok": 2}


def test_circuit_breaker_skips_dead_host(fresh_net, monkeypatch):
    n = []
    monkeypatch.setattr(net, "_open", lambda r, t: (n.append(1), (_ for _ in ()).throw(TimeoutError()))[1])
    for i in range(net.BREAKER_FAILS):
        with pytest.raises(net.UpstreamError):
            net.get_json(f"https://dead.test/{i}", retries=0)
    before = len(n)
    with pytest.raises(net.UpstreamError, match="skipped"):
        net.get_json("https://dead.test/again")
    assert len(n) == before and net.status()["dead.test"]["circuit_open"]


def test_client_errors_are_not_retried(fresh_net, monkeypatch):
    n = []
    monkeypatch.setattr(net, "_open", lambda r, t: (n.append(1), (_ for _ in ()).throw(_http_error(404)))[1])
    with pytest.raises(net.UpstreamError):
        net.get_json("https://b.test/missing", retries=3)
    assert len(n) == 1


# ── geocoding ─────────────────────────────────────────────────────────────────
def test_variants_rewrite_spoken_places():
    v = geocode.variants("Gurgaon sector 65 at Suncity")
    assert v[0] == "Suncity, gurugram sector 65" and "gurugram sector 65" in v


def _res(name, addr, lat=28.4, lng=77.0, imp=0.3):
    return {"name": name, "address": addr, "lat": lat, "lng": lng, "type": "x", "importance": imp,
            "source": "test", "stale": False}


def test_geocode_prefers_results_matching_what_was_said(monkeypatch):
    def nom(q, near, country):
        if q.startswith("Suncity"):
            return [_res("Suncity Trade Tower", "Suncity Trade Tower, Sector 21, Gurugram", 28.51, 77.07, 0.5)]
        if q == "gurugram sector 65":
            return [_res("Sector 65", "Sector 65, Gurugram, Haryana", 28.39, 77.07, 0.3)]
        return []
    monkeypatch.setattr(geocode, "_nominatim", nom)
    monkeypatch.setattr(geocode, "_photon", lambda q, near, country=None: [])
    g = geocode.geocode("Gurgaon sector 65 at Suncity", (28.61, 77.23))
    assert g["results"][0]["name"] == "Sector 65" and g["note"]          # the sector number wins, and we say so


def test_geocode_falls_back_to_photon_and_fails_cleanly(monkeypatch):
    def down(*a):
        raise net.UpstreamError("nominatim", "HTTP 503")
    monkeypatch.setattr(geocode, "_nominatim", down)
    monkeypatch.setattr(geocode, "_photon", lambda q, near, country=None: [_res("Mysuru Palace", "Mysuru Palace, Mysuru")])
    assert geocode.geocode("Mysore palace")["results"][0]["name"] == "Mysuru Palace"
    monkeypatch.setattr(geocode, "_photon", down)
    with pytest.raises(net.UpstreamError):
        geocode.geocode("Mysore palace")


# ── open-data helpers ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,price", [("18 INR/kWh", 18), ("₹21.5 per kWh", 21.5), ("Rs 19/unit + GST", 19),
                                        ("free", 0), ("₹2/min", None), ("", None), ("10 EUR/kWh", None)])
def test_price_parsing(text, price):
    assert providers.parse_price_per_kwh(text) == price


def test_osm_charge_tag_becomes_a_real_price():
    st = providers.map_osm({"type": "node", "id": 9, "lat": 12.9, "lon": 77.6,
                            "tags": {"amenity": "charging_station", "socket:type2_combo": "1", "charge": "20 INR/kWh"}})
    assert st["price_per_kwh"] == 20 and st["price_source"] == "OpenStreetMap"


def test_polyline_encoding_matches_google_reference():
    pts = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert providers.encode_polyline(pts) == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"


def test_corridor_boxes_cover_the_route():
    line = data.route("mysuru-highway")["line"]
    boxes = providers.corridor_boxes(line.points, 5, 30)
    assert len(boxes) >= 4
    for p in line.points[::25]:
        assert any(s <= p[0] <= n and w <= p[1] <= e for s, w, n, e in boxes)
    assert all("nwr[\"amenity\"=\"charging_station\"]" in q for q in providers.corridor_queries(line.points, 5))


# ── trip planner ──────────────────────────────────────────────────────────────
HWY = data.route("mysuru-highway")
START, END = HWY["line"].points[0], HWY["line"].points[-1]


@pytest.fixture
def offline_trip(monkeypatch):
    pts = HWY["line"].points
    seg = [b - a for a, b in zip(HWY["line"].cum, HWY["line"].cum[1:])]
    route = {"points": pts, "dist_km": seg, "speed_kmh": [70.0] * len(seg), "source": "osrm"}
    monkeypatch.setattr(trip, "drive_route", lambda a, b: (route, None))
    monkeypatch.setattr(trip, "detour_table", lambda pairs: {})

    def no_via(points):
        raise net.UpstreamError("osrm", "offline test")
    monkeypatch.setattr(trip.routing, "drive_route_via", no_via)

    def corridor(path, radius):
        return [s for s in data.stations() if trip.Polyline(path).project((s["lat"], s["lng"]))[1] <= radius], ["test"], []
    monkeypatch.setattr(trip, "corridor_stations", corridor)
    return route


def _req(**kw):
    base = dict(lat=START[0], lng=START[1], dest_lat=END[0], dest_lng=END[1], destination_name="Mysuru",
                soc=35, vehicle_id="nexon-ev", hour=10, live=False)
    base.update(kw)
    return trip.TripRequest(**base)


def test_low_battery_trip_needs_a_reachable_stop(offline_trip):
    p = trip.plan(_req())
    assert p["status"] == "needs_charging" and p["stops"]
    s1 = p["stops"][0]
    assert s1["arrival_pct"] >= 10 and s1["charge_to_pct"] <= 100
    assert p["arrival"]["pct"] >= 10 - 0.5                                 # reaches with the reserve
    assert p["energy"]["soc_is_estimate"] and len(p["disclaimers"]) == 2
    assert "charging stop" in p["speech"] and "google.com/maps/dir" in p["google_maps_url"]
    assert all(c["eligibility"] in {"eligible", "verify", "excluded"} for c in p["corridor"]["stations"])


def test_full_battery_needs_no_stop(offline_trip):
    p = trip.plan(_req(soc=95))
    assert p["status"] == "ok" and not p["stops"] and "No charging needed" in p["speech"]


def test_faster_cruise_and_ac_change_the_energy(offline_trip):
    slow = trip.plan(_req(soc=95))["energy"]["kwh_needed"]
    fast = trip.plan(_req(soc=95, highway_kmh=120))["energy"]["kwh_needed"]
    no_ac = trip.plan(_req(soc=95, ac=False))["energy"]["kwh_needed"]
    assert fast > slow * 1.2 and no_ac < slow


def test_hopeless_trip_is_infeasible_and_says_why(offline_trip):
    p = trip.plan(_req(soc=3))
    assert p["status"] == "infeasible" and p["alert"]["level"] == "stranded" and "No usable charger" in p["alert"]["message"]


def test_reported_station_is_avoided(offline_trip):
    first = trip.plan(_req())["stops"][0]["station"]["id"]
    again = trip.plan(_req(avoid_ids=[first]))
    assert all(s["station"]["id"] != first for s in again["stops"])
    assert all(c["id"] != first for c in again["corridor"]["stations"])


def test_replan_reuses_route_and_reroutes_when_off_it(offline_trip, monkeypatch):
    p = trip.plan(_req())
    route = trip.RouteIn(**{k: p["route"][k] for k in ("path", "speed_kmh", "source")}, destination=p["destination"])
    mid = HWY["line"].point_at(40)[0]
    calls = []
    monkeypatch.setattr(trip, "drive_route", lambda a, b: (calls.append(a), (offline_trip, None))[1])
    on = trip.plan(_req(lat=mid[0], lng=mid[1], route=route, dest_lat=None, dest_lng=None, soc=30))
    assert not calls and on["route"]["progress_km"] == pytest.approx(40, abs=1) and not on["route"]["rerouted"]
    off = trip.plan(_req(lat=mid[0] + 0.05, lng=mid[1], route=route, dest_lat=None, dest_lng=None, soc=30))
    assert calls and off["route"]["rerouted"]


def test_sticky_next_stop_is_kept_when_close(offline_trip):
    p = trip.plan(_req())
    alt = next(c for c in p["corridor"]["stations"] if c["eligibility"] == "eligible" and c["id"] != p["stops"][0]["station"]["id"])
    p2 = trip.plan(_req(sticky_next_id=alt["id"]))
    assert p2["stops"][0]["station"]["id"] in {alt["id"], p["stops"][0]["station"]["id"]}


def test_missing_station_data_is_not_called_infeasible(offline_trip, monkeypatch):
    monkeypatch.setattr(trip, "corridor_stations", lambda path, r: ([], [], ["OpenStreetMap: HTTP 504"]))
    p = trip.plan(_req(soc=20, synthetic_fallback=False))
    assert p["corridor"]["complete"] is False and "browser_fallback" in p
    assert p["alert"]["level"] == "plan" and "couldn't be loaded" in p["alert"]["message"]


def test_destination_by_name_and_candidates(offline_trip, monkeypatch):
    monkeypatch.setattr(trip.geocode, "geocode", lambda q, near=None, country=None: {
        "results": [dict(_res("Mysuru Palace", "Mysuru", END[0], END[1]), distance_km=1),
                    dict(_res("Mysuru Zoo", "Mysuru", END[0], END[1]), distance_km=2)], "warning": None, "note": None})
    p = trip.plan(_req(dest_lat=None, dest_lng=None, destination_query="Mysore palace", soc=95))
    assert p["destination"]["name"] == "Mysuru Palace" and p["destination_candidates"][0]["name"] == "Mysuru Zoo"


# ── status re-check ───────────────────────────────────────────────────────────
def test_status_never_claims_verified(monkeypatch):
    syn = [StationIn(**s) for s in data.stations()[:3]]
    osm = StationIn(id="osm-n123", name="Gone", lat=12.9, lng=77.6, source="openstreetmap")
    kept = StationIn(id="osm-n124", name="Still there", lat=12.9, lng=77.6, source="openstreetmap")
    still = {"type": "node", "id": 124, "lat": 12.9, "lon": 77.6,
             "tags": {"amenity": "charging_station", "socket:type2_combo": "1"}}
    monkeypatch.setattr(providers, "overpass_elements", lambda q: [still])     # n123 is no longer in OpenStreetMap
    status._cache.clear()
    r = status.check(syn + [osm, kept], 2, 10, 0)
    assert all(v["verified"] is False for v in r.values())
    assert r["osm-n123"]["ok"] is False and r["osm-n123"]["status"] == "offline"
    assert r["osm-n124"]["ok"] is True
    assert r[syn[0].id]["source"].startswith("simulated")


def test_status_failure_is_unknown_not_fine(monkeypatch):
    def boom(q):
        raise RuntimeError("down")
    monkeypatch.setattr(providers, "overpass_elements", boom)
    status._cache.clear()
    r = status.check([StationIn(id="osm-n5", name="X", lat=1, lng=1, source="openstreetmap")], 2, 10, 0)
    assert r["osm-n5"]["status"] == "unknown" and "Couldn't re-check" in r["osm-n5"]["note"]


def test_synthetic_fault_is_reported():
    st = data.stations()[12]
    for tick in range(2016):
        day, rest = divmod(tick * 5, 1440)
        r = status.check([StationIn(**st)], day % 7, rest // 60, rest % 60)[st["id"]]
        if r["status"] == "fault":
            assert r["ok"] is False
            return
    pytest.skip("no fault in a week for this station")


# ── HTTP layer ────────────────────────────────────────────────────────────────
def test_api_intent_and_energy_and_vehicles():
    j = client.post("/api/intent", json={"text": "Going to Agra, I have 40% battery"}).json()
    assert j["slots"] == {"battery_pct": 40, "destination": "Agra"}
    e = client.get("/api/energy/nexon-ev?speed=100").json()
    assert e["estimate"] and e["wh_per_km"] > 145
    assert client.get("/api/energy/nope").status_code == 404
    v = client.get("/api/vehicles").json()
    assert len(v) >= 12 and all(len(x["consumption"]["wh_per_km_ac"]) == len(x["consumption"]["speeds_kmh"]) for x in v)
    h = client.get("/api/health").json()
    assert h["version"] == "3.1.0" and h["disclaimers"]


def test_api_trip_plan(offline_trip):
    r = client.post("/api/trip/plan", json={"lat": START[0], "lng": START[1], "dest_lat": END[0], "dest_lng": END[1],
                                            "soc": 35, "vehicle_id": "nexon-ev", "live": False})
    assert r.status_code == 200 and r.json()["stops"]
    assert client.post("/api/trip/plan", json={"soc": 50}).status_code == 422        # no origin / destination


def test_api_geocode_unavailable_is_503(monkeypatch):
    def down(*a, **k):
        raise net.UpstreamError("geocoder", "HTTP 503")
    monkeypatch.setattr(geocode, "geocode", down)
    assert client.get("/api/geocode?q=Agra").status_code == 503


def test_api_status():
    st = data.stations()[10]
    j = client.post("/api/stations/status", json={"stations": [st], "hour": 9, "day": 1}).json()
    assert j["status"][st["id"]]["verified"] is False and "no open source verifies" in j["disclaimer"]


def test_tight_arrival_without_a_stop_is_flagged(offline_trip):
    need = trip.plan(_req(soc=95))["energy"]["kwh_needed"] / data.VEHICLES["nexon-ev"]["battery_kwh"] * 100
    p = trip.plan(_req(soc=round(need + 12, 1), charge_below_pct=0))   # arrives ~12%: above the 10% reserve but tight
    assert not p["stops"] and p["alert"]["level"] == "plan" and "Tight" in p["alert"]["message"]
    assert "tight" in p["speech"]


def test_slow_corridor_areas_are_cut_off_and_reported(monkeypatch):
    import time as _t
    line = data.route("mysuru-highway")["line"].points
    boxes = providers.corridor_boxes(line, 5, 30.0)

    def box(bx):
        if bx == boxes[0]:
            return [providers.map_osm({"type": "node", "id": 1, "lat": line[0][0], "lon": line[0][1],
                                       "tags": {"amenity": "charging_station", "socket:type2_combo": "1"}})]
        _t.sleep(2)
        return []
    monkeypatch.setattr(providers, "_box_stations", box)
    monkeypatch.setattr(providers, "CORRIDOR_DEADLINE_S", 0.5)
    t0 = _t.perf_counter()
    found, used, errors = providers.corridor_stations(line, 5)
    assert _t.perf_counter() - t0 < 1.5                     # did not wait for the slow areas
    assert len(found) == 1 and "partial" in used[0] and any("too slow" in e for e in errors)


def test_empty_status_answer_is_unknown_not_offline(monkeypatch):
    monkeypatch.setattr(providers, "overpass_elements", lambda q: [])          # overloaded server, nothing back
    status._cache.clear()
    r = status.check([StationIn(id="osm-n7", name="X", lat=1, lng=1, source="openstreetmap")], 2, 10, 0)
    assert r["osm-n7"]["status"] == "unknown" and r["osm-n7"]["ok"] is True


def test_overpass_error_remark_is_a_failure_not_empty_data(monkeypatch):
    monkeypatch.setattr(providers, "OVERPASS_URLS", ["https://a.test", "https://b.test"])
    monkeypatch.setattr(providers, "_http_json", lambda url, body=None, timeout=6.0: {
        "elements": [], "remark": "runtime error: Query timed out in \"query\" at line 1 after 26 seconds."})
    with pytest.raises(providers.OverpassError):
        providers.overpass_elements("[out:json];node(1);out;")


# ── optional AI fallback (Gemini free tier / OpenAI-compatible) ───────────────
from chargewise import llm  # noqa: E402


def test_ai_fallback_is_off_without_a_key(monkeypatch):
    for k in ("GEMINI_API_KEY", "LLM_BASE_URL", "LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert llm.enabled() is None and llm.parse("anything") is None
    j = client.post("/api/intent", json={"text": "blah blah something"}).json()
    assert j["intents"] == ["unknown"] and j["understood_by"] == "rules" and "say it again" in j["reply"]


def test_ai_fallback_only_for_what_rules_miss_and_is_validated(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    asked = []

    def fake(text, ctx=None):
        asked.append(text)
        return ('{"intents": ["plan_trip", "set_battery", "launch_rocket"], "slots": {"destination": "Jaipur", '
                '"battery_pct": 140, "reserve_pct": 15, "preset": "cheapest", "vehicle_id": "spaceship"}}')
    monkeypatch.setattr(llm, "_ask", fake)
    # the rules understand this one: the AI is not called
    assert client.post("/api/intent", json={"text": "Take me to Agra with 40% battery"}).json()["understood_by"] == "rules"
    assert not asked
    # the rules only guess here: the AI answer is used, with invalid parts dropped
    j = client.post("/api/intent", json={"text": "need some juice before Jaipur, keep fifteen in hand, cheap ones"}).json()
    assert asked and j["understood_by"] == "rules+ai"
    assert j["slots"] == {"destination": "Jaipur", "reserve_pct": 15, "preset": "cheapest"}   # battery 140 & spaceship dropped
    assert "plan_trip" in j["intents"] and "launch_rocket" not in j["intents"] and "set_battery" not in j["intents"]


def test_ai_failure_falls_back_to_rules(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def boom(text, ctx=None):
        raise net.UpstreamError("generativelanguage.googleapis.com", "HTTP 429")
    monkeypatch.setattr(llm, "_ask", boom)
    j = client.post("/api/intent", json={"text": "Mysore Palace"}).json()          # a short place guess survives
    assert j["understood_by"] == "rules" and j["intents"] == ["plan_trip"]
    j = client.post("/api/intent", json={"text": "need some juice before Jaipur"}).json()
    assert j["intents"] == ["unknown"] and j["reply"]                              # unclear: ask again, don't act


def test_groq_is_used_when_its_key_is_set(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    seen = {}

    def fake_get(url, **kw):
        seen.update(url=url, **kw)
        return net.Result({"choices": [{"message": {"content": '{"intents": ["cancel"], "slots": {"destination": "x"}}'}}]})
    monkeypatch.setattr(llm.net, "get_json", fake_get)
    assert llm.enabled() == "groq"
    assert llm.parse("scrap all of it", {"has_plan": True}) == {"intents": ["cancel"], "slots": {}}
    assert "api.groq.com" in seen["url"] and seen["headers"]["Authorization"] == "Bearer g"


def test_route_is_redrawn_through_a_detour_stop(offline_trip, monkeypatch):
    p0 = trip.plan(_req(soc=20))
    assert p0["stops"]
    st = p0["stops"][0]["station"]
    via_pts = [START, (st["lat"], st["lng"]), END]
    seg = [trip.haversine_km(a, b) for a, b in zip(via_pts, via_pts[1:])]
    got = []

    def via(points):
        got.append(points)
        return {"points": via_pts, "dist_km": seg, "speed_kmh": [60.0, 60.0], "source": "osrm"}, None
    monkeypatch.setattr(trip.routing, "drive_route_via", via)
    monkeypatch.setattr(trip, "VIA_KM", -1)          # force: treat every stop as off the line
    p = trip.plan(_req(soc=20))
    assert got and p["route"]["via_stops"] and p["route"]["path_changed"]
    assert [tuple(x) for x in p["route"]["path"]][1] == pytest.approx((st["lat"], st["lng"]), abs=1e-4)
    assert p["stops"][0]["along_km"] == pytest.approx(seg[0], abs=0.2)


def test_gemini_request_shape(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen = {}

    def fake_get(url, **kw):
        seen.update(url=url, **kw)
        return net.Result({"candidates": [{"content": {"parts": [{"text": '{"intents": ["ask_eta"], "slots": {}}'}]}}]})
    monkeypatch.setattr(llm.net, "get_json", fake_get)
    assert llm.parse("kab tak pahunchenge?") == {"intents": ["ask_eta"], "slots": {}}
    assert "generativelanguage.googleapis.com" in seen["url"] and seen["headers"]["x-goog-api-key"] == "k"
    assert b'"responseMimeType": "application/json"' in seen["body"]


def test_project_forward_only_on_out_and_back_detour():
    from chargewise.geo import Polyline
    # out to a charger at (0, 0.02) and back along the same road, then on east
    line = Polyline([(0, 0), (0, 0.02), (0, 0), (0, 0.0001), (0.02, 0.0001)])
    here = (0, 0.01)                     # halfway, could be the way in or the way back
    assert line.project(here)[0] < 1.5   # without a hint: the first (inbound) leg
    back = line.project(here, from_km=2.3)[0]
    assert back > 2.3                    # with progress past the charger: the return leg


def test_geocode_ranks_the_named_place_over_a_shop_inside_it_and_dedupes(monkeypatch):
    from chargewise import geocode
    shop = {"name": "Starbucks", "address": "Starbucks, Phoenix Marketcity, Whitefield Road, Bengaluru", "lat": 12.997, "lng": 77.696,
            "type": "cafe", "importance": 0.5, "source": "Nominatim (OpenStreetMap)", "stale": False}
    mall = dict(shop, name="Phoenix Marketcity", address="Phoenix Marketcity, Whitefield Road, Bengaluru", lat=12.9975, type="mall", importance=0.3)
    monkeypatch.setattr(geocode, "_nominatim", lambda q, near, country, box_deg=0: [shop, mall, dict(mall, lat=12.9976)])
    monkeypatch.setattr(geocode, "_photon", lambda q, near, country=None: [])
    res = geocode.geocode("Phoenix Marketcity Bangalore")["results"]
    assert res[0]["name"] == "Phoenix Marketcity" and len(res) == 2


def test_joined_words_match_spaced_names():
    from chargewise import geocode
    assert geocode._tokens("Phoenix Marketcity") == geocode._tokens("Phoenix Market City")


def test_city_named_in_query_is_detected():
    from chargewise import geocode
    assert geocode._city_in("Phoenix Marketcity Bangalore") == "bengaluru"
    assert geocode._city_in("Cyber Hub") is None


def test_stop_added_when_battery_would_drop_below_charge_threshold(offline_trip):
    need = trip.plan(_req(soc=95))["energy"]["kwh_needed"] / data.VEHICLES["nexon-ev"]["battery_kwh"] * 100
    p = trip.plan(_req(soc=round(need + 15, 1)))           # ~15% on arrival: below the 20% "charge below" level
    assert p["stops"]


def test_driver_can_ask_for_a_charger_on_the_way(offline_trip):
    assert not trip.plan(_req(soc=95))["stops"]
    assert trip.plan(_req(soc=95, want_stop=True))["stops"]


def test_airport_routes_to_the_terminal_not_the_runway(monkeypatch):
    from chargewise import geocode
    air = dict(name="Indira Gandhi International Airport", address="IGI Airport, Delhi", lat=28.5554, lng=77.0848,
               type="aerodrome", importance=0.6, source="t", stale=False)
    t3 = dict(air, name="Terminal 3", type="terminal", lat=28.5512, lng=77.0812, importance=0.3)
    monkeypatch.setattr(geocode, "_nominatim", lambda q, near, country, box_deg=0: [t3] if box_deg else [air])
    monkeypatch.setattr(geocode, "_photon", lambda q, near, country=None: [])
    r = geocode.geocode("Delhi airport")["results"][0]
    assert (r["lat"], r["lng"]) == (28.5512, 77.0812) and r["terminal"] == "Terminal 3"


def test_one_stop_charges_enough_to_stay_above_the_threshold(offline_trip):
    need = trip.plan(_req(soc=95))["energy"]["kwh_needed"] / data.VEHICLES["nexon-ev"]["battery_kwh"] * 100
    p = trip.plan(_req(soc=round(need + 15, 1)))
    assert len(p["stops"]) == 1 and p["arrival"]["pct"] >= 20


def test_very_low_battery_still_gets_the_nearest_charger(offline_trip):
    p = trip.plan(_req(soc=11))           # below reserve + margin: the reserve can't be kept
    assert p["stops"] and p["stops"][0]["arrival_pct"] > 0



def test_asked_for_stop_is_marked_optional_and_says_so(offline_trip):
    p = trip.plan(_req(soc=95, want_stop=True))
    assert p["stops"][0]["optional"] and "as you asked" in p["alert"]["message"]
