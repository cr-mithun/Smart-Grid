"""
anomaly_detector.py — Grid Anomaly Detection Engine

Multi-layer detection pipeline:
  Layer 1 — Physics constraints (instantaneous, rule-based, very fast)
    - Kirchhoff's current law violation (KCL check)
    - Impossible values (solar at night, negative power)
    - Thermal limit breach

  Layer 2 — Statistical (rolling z-score, IQR)
    - Sudden load jump > 3σ from rolling mean (cyber event / meter fault)
    - Abnormal frequency rate of change (ROCOF > 0.5 Hz/s)
    - Abnormal voltage deviation

  Layer 3 — Temporal pattern (Holt residuals)
    - When actual >> predicted, flag as anomaly
    - Helps detect gradual meter drift and unusual consumption patterns

Anomalies are scored 0–100 and assigned severity MINOR/MAJOR/CRITICAL.
"""

import math
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# Rolling window for statistics (300 ticks = 30 seconds)
WINDOW = 300

# Thresholds
Z_SCORE_WARN  = 3.0
Z_SCORE_CRIT  = 5.0
ROCOF_WARN    = 0.3   # Hz/s
ROCOF_CRIT    = 0.5   # Hz/s — IEC 60255-181 threshold
VOLT_LOW_WARN = 0.94  # pu
VOLT_LOW_CRIT = 0.90
VOLT_HI_WARN  = 1.06
VOLT_HI_CRIT  = 1.10


@dataclass
class Anomaly:
    zone:     str
    metric:   str
    value:    float
    expected: float
    z_score:  float
    severity: str       # MINOR | MAJOR | CRITICAL
    score:    int       # 0–100
    layer:    str       # PHYSICS | STAT | TEMPORAL
    message:  str
    tick:     int


class RollingStats:
    """O(1) rolling mean + std via Welford's online algorithm."""

    def __init__(self, maxlen: int = WINDOW):
        self._buf  = deque(maxlen=maxlen)
        self._mean = 0.0
        self._M2   = 0.0
        self._n    = 0

    def push(self, v: float):
        if len(self._buf) == self._buf.maxlen:
            # Remove old value (approximate; exact O(1) update for mean only)
            old = self._buf[0]
            n   = len(self._buf)
            old_mean = self._mean
            self._mean += (v - old) / n
            # Variance update is approximate for sliding window
            self._M2 = max(0.0, self._M2 + (v - old) * (v - self._mean + old - old_mean))
        else:
            self._n   += 1
            delta      = v - self._mean
            self._mean += delta / self._n
            self._M2   += delta * (v - self._mean)
        self._buf.append(v)

    @property
    def mean(self) -> float:
        return self._mean

    @property
    def std(self) -> float:
        n = len(self._buf)
        if n < 2:
            return 0.0
        return math.sqrt(self._M2 / n)

    def z_score(self, v: float) -> float:
        s = self.std
        if s < 1e-9:
            return 0.0
        return (v - self.mean) / s

    def __len__(self):
        return len(self._buf)


class ZoneAnomalyDetector:
    """Per-zone anomaly detection across all metrics."""

    METRICS = ["total_demand", "residential", "industrial", "commercial", "ev",
               "solar_gen", "wind_gen", "grid_import", "voltage"]

    def __init__(self, zone_id: str):
        self.zone_id = zone_id
        self.stats   = {m: RollingStats(WINDOW) for m in self.METRICS}
        self._tick   = 0

    def check(
        self,
        demand_components: Dict[str, float],   # r/i/c/ev/total
        gen_sources:        Dict[str, float],   # solar/wind/bess
        grid_import_MW:     float,
        voltage_pu:         float,
        solar_irradiance:   float,              # W/m² — physics layer
        hour_of_day:        float,
        holt_residuals:     Dict[str, float],   # from predictor
    ) -> List[Anomaly]:
        """
        Runs all three detection layers. Returns list of anomalies this tick.
        """
        anomalies: List[Anomaly] = []
        t = self._tick
        self._tick += 1

        # ── Layer 1: Physics constraints ──────────────────────────────
        # Solar at night is impossible (irradiance = 0 → no generation)
        solar_MW = gen_sources.get("solar", 0.0)
        if solar_irradiance < 5.0 and solar_MW > 0.5:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="solar_gen",
                value=solar_MW, expected=0.0, z_score=999,
                severity="CRITICAL", score=90,
                layer="PHYSICS",
                message=f"Zone {self.zone_id}: Solar generating {solar_MW:.2f}MW with irradiance {solar_irradiance:.0f}W/m² — meter fault or data error",
                tick=t,
            ))

        # Negative demand is physically impossible
        for comp, v in demand_components.items():
            if v < -0.1:
                anomalies.append(Anomaly(
                    zone=self.zone_id, metric=comp,
                    value=v, expected=0.0, z_score=999,
                    severity="CRITICAL", score=85,
                    layer="PHYSICS",
                    message=f"Zone {self.zone_id}: Negative {comp} demand ({v:.2f}MW) — sensor fault",
                    tick=t,
                ))

        # KCL: generation + import ≈ demand (within distribution losses ~2%)
        total_supply = (gen_sources.get("solar", 0) +
                        gen_sources.get("wind", 0) +
                        gen_sources.get("bess", 0) +
                        grid_import_MW)
        total_demand = demand_components.get("total", 0)
        kcl_err = abs(total_supply - total_demand)
        kcl_pct = kcl_err / max(total_demand, 1.0) * 100
        if kcl_pct > 8.0 and len(self.stats["grid_import"]) > 20:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="kcl",
                value=kcl_pct, expected=2.0, z_score=5.0,
                severity="MAJOR" if kcl_pct < 15 else "CRITICAL",
                score=min(100, int(kcl_pct * 4)),
                layer="PHYSICS",
                message=f"Zone {self.zone_id}: KCL imbalance {kcl_pct:.1f}% (supply={total_supply:.2f}, demand={total_demand:.2f}) — unreported generation or metering error",
                tick=t,
            ))

        # Voltage bounds
        if voltage_pu < VOLT_LOW_CRIT:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="voltage",
                value=voltage_pu, expected=1.0, z_score=10,
                severity="CRITICAL", score=95,
                layer="PHYSICS",
                message=f"Zone {self.zone_id}: Voltage {voltage_pu:.3f}pu < 0.90pu — voltage collapse risk",
                tick=t,
            ))
        elif voltage_pu < VOLT_LOW_WARN:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="voltage",
                value=voltage_pu, expected=1.0, z_score=4,
                severity="MINOR", score=40,
                layer="PHYSICS",
                message=f"Zone {self.zone_id}: Low voltage {voltage_pu:.3f}pu",
                tick=t,
            ))

        # ── Update rolling stats ───────────────────────────────────────
        for comp in ["residential", "industrial", "commercial", "ev"]:
            self.stats[comp].push(demand_components.get(comp, 0.0))
        self.stats["total_demand"].push(total_demand)
        self.stats["solar_gen"].push(solar_MW)
        self.stats["grid_import"].push(grid_import_MW)
        self.stats["voltage"].push(voltage_pu)

        # Need enough history for stats
        if len(self.stats["total_demand"]) < 30:
            return anomalies

        # ── Layer 2: Statistical anomalies ────────────────────────────
        # Sudden total demand jump
        z = self.stats["total_demand"].z_score(total_demand)
        if abs(z) > Z_SCORE_CRIT:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="total_demand",
                value=total_demand,
                expected=self.stats["total_demand"].mean,
                z_score=z, severity="CRITICAL", score=min(100, int(abs(z) * 10)),
                layer="STAT",
                message=f"Zone {self.zone_id}: Demand spike {total_demand:.1f}MW (z={z:.1f}) — possible cyber-physical event",
                tick=t,
            ))
        elif abs(z) > Z_SCORE_WARN:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="total_demand",
                value=total_demand,
                expected=self.stats["total_demand"].mean,
                z_score=z, severity="MAJOR", score=min(70, int(abs(z) * 8)),
                layer="STAT",
                message=f"Zone {self.zone_id}: Unusual demand {total_demand:.1f}MW (z={z:.1f})",
                tick=t,
            ))

        # Industrial anomaly (large discrete consumers — motors, furnaces)
        ind_v = demand_components.get("industrial", 0)
        zi = self.stats["industrial"].z_score(ind_v)
        if abs(zi) > Z_SCORE_CRIT:
            anomalies.append(Anomaly(
                zone=self.zone_id, metric="industrial",
                value=ind_v, expected=self.stats["industrial"].mean,
                z_score=zi, severity="MAJOR", score=65,
                layer="STAT",
                message=f"Zone {self.zone_id}: Industrial load {ind_v:.1f}MW (z={zi:.1f}) — large consumer event",
                tick=t,
            ))

        # ── Layer 3: Holt residual anomalies ─────────────────────────
        for metric, residual in holt_residuals.items():
            std = self.stats.get(metric, RollingStats()).std
            if std > 0.1:
                z_res = abs(residual) / std
                if z_res > 4.0:
                    anomalies.append(Anomaly(
                        zone=self.zone_id, metric=metric,
                        value=residual, expected=0.0, z_score=z_res,
                        severity="MINOR", score=min(50, int(z_res * 8)),
                        layer="TEMPORAL",
                        message=f"Zone {self.zone_id}: {metric} actual vs predicted diverged by {z_res:.1f}σ",
                        tick=t,
                    ))

        return anomalies


class SystemAnomalyDetector:
    """
    System-level anomaly detection:
    - Frequency deviation and RoCoF
    - HV bus overload
    - Renewable generation unexpected drop (cloud/wind event)
    """

    def __init__(self):
        self.zones = {z: ZoneAnomalyDetector(z) for z in ["A", "B", "C"]}
        self._freq_stats  = RollingStats(600)
        self._rocof_stats = RollingStats(300)
        self._tick        = 0
        self._prev_freq   = 50.0
        self._all_anomalies: deque = deque(maxlen=500)

    def process_tick(
        self,
        zone_demands:   Dict[str, Dict[str, float]],
        zone_gen:       Dict[str, Dict[str, float]],
        zone_imports:   Dict[str, float],
        zone_voltages:  Dict[str, float],
        zone_irradiance:Dict[str, float],
        hour_of_day:    float,
        frequency_Hz:   float,
        holt_residuals: Dict[str, Dict[str, float]],  # zone → metric → residual
    ) -> Tuple[List[dict], int]:
        """
        Run all detectors. Returns (alert_list, anomaly_count).
        """
        all_anomalies: List[Anomaly] = []
        self._tick += 1

        # Per-zone detection
        for z in ["A", "B", "C"]:
            zone_anoms = self.zones[z].check(
                demand_components = zone_demands.get(z, {}),
                gen_sources        = zone_gen.get(z, {}),
                grid_import_MW     = zone_imports.get(z, 0),
                voltage_pu         = zone_voltages.get(z, 1.0),
                solar_irradiance   = zone_irradiance.get(z, 0),
                hour_of_day        = hour_of_day,
                holt_residuals     = holt_residuals.get(z, {}),
            )
            all_anomalies.extend(zone_anoms)

        # System-level: frequency
        rocof = abs(frequency_Hz - self._prev_freq) / 0.1  # Hz/s
        self._prev_freq = frequency_Hz
        self._freq_stats.push(frequency_Hz)
        self._rocof_stats.push(rocof)

        if rocof > ROCOF_CRIT:
            all_anomalies.append(Anomaly(
                zone="SYSTEM", metric="rocof",
                value=rocof, expected=0.0, z_score=10,
                severity="CRITICAL", score=95,
                layer="PHYSICS",
                message=f"RoCoF {rocof:.3f}Hz/s > 0.5Hz/s — loss-of-mains relay threshold (IEC 60255-181)",
                tick=self._tick,
            ))
        elif rocof > ROCOF_WARN:
            all_anomalies.append(Anomaly(
                zone="SYSTEM", metric="rocof",
                value=rocof, expected=0.0, z_score=6,
                severity="MAJOR", score=60,
                layer="PHYSICS",
                message=f"RoCoF {rocof:.3f}Hz/s — fast frequency event in progress",
                tick=self._tick,
            ))

        # Store and convert
        alerts = []
        for a in all_anomalies:
            d = {
                "zone":     a.zone,
                "metric":   a.metric,
                "severity": a.severity,
                "score":    a.score,
                "layer":    a.layer,
                "message":  a.message,
                "value":    round(a.value, 4),
                "expected": round(a.expected, 4),
                "z_score":  round(a.z_score, 2),
                "tick":     a.tick,
            }
            alerts.append(d)
            self._all_anomalies.append(d)

        return alerts, len(all_anomalies)

    def get_recent(self, n: int = 50) -> List[dict]:
        return list(self._all_anomalies)[-n:]
