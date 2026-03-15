"""
pricing.py — Real-Time Dynamic Pricing Engine

Implements a multi-signal pricing algorithm:
  - Supply/demand ratio (primary driver)
  - Frequency deviation (grid stress indicator)
  - Renewable penetration (carbon incentive)
  - Time-of-day peak adjustment
  - Congestion pricing on overloaded lines

This creates the economic signals that cause autonomous load adjustment
without human intervention — the "proactive execution of pricing signals"
mentioned in the problem statement.
"""

from dataclasses import dataclass
from typing import Dict


@dataclass
class PricingResult:
    base_price_rs_kwh:  float        # ₹/kWh
    ev_price_rs_kwh:    float        # EV charging-specific price
    industrial_price:   float        # Industrial tariff
    residential_price:  float        # Residential tariff
    signal:             str          # OVERSUPPLY | SURPLUS | NORMAL | TIGHT | CRITICAL
    signal_color:       str          # hex
    recommendation:     str          # Human-readable action
    demand_response:    str          # EV_CHARGE_NOW | NORMAL | DEFER_EV | SHED_LOAD
    carbon_intensity:   float        # gCO₂/kWh
    renewable_bonus:    float        # ₹/kWh discount for high-renewable periods
    congestion_charges: Dict[str, float]  # line_id → extra ₹/kWh
    price_forecast_1h:  float        # predicted price in 1 hour

    def to_dict(self) -> dict:
        return {
            "base":             round(self.base_price_rs_kwh, 2),
            "ev":               round(self.ev_price_rs_kwh, 2),
            "industrial":       round(self.industrial_price, 2),
            "residential":      round(self.residential_price, 2),
            "signal":           self.signal,
            "signal_color":     self.signal_color,
            "recommendation":   self.recommendation,
            "demand_response":  self.demand_response,
            "carbon_gco2_kwh":  round(self.carbon_intensity, 1),
            "renewable_bonus":  round(self.renewable_bonus, 2),
            "congestion":       {k: round(v, 2) for k, v in self.congestion_charges.items()},
            "forecast_1h":      round(self.price_forecast_1h, 2),
        }


# Carbon intensities (gCO₂/kWh) — IPCC values
CARBON = {
    "solar":  20,
    "wind":   7,
    "coal":   820,
}

class PricingEngine:
    """
    Computes real-time electricity price based on grid state.
    Prices are advisory signals — they shape EV and flexible load behaviour.
    """

    # Tier thresholds (gen / demand ratio)
    TIERS = [
        # (min_ratio, signal,      color,     base_₹, recommendation, DR_signal)
        (1.15, "OVERSUPPLY", "#22c55e", 2.2,  "Charge EVs & BESS — export surplus renewable", "EV_CHARGE_NOW"),
        (1.06, "SURPLUS",    "#86efac", 3.5,  "Flexible loads welcome — abundant supply",     "EV_CHARGE_NOW"),
        (0.97, "NORMAL",     "#fbbf24", 5.0,  "Grid balanced — standard tariff",              "NORMAL"),
        (0.90, "TIGHT",      "#f97316", 8.5,  "Defer EV charging — grid stressed",            "DEFER_EV"),
        (0.00, "CRITICAL",   "#ef4444", 13.0, "Emergency pricing — shed non-critical loads",  "SHED_LOAD"),
    ]

    def compute(
        self,
        gen_MW: float,
        demand_MW: float,
        frequency_Hz: float,
        renewable_pct: float,
        hour_of_day: float,
        line_loadings: Dict[str, float],    # line_id → pct
        ext_dispatch: Dict[str, float],     # gen_id → MW
    ) -> PricingResult:
        ratio = gen_MW / max(demand_MW, 1.0)

        # Base price from supply/demand tier
        signal, color, base, rec, dr = self._tier(ratio)

        # Frequency adjustment: ±₹0.5/kWh per 0.5 Hz deviation
        freq_adj = abs(frequency_Hz - 50.0) * 1.0
        if frequency_Hz < 50.0:
            base += freq_adj  # scarcity premium
        else:
            base -= freq_adj * 0.3  # slight discount for overfreq

        # Renewable penetration bonus (incentivise consumption during green hours)
        renew_bonus = max(0.0, (renewable_pct - 40.0) / 100.0 * 2.0)  # up to ₹2 discount

        # Time-of-use multiplier (Tamil Nadu ToU: peak 18:00–22:00)
        h = hour_of_day % 24
        tou_mult = 1.0
        if 18 <= h < 22:
            tou_mult = 1.25   # evening peak premium
        elif 0 <= h < 5:
            tou_mult = 0.75   # night valley discount

        adjusted_base = max(1.0, (base - renew_bonus) * tou_mult)

        # Congestion charges on overloaded lines
        congestion: Dict[str, float] = {}
        for lid, pct in line_loadings.items():
            if pct > 85:
                cong = (pct - 85) / 15.0 * 2.0  # ₹0–₹2 for 85–100% loading
                congestion[lid] = cong

        # Tariff differentiation
        ev_price   = adjusted_base * (0.7 if dr == "EV_CHARGE_NOW" else 1.4 if dr in ("DEFER_EV", "SHED_LOAD") else 1.0)
        ind_price  = adjusted_base * 1.15  # industrial pays slightly more
        res_price  = adjusted_base * 0.90  # residential cross-subsidy

        # Carbon intensity (dispatch-weighted)
        solar_MW = ext_dispatch.get("SOLAR_FARM_EXT_01", 0)
        wind_MW  = ext_dispatch.get("WIND_FARM_EXT_01", 0)
        coal_MW  = (ext_dispatch.get("COAL_PLANT_EXT_01", 0) +
                    ext_dispatch.get("COAL_PLANT_EXT_02", 0))
        total_ext = max(solar_MW + wind_MW + coal_MW, 1.0)
        carbon_g  = (solar_MW * CARBON["solar"] +
                     wind_MW  * CARBON["wind"]  +
                     coal_MW  * CARBON["coal"]) / total_ext

        # 1-hour price forecast (simple heuristic: ToU + trend)
        h1 = (h + 1) % 24
        tou_1h = 1.25 if 18 <= h1 < 22 else 0.75 if 0 <= h1 < 5 else 1.0
        forecast_1h = max(1.0, adjusted_base * tou_1h)

        return PricingResult(
            base_price_rs_kwh  = round(adjusted_base, 2),
            ev_price_rs_kwh    = round(ev_price, 2),
            industrial_price   = round(ind_price, 2),
            residential_price  = round(res_price, 2),
            signal             = signal,
            signal_color       = color,
            recommendation     = rec,
            demand_response    = dr,
            carbon_intensity   = round(carbon_g, 1),
            renewable_bonus    = round(renew_bonus, 2),
            congestion_charges = {k: round(v, 2) for k, v in congestion.items()},
            price_forecast_1h  = round(forecast_1h, 2),
        )

    def _tier(self, ratio: float):
        for min_r, signal, color, base, rec, dr in self.TIERS:
            if ratio >= min_r:
                return signal, color, base, rec, dr
        return self.TIERS[-1][1:]
