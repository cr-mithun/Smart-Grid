"""
holt_predictor.py — Demand & Generation Forecaster

Uses Holt Double Exponential Smoothing (DES) for short-horizon prediction:
  - Captures level (L) and trend (T) in the signal
  - Forecasts 5s, 30s, 60s ahead (50, 300, 600 ticks)
  - Per-zone, per-component forecasting (residential, industrial, etc.)

Also implements Additive Holt-Winters with daily seasonality for
longer-horizon dispatch planning (next 15 min).

Why Holt and not LSTM here?
  Holt runs in microseconds, needs zero training data, and self-initialises.
  LSTM is used separately in anomaly_detector.py for pattern-based anomalies.
"""

import math
import logging
from collections import deque
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# Season length for Holt-Winters (100ms ticks per day = 864000)
# We use a 1-hour season for practical forecasting: 3600/0.1 = 36000 ticks
SEASON_LEN   = 36000
HISTORY_LEN  = 7200   # 720 seconds of rolling history


class HoltDES:
    """
    Holt Double Exponential Smoothing.
    Tracks level (L) and trend (T), forecasts h steps ahead.

    Equations:
      L_t = α·y_t + (1-α)·(L_{t-1} + T_{t-1})
      T_t = β·(L_t - L_{t-1}) + (1-β)·T_{t-1}
      ŷ_{t+h} = L_t + h·T_t
    """

    def __init__(self, alpha: float = 0.25, beta: float = 0.05):
        self.alpha = alpha
        self.beta  = beta
        self.L: Optional[float] = None
        self.T: float = 0.0
        self._n: int = 0

    def update(self, y: float) -> float:
        """Ingest new observation. Returns smoothed level."""
        if self.L is None:
            self.L = y
            return y
        prev_L = self.L
        self.L = self.alpha * y + (1.0 - self.alpha) * (self.L + self.T)
        self.T = self.beta  * (self.L - prev_L) + (1.0 - self.beta) * self.T
        self._n += 1
        return self.L

    def forecast(self, h: int) -> Optional[float]:
        """Forecast h steps ahead. Returns None until initialised."""
        if self.L is None:
            return None
        return max(0.0, self.L + h * self.T)

    def residual(self, y: float) -> float:
        """Residual of latest observation vs 1-step forecast."""
        if self.L is None:
            return 0.0
        return y - (self.L + self.T)

    def reset(self):
        self.L = None
        self.T = 0.0
        self._n = 0


class HoltWinters:
    """
    Additive Holt-Winters with daily seasonality.
    Suitable for longer-horizon planning (15 min - 1 hour ahead).

    Level:   L_t = α·(y_t - S_{t-m}) + (1-α)·(L_{t-1} + T_{t-1})
    Trend:   T_t = β·(L_t - L_{t-1})  + (1-β)·T_{t-1}
    Season:  S_t = γ·(y_t - L_t)       + (1-γ)·S_{t-m}
    Forecast: ŷ_{t+h} = (L_t + h·T_t) + S_{t+h-m}
    """

    def __init__(self, season_len: int, alpha: float = 0.2,
                 beta: float = 0.02, gamma: float = 0.1):
        self.m     = season_len
        self.alpha = alpha
        self.beta  = beta
        self.gamma = gamma
        self.L:  Optional[float]  = None
        self.T:  float            = 0.0
        self.S:  List[float]      = [0.0] * season_len
        self._t: int              = 0

    def update(self, y: float) -> float:
        t = self._t % self.m
        if self.L is None:
            self.L = y
            return y
        prev_L = self.L
        self.L = self.alpha * (y - self.S[t]) + (1.0 - self.alpha) * (self.L + self.T)
        self.T = self.beta  * (self.L - prev_L) + (1.0 - self.beta) * self.T
        self.S[t] = self.gamma * (y - self.L) + (1.0 - self.gamma) * self.S[t]
        self._t += 1
        return self.L

    def forecast(self, h: int) -> Optional[float]:
        if self.L is None:
            return None
        t_h = (self._t + h - 1) % self.m
        return max(0.0, self.L + h * self.T + self.S[t_h])


class ZonePredictor:
    """
    Per-zone compound predictor for all load components + generation.
    Provides forecasts at 5s (50 ticks), 30s (300), and 60s (600).
    """

    COMPONENTS  = ["residential", "industrial", "commercial", "ev", "total"]
    GEN_SOURCES = ["solar", "wind", "bess"]
    HORIZONS    = {
        "5s":  50,
        "30s": 300,
        "60s": 600,
    }

    def __init__(self, zone_id: str):
        self.zone_id  = zone_id
        self.demand   = {c: HoltDES(alpha=0.30, beta=0.04) for c in self.COMPONENTS}
        self.gen      = {s: HoltDES(alpha=0.35, beta=0.06) for s in self.GEN_SOURCES}
        self._history = {c: deque(maxlen=HISTORY_LEN) for c in self.COMPONENTS + self.GEN_SOURCES}
        self._tick    = 0

    def update_demand(self, components: Dict[str, float]):
        """Feed latest demand observation."""
        for c in self.COMPONENTS:
            v = components.get(c, components.get("total", 0.0))
            self.demand[c].update(v)
            self._history[c].append(v)

    def update_gen(self, sources: Dict[str, float]):
        """Feed latest generation observation."""
        for s in self.GEN_SOURCES:
            v = sources.get(s, 0.0)
            self.gen[s].update(v)
            self._history[s].append(v)

        self._tick += 1

    def forecast_demand(self) -> Dict[str, Dict[str, float]]:
        """
        Returns: {component: {horizon: predicted_MW}}
        """
        result = {}
        for c, des in self.demand.items():
            result[c] = {}
            for label, h in self.HORIZONS.items():
                pred = des.forecast(h)
                result[c][label] = round(pred, 3) if pred is not None else None
        return result

    def forecast_gen(self) -> Dict[str, Dict[str, float]]:
        result = {}
        for s, des in self.gen.items():
            result[s] = {}
            for label, h in self.HORIZONS.items():
                pred = des.forecast(h)
                result[s][label] = round(pred, 3) if pred is not None else None
        return result

    def forecast_net_import(self) -> Dict[str, Optional[float]]:
        """
        Forecast of grid import needed per horizon.
        net_import = demand_total - local_gen_total
        """
        result = {}
        for label, h in self.HORIZONS.items():
            d   = self.demand["total"].forecast(h)
            s   = self.gen["solar"].forecast(h)
            w   = self.gen["wind"].forecast(h)
            b   = self.gen["bess"].forecast(h)
            if d is None:
                result[label] = None
            else:
                local = (s or 0) + (w or 0) + (b or 0)
                result[label] = round(max(0.0, d - local), 3)
        return result

    def get_trend_summary(self) -> dict:
        """
        Returns level + trend for each component — used in dashboard.
        A positive trend on demand with negative trend on solar is a stress signal.
        """
        return {
            "demand_trend_MW_per_s": round(self.demand["total"].T * 10, 4),  # per sec
            "solar_trend_MW_per_s":  round(self.gen["solar"].T * 10, 4),
            "demand_level_MW":       round(self.demand["total"].L or 0, 2),
            "solar_level_MW":        round(self.gen["solar"].L or 0, 2),
        }


class SystemPredictor:
    """
    System-wide predictor aggregating all three zones.
    Also forecasts HV bus loading and frequency.
    """

    def __init__(self):
        self.zones = {z: ZonePredictor(z) for z in ["A", "B", "C"]}
        self._freq_des    = HoltDES(alpha=0.4, beta=0.01)
        self._hv_des      = HoltDES(alpha=0.25, beta=0.04)

    def update(
        self,
        zone_demands: Dict[str, Dict[str, float]],
        zone_gen:     Dict[str, Dict[str, float]],
        frequency_Hz: float,
        hv_load_MW:   float,
    ):
        for z in ["A", "B", "C"]:
            if z in zone_demands:
                self.zones[z].update_demand(zone_demands[z])
            if z in zone_gen:
                self.zones[z].update_gen(zone_gen[z])
        self._freq_des.update(frequency_Hz)
        self._hv_des.update(hv_load_MW)

    def get_system_forecast(self) -> dict:
        """Full system forecast dict for API response."""
        zone_forecasts = {}
        total_demand_forecast = {h: 0.0 for h in ("5s", "30s", "60s")}

        for z, zp in self.zones.items():
            d_fc = zp.forecast_demand()
            g_fc = zp.forecast_gen()
            ni   = zp.forecast_net_import()
            tr   = zp.get_trend_summary()

            zone_forecasts[z] = {
                "demand": d_fc,
                "gen":    g_fc,
                "net_import": ni,
                "trends": tr,
            }
            for h in ("5s", "30s", "60s"):
                if d_fc.get("total", {}).get(h) is not None:
                    total_demand_forecast[h] += d_fc["total"][h]

        freq_5s  = self._freq_des.forecast(50)
        hv_5s    = self._hv_des.forecast(50)
        hv_30s   = self._hv_des.forecast(300)

        return {
            "zones": zone_forecasts,
            "system": {
                "total_demand": {h: round(v, 2) for h, v in total_demand_forecast.items()},
                "frequency_5s": round(freq_5s, 4) if freq_5s else None,
                "hv_load_5s":   round(hv_5s, 2)  if hv_5s  else None,
                "hv_load_30s":  round(hv_30s, 2) if hv_30s else None,
            }
        }
