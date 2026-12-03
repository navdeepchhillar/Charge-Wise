"""Speed-aware energy use (Wh per km) for each vehicle.

The vehicle's `wh_per_km` is a typical real-world *mixed* figure (city + some highway, A/C on). Real use
depends strongly on speed: aerodynamic drag grows with speed², so 110 km/h on a highway drains far faster than
50 km/h; at a crawl, A/C and electronics dominate and stop-and-go adds losses. We model it with simple
road-load physics, shaped per car (mass, drag coefficient, frontal area), then *damp and normalise* it so
50 km/h equals the car's mixed figure:

    road load (J/m) = m·g·Crr + ½·ρ·Cd·A·v²             (rolling + aerodynamic, at the wheels)
    battery  (J/m) = road load / η + P_aux / v            (drivetrain efficiency, A/C + electronics)
    shape(v)       = battery(v) × stop_go(v) / battery(50 km/h)
    Wh/km(v)       = wh_per_km × (0.55 + 0.45 × shape(v))

The 0.55/0.45 split keeps the curve inside what EV owners report (≈1.3× the mixed figure at 100 km/h,
≈1.6× at 120 km/h, ≈1.1–1.5× in slow traffic). Everything here is an ESTIMATE from speed and distance; the
app never reads the real battery.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Dict, List, Sequence, Tuple

from . import data

G, RHO = 9.81, 1.2
CRR = 0.010          # rolling resistance, typical EV tyres on asphalt
ETA = 0.88           # battery → wheels
AUX_W = 250.0        # electronics, lights, cooling pumps
AC_W = 900.0         # average A/C draw in Indian conditions (cycling compressor)
REF_KMH = 50.0       # the speed at which the mixed figure applies
OCCUPANTS_KG = 150.0
CURVE_SPEEDS = list(range(0, 165, 5))


def _battery_jpm(v: Dict, kmh: float, ac: bool = True) -> float:
    ms = max(kmh, 4.0) / 3.6
    mass = v.get("mass_kg", 1600) + OCCUPANTS_KG
    road = mass * G * CRR + 0.5 * RHO * v.get("cd", 0.32) * v.get("area_m2", 2.5) * ms * ms
    aux = AUX_W + (AC_W if ac else 0.0)
    stop_go = 1.0 + 0.35 * max(0.0, (35.0 - kmh) / 35.0)       # accelerating/braking in slow traffic
    return (road / ETA + aux / ms) * stop_go


def wh_per_km(vehicle_id_or_spec, kmh: float, ac: bool = True) -> float:
    """Estimated battery Wh per km at a steady average speed (A/C on by default, as in the mixed figure)."""
    v = data.VEHICLES[vehicle_id_or_spec] if isinstance(vehicle_id_or_spec, str) else vehicle_id_or_spec
    shape = _battery_jpm(v, kmh, ac) / _battery_jpm(v, REF_KMH, True)
    return round(v["wh_per_km"] * (0.55 + 0.45 * shape), 1)


@lru_cache(maxsize=None)
def curve(vehicle_id: str, ac: bool = True) -> Tuple[Tuple[int, float], ...]:
    """(speed km/h, Wh/km) every 5 km/h: the browser interpolates this table, so both sides agree."""
    return tuple((s, wh_per_km(vehicle_id, s, ac)) for s in CURVE_SPEEDS)


def interp(vehicle_id: str, kmh: float, ac: bool = True) -> float:
    c = curve(vehicle_id, ac)
    if kmh <= c[0][0]:
        return c[0][1]
    for (s0, w0), (s1, w1) in zip(c, c[1:]):
        if kmh <= s1:
            return w0 + (w1 - w0) * (kmh - s0) / (s1 - s0)
    return c[-1][1]


def segment_energy_kwh(vehicle_id: str, dist_km: Sequence[float], speed_kmh: Sequence[float], ac: bool = True,
                       safety: float = 1.0) -> List[float]:
    """Cumulative kWh along a route given per-segment distance and speed (cum[0] = 0)."""
    cum = [0.0]
    for d, s in zip(dist_km, speed_kmh):
        cum.append(cum[-1] + d * interp(vehicle_id, s, ac) / 1000 * safety)
    return cum


def public_curve(vehicle_id: str) -> Dict:
    return {"speeds_kmh": CURVE_SPEEDS, "wh_per_km_ac": [w for _, w in curve(vehicle_id, True)],
            "wh_per_km_no_ac": [w for _, w in curve(vehicle_id, False)]}
