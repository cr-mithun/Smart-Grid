"""
data_streamer.py — JSONL Data Replay Engine

Reads the three zone JSONL files (consumption, power_generation, weather)
and serves rows at the configured tick rate (default 100ms wall-clock).

Design decisions:
  - Loops the 10-minute dataset continuously to simulate 24/7 operation
  - Multiplies timestamps to align all three streams to the same tick
  - Supports speed multiplier (1× real-time, 10× fast-forward for demos)
  - Falls back to synthetic generation if JSONL files are missing

Physics correctness maintained:
  - Solar generation is zero when irradiance = 0 (night ticks preserved)
  - Wind power follows the cubic law: P ∝ v³ (values from weather.jsonl)
  - BESS SOC is tracked across ticks and never reset between loops
"""

import asyncio
import json
import logging
import math
import pathlib
import time
from collections import defaultdict
from typing import AsyncIterator, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).parent.parent.parent
DATA_DIR = ROOT / "data"


# ── Synthetic fallback physics ────────────────────────────────────────────
def _solar_irradiance(hour: float, cloud_cover: float) -> float:
    """Sinusoidal daylight model with cloud attenuation. Zero at night."""
    if hour < 6.0 or hour >= 19.0:
        return 0.0
    irr = 950.0 * math.sin(math.pi * (hour - 6.0) / 13.0)
    return max(0.0, irr * (1.0 - cloud_cover * 0.80))


def _wind_power(wind_speed_ms: float, capacity_MW: float,
                 v_ci: float = 3.0, v_r: float = 12.0, v_co: float = 25.0) -> float:
    """
    IEC 61400-12 wind power curve.
    P = 0                              if v < v_cut_in
    P = cap × ((v - v_ci)/(v_r-v_ci))³  if v_ci ≤ v < v_rated
    P = cap                            if v_r ≤ v < v_cut_out
    P = 0                              if v ≥ v_cut_out
    """
    v = wind_speed_ms
    if v < v_ci or v >= v_co:
        return 0.0
    if v >= v_r:
        return capacity_MW
    return capacity_MW * ((v - v_ci) / (v_r - v_ci)) ** 3


def _demand_multiplier(hour: float, sector: str) -> float:
    """Typical Tamil Nadu load profile by sector."""
    h = hour % 24
    if sector == "residential":
        if h < 5.5:  return 0.22
        if h < 7.5:  return 0.55
        if h < 9.0:  return 0.90
        if h < 13.0: return 0.62
        if h < 17.0: return 0.58
        if h < 21.0: return 1.00
        if h < 23.0: return 0.75
        return 0.30
    if sector == "industrial":
        if h < 6:   return 0.28
        if h < 8:   return 0.60
        if h < 20:  return 1.00
        if h < 22:  return 0.70
        return 0.32
    if sector == "commercial":
        if h < 7:    return 0.08
        if h < 9.5:  return 0.45
        if h < 21.0: return 1.00
        if h < 22.5: return 0.40
        return 0.10
    if sector == "ev":
        if h < 5:    return 0.15
        if h < 9.5:  return 0.88
        if h < 17.0: return 0.30
        if h < 23.5: return 0.82
        return 0.20
    return 1.0


class ZoneDataStreamer:
    """Streams telemetry for a single zone."""

    ZONE_CONFIG = {
        "A": {"solar_cap": 18.0, "wind_cap": 0.0,  "bess_cap": 5.0,
              "peaks": {"r": 45, "i": 12,  "c": 8,  "e": 20}},
        "B": {"solar_cap": 22.0, "wind_cap": 15.0, "bess_cap": 0.0,
              "peaks": {"r": 8,  "i": 130, "c": 5,  "e": 6}},
        "C": {"solar_cap": 10.0, "wind_cap": 0.0,  "bess_cap": 0.0,
              "peaks": {"r": 22, "i": 18,  "c": 42, "e": 14}},
    }

    def __init__(self, zone_id: str, data_dir: Optional[pathlib.Path] = None):
        self.zone_id  = zone_id
        self.data_dir = data_dir or DATA_DIR / f"data_{zone_id}"
        self.cfg      = self.ZONE_CONFIG[zone_id]

        # Try to load JSONL files
        self._consumption: List[dict] = self._load_jsonl("consumption.jsonl")
        self._generation:  List[dict] = self._load_jsonl("power_generation.jsonl")
        self._weather:     List[dict] = self._load_jsonl("weather.jsonl")

        self._has_real_data = bool(self._consumption and self._weather)
        self._cursor  = 0
        self._bess_soc = 0.45  # persist across loops

        if self._has_real_data:
            log.info(f"Zone {zone_id}: loaded {len(self._consumption)} real ticks")
        else:
            log.warning(f"Zone {zone_id}: JSONL not found — using synthetic generation")

    def _load_jsonl(self, filename: str) -> List[dict]:
        path = self.data_dir / filename
        if not path.exists():
            return []
        rows = []
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
        return rows

    def next_tick(self, sim_hour: Optional[float] = None) -> dict:
        """Return the next data tick. Loops the dataset when exhausted."""
        if self._has_real_data:
            return self._tick_from_real(sim_hour)
        return self._tick_synthetic(sim_hour or 12.0)

    def _tick_from_real(self, sim_hour: Optional[float]) -> dict:
        idx = self._cursor % len(self._consumption)
        self._cursor += 1

        cons_row = self._consumption[idx]

        # Find matching weather row (same tick index)
        w_idx = idx % len(self._weather) if self._weather else 0
        wx    = self._weather[w_idx] if self._weather else {}

        # Aggregate generation for this zone/tick
        gen_solar = 0.0
        gen_wind  = 0.0
        gen_bess  = 0.0
        grid_imp  = 0.0
        soc_pct   = self._bess_soc * 100

        gen_rows = [r for r in self._generation
                    if r.get("zone") == self.zone_id]
        if gen_rows:
            tick_gen = gen_rows[idx % len(gen_rows)] if gen_rows else {}
            if tick_gen.get("plant_type") == "rooftop_solar":
                gen_solar = tick_gen.get("power_generated_MW", 0.0)
            elif tick_gen.get("plant_type") == "wind":
                gen_wind = tick_gen.get("power_generated_MW", 0.0)
            elif tick_gen.get("plant_type") == "battery_storage":
                gen_bess = tick_gen.get("net_output_MW", 0.0)
                soc_pct  = tick_gen.get("soc_pct", soc_pct)
                self._bess_soc = soc_pct / 100.0
            elif tick_gen.get("plant_type") == "grid_import":
                grid_imp = tick_gen.get("grid_import_MW", 0.0)

        # Validate physics: no solar at night
        irr = wx.get("solar_irradiance_Wm2", 0.0)
        if irr < 5.0:
            gen_solar = 0.0

        return {
            "zone":             self.zone_id,
            "timestamp":        cons_row.get("timestamp", ""),
            "demand": {
                "residential":  cons_row.get("residential_load_MW", 0.0),
                "industrial":   cons_row.get("industrial_load_MW", 0.0),
                "commercial":   cons_row.get("commercial_load_MW", 0.0),
                "ev":           cons_row.get("ev_charging_load_MW", 0.0),
                "total":        cons_row.get("total_demand_MW", 0.0),
            },
            "gen": {
                "solar":  gen_solar,
                "wind":   gen_wind,
                "bess":   gen_bess,
            },
            "grid_import_MW": grid_imp,
            "soc_pct":        soc_pct,
            "weather": {
                "temperature_C":      wx.get("temperature_C", 29.0),
                "cloud_cover":        wx.get("cloud_cover", 0.15),
                "solar_irradiance":   irr,
                "wind_speed_ms":      wx.get("wind_speed_ms", 5.5),
                "humidity_pct":       wx.get("humidity_pct", 65.0),
            },
        }

    def _tick_synthetic(self, hour: float) -> dict:
        """Fully synthetic tick using load profile models."""
        import random
        cfg = self.cfg
        pk  = cfg["peaks"]

        def noise(scale=0.05):
            return 1.0 + random.gauss(0, scale)

        r = pk["r"] * _demand_multiplier(hour, "residential") * noise(0.06)
        i = pk["i"] * _demand_multiplier(hour, "industrial")  * noise(0.04)
        c = pk["c"] * _demand_multiplier(hour, "commercial")  * noise(0.05)
        e = pk["e"] * _demand_multiplier(hour, "ev")          * noise(0.10)
        r, i, c, e = max(0.0, r), max(0.0, i), max(0.0, c), max(0.0, e)

        cloud = max(0.0, min(1.0, 0.15 + random.gauss(0, 0.03)))
        ws    = max(0.5, 7.0 + random.gauss(0, 0.5))
        irr   = _solar_irradiance(hour, cloud)

        gen_solar = irr / 950.0 * cfg["solar_cap"]
        gen_wind  = _wind_power(ws, cfg["wind_cap"])
        grid_imp  = max(0.0, r + i + c + e - gen_solar - gen_wind)

        return {
            "zone": self.zone_id,
            "timestamp": "",
            "demand": {"residential": r, "industrial": i, "commercial": c, "ev": e,
                       "total": r + i + c + e},
            "gen": {"solar": gen_solar, "wind": gen_wind, "bess": 0.0},
            "grid_import_MW": grid_imp,
            "soc_pct": self._bess_soc * 100,
            "weather": {
                "temperature_C":    29.0 + 7.0 * math.sin(math.pi * (hour - 6) / 12),
                "cloud_cover":      cloud,
                "solar_irradiance": irr,
                "wind_speed_ms":    ws,
                "humidity_pct":     65.0,
            },
        }


class GridDataStream:
    """
    Multi-zone synchronised stream.
    Yields one system-wide tick dict every `interval_ms` milliseconds.
    """

    def __init__(self, speed_multiplier: float = 1.0,
                 interval_ms: float = 100.0,
                 data_dir: Optional[pathlib.Path] = None):
        self.speed      = speed_multiplier
        self.interval_s = interval_ms / 1000.0
        self.zones      = {z: ZoneDataStreamer(z, data_dir) for z in ["A", "B", "C"]}
        self._tick      = 0
        self._start_h   = 8.0   # simulation starts at 08:00

    def _sim_hour(self) -> float:
        dt_h = self._tick * self.interval_s * self.speed / 3600.0
        return (self._start_h + dt_h) % 24.0

    def next_tick(self) -> dict:
        hour = self._sim_hour()
        tick_data = {
            z: self.zones[z].next_tick(hour) for z in ["A", "B", "C"]
        }
        self._tick += 1
        return {
            "tick":         self._tick,
            "sim_hour":     round(hour, 4),
            "sim_time_str": f"{int(hour):02d}:{int((hour%1)*60):02d}:{int(((hour%1)*60%1)*60):02d}",
            "zones":        tick_data,
        }

    async def stream(self) -> AsyncIterator[dict]:
        """
        Async generator. Yields ticks at `interval_s / speed` wall-clock seconds.
        Wall-clock rate is capped at 1000 ticks/s regardless of speed.
        """
        wall_interval = max(0.001, self.interval_s / self.speed)
        while True:
            t0 = time.monotonic()
            yield self.next_tick()
            elapsed = time.monotonic() - t0
            sleep   = wall_interval - elapsed
            if sleep > 0:
                await asyncio.sleep(sleep)
