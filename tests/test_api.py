"""HTTP layer: every endpoint, validation errors, and the page itself."""
import pytest
from fastapi.testclient import TestClient

from app import app

client = TestClient(app)


def test_index_serves_the_ui():
    r = client.get("/")
    assert r.status_code == 200 and "Chargewise" in r.text and "leaflet" in r.text.lower()


def test_health():
    j = client.get("/api/health").json()
    assert j["status"] == "ok" and j["stations"] > 20 and j["model_version"] == "synthetic-queue-v1"


def test_vehicles_and_routes():
    assert {v["id"] for v in client.get("/api/vehicles").json()} >= {"nexon-ev", "mg-zs-ev"}
    routes = client.get("/api/routes").json()
    assert len(routes) == 4 and all("path" not in r for r in routes)
    detail = client.get("/api/routes/airport-run").json()
    assert len(detail["path"]) > 20 and detail["length_km"] > 20


def test_unknown_route_404():
    assert client.get("/api/routes/nowhere").status_code == 404


def test_stations_schema():
    s = client.get("/api/stations").json()[0]
    assert {"id", "lat", "lng", "power_kw", "connectors", "status", "uptime", "hours"} <= set(s)


def test_recommend():
    j = client.post("/api/recommend", json={"lat": 12.93, "lng": 77.62, "soc": 40}).json()
    assert j["best"]["eligibility"] == "eligible" and j["alert"]["level"] in {"ok", "plan", "charge_now"}


@pytest.mark.parametrize("body", [
    {"soc": 140}, {"lat": 200}, {"preset": "random"}, {"vehicle_id": "nope"}, {"route_id": "nowhere"},
])
def test_recommend_validation(body):
    assert client.post("/api/recommend", json=body).status_code == 422


def test_ride_state():
    j = client.post("/api/ride/state", json={"route_id": "city-commute", "start_soc": 30, "elapsed_s": 900}).json()
    assert j["telemetry"]["progress_km"] > 0 and j["recommendation"]["best"]


@pytest.mark.parametrize("body", [{"elapsed_s": -1}, {"route_id": "moon"}, {"vehicle_id": "x"}, {"start_hour": 24}])
def test_ride_state_validation(body):
    assert client.post("/api/ride/state", json=body).status_code == 422


def test_model_metrics():
    assert client.get("/api/model-metrics").status_code == 200


def test_ride_state_is_fast():
    import statistics
    import time
    body = {"route_id": "mysuru-highway", "start_soc": 90, "limit": 200}
    client.post("/api/ride/state", json={**body, "elapsed_s": 0})            # warm-up (caches, imports)
    times = []
    for s in range(0, 7200, 600):
        t0 = time.perf_counter()
        client.post("/api/ride/state", json={**body, "elapsed_s": s})
        times.append(time.perf_counter() - t0)
    # median, not mean: one slow moment on a busy CI machine shouldn't fail a performance check
    assert statistics.median(times) < 0.15


def test_stations_map_endpoint_maps_browser_fetched_osm():
    els = [{"type": "node", "id": 5, "lat": 28.63, "lon": 77.21, "tags": {"amenity": "charging_station",
            "name": "EESL", "socket:type2_combo": "1", "socket:type2_combo:output": "60 kW"}},
           {"type": "node", "id": 6, "lat": 28.63, "lon": 77.22, "tags": {"amenity": "charging_station", "name": "Ather Grid"}}]
    j = client.post("/api/stations/map", json={"elements": els, "lat": 28.63, "lng": 77.21}).json()
    assert j["count"] == 1 and j["stations"][0]["connectors"] == ["CCS2"] and j["via"] == "browser"


def test_stations_near_failure_offers_browser_fallback(monkeypatch):
    from chargewise import providers
    providers._cache.clear()
    def boom(url, body=None, timeout=6.0):
        raise TimeoutError("refused")
    monkeypatch.setattr(providers, "_http_json", boom)
    monkeypatch.delenv("OCM_API_KEY", raising=False)
    r = client.get("/api/stations/near", params={"lat": 10.0, "lng": 10.0})
    assert r.status_code == 503
    fb = r.json()["detail"]["browser_fallback"]
    assert fb["urls"] and "charging_station" in fb["query"] and "around:15000,10.0,10.0" in fb["query"]
    providers._cache.clear()
