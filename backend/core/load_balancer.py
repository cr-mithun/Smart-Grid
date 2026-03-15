"""
load_balancer.py — Autonomous Load Balancing Orchestrator

Algorithm:
  1. Compute net zone imbalances (demand - local_gen)
  2. Run merit-order economic dispatch on external generators
  3. Allocate HV power to zones proportional to deficit
  4. Dispatch BESS (Zone A) for fast sub-second smoothing
  5. Trigger inter-zone transfer when one zone has surplus + another deficit
  6. Issue demand-response EV signals to shape flexible load
  7. Compute system-wide I²R losses via C kernel
"""

import time
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from physics.physics_bridge import (
    line_loss, optimal_dispatch, bess_dispatch,
    dc_power_flow, frequency
)
from core.topology import get_topology

log = logging.getLogger(__name__)


# ── Generator specs (from grid_infrastructure.json) ───────────────────────
GENERATORS = [
    {"id": "SOLAR_FARM_EXT_01",  "cap": 150.0, "cost": 0.0,  "renewable": True},
    {"id": "WIND_FARM_EXT_01",   "cap": 120.0, "cost": 0.5,  "renewable": True},
    {"id": "COAL_PLANT_EXT_01",  "cap": 300.0, "cost": 3.8,  "renewable": False},
    {"id": "COAL_PLANT_EXT_02",  "cap": 200.0, "cost": 4.2,  "renewable": False},
]

# BESS parameters (Zone A community battery)
BESS_P_MAX_MW     = 5.0
BESS_E_CAP_MWH    = 10.0
BESS_EFFICIENCY   = 0.92
BESS_SOC_MIN      = 0.10
BESS_SOC_MAX      = 0.90

# Spinning reserve target: 5% of peak load
SPINNING_RESERVE_PCT = 0.05

# Overload warning threshold
OVERLOAD_WARN_PCT = 0.80
OVERLOAD_TRIP_PCT = 0.95


@dataclass
class ZoneState:
    zone_id: str
    demand_MW: float              = 0.0
    local_gen_MW: float           = 0.0
    grid_import_MW: float         = 0.0
    bess_net_MW: float            = 0.0   # + discharge / - charge
    net_imbalance_MW: float       = 0.0   # demand - (local + import + bess)
    feeder_loading_pct: float     = 0.0
    voltage_pu: float             = 1.0
    shed_MW: float                = 0.0


@dataclass
class BalancerOutput:
    zones: Dict[str, ZoneState]   = field(default_factory=dict)
    ext_dispatch: Dict[str, float]= field(default_factory=dict)  # gen_id → MW
    total_gen_MW: float           = 0.0
    total_demand_MW: float        = 0.0
    total_loss_MW: float          = 0.0
    renewable_pct: float          = 0.0
    bess_soc: float               = 0.0
    frequency_Hz: float           = 50.0
    rocof: float                  = 0.0
    frequency_status: str         = "NORMAL"  # NORMAL | WARN | CRITICAL
    line_loadings: Dict[str, float] = field(default_factory=dict)
    alerts: List[dict]            = field(default_factory=list)
    inter_zone_flows: Dict[str, float] = field(default_factory=dict)
    ev_signal: str                = "NORMAL"  # NORMAL | DEFER | CHARGE_NOW
    ev_price_signal: float        = 5.0       # ₹/kWh
    timestamp_ms: int             = 0


class LoadBalancer:
    """
    Stateful autonomous load balancer.
    Call update() every 100ms with fresh telemetry.
    """

    def __init__(self, initial_bess_soc: float = 0.45):
        self.topo        = get_topology()
        self.bess_soc    = initial_bess_soc
        self.prev_freq   = 50.0
        self.tick        = 0

    def update(
        self,
        zone_demands: Dict[str, float],    # zone → total demand MW
        local_gen: Dict[str, float],        # zone → local gen MW (solar+wind)
        ext_available: Dict[str, float],    # gen_id → available MW (weather-adjusted)
        bess_soc_override: Optional[float] = None,
        faulted_lines: Optional[List[str]] = None,
        dt_s: float = 0.1,
    ) -> BalancerOutput:
        """
        Core dispatch algorithm. Runs in ~0.5ms (C kernel + Python orchestration).
        """
        self.tick += 1
        ts_ms = int(time.time() * 1000)
        alerts: List[dict] = []

        if bess_soc_override is not None:
            self.bess_soc = bess_soc_override

        # Mark faulted lines in topology
        faulted_lines = faulted_lines or []
        for lid in faulted_lines:
            self.topo.fault_line(lid)

        # ── Step 1: Zone net deficits ──────────────────────────────────
        zones = {z: ZoneState(zone_id=z) for z in ["A", "B", "C"]}
        total_demand = 0.0
        total_local  = 0.0

        for z in ["A", "B", "C"]:
            dem  = zone_demands.get(z, 0.0)
            lg   = local_gen.get(z, 0.0)
            zones[z].demand_MW    = dem
            zones[z].local_gen_MW = lg
            total_demand += dem
            total_local  += lg

        # Zone A BESS: dispatch against Zone A imbalance first
        zone_a_net = zones["A"].demand_MW - zones["A"].local_gen_MW
        bess_net, new_soc = bess_dispatch(
            surplus_MW    = -zone_a_net,  # positive surplus = excess local gen
            P_max_MW      = BESS_P_MAX_MW,
            E_capacity_MWh= BESS_E_CAP_MWH,
            soc           = self.bess_soc,
            soc_min       = BESS_SOC_MIN,
            soc_max       = BESS_SOC_MAX,
            efficiency    = BESS_EFFICIENCY,
            dt_h          = dt_s / 3600.0,
        )
        self.bess_soc = new_soc
        zones["A"].bess_net_MW = bess_net

        # ── Step 2: External merit-order dispatch ─────────────────────
        # Available capacity (weather-adjusted)
        avail = [min(g["cap"], ext_available.get(g["id"], g["cap"])) for g in GENERATORS]
        costs     = [g["cost"]      for g in GENERATORS]
        renew_fl  = [int(g["renewable"]) for g in GENERATORS]

        # Remaining HV demand after local gen and BESS
        hv_demand = max(0.0, total_demand - total_local + bess_net)

        ext_dispatch_list = optimal_dispatch(
            capacities_MW    = avail,
            marginal_costs   = costs,
            renewables       = renew_fl,
            P_required_MW    = hv_demand,
            P_reserve_pct    = SPINNING_RESERVE_PCT,
        )

        ext_dispatch = {GENERATORS[i]["id"]: ext_dispatch_list[i] for i in range(len(GENERATORS))}
        total_ext_gen = sum(ext_dispatch_list)
        renewable_MW  = (ext_dispatch["SOLAR_FARM_EXT_01"] +
                         ext_dispatch["WIND_FARM_EXT_01"]  +
                         local_gen.get("A", 0) + local_gen.get("B", 0) + local_gen.get("C", 0))

        # ── Step 3: Allocate HV to zones proportionally ───────────────
        zone_deficits = {}
        for z in ["A", "B", "C"]:
            net_after_bess = zones[z].demand_MW - zones[z].local_gen_MW
            if z == "A":
                net_after_bess += bess_net  # bess_net > 0 = discharge = reduces deficit
            zone_deficits[z] = max(0.0, net_after_bess)

        total_deficit = sum(zone_deficits.values()) or 1.0

        for z in ["A", "B", "C"]:
            alloc = total_ext_gen * (zone_deficits[z] / total_deficit)
            # I²R loss on HV feeder (110 kV lines)
            feeder_map = {"A": "TL_HV_SUBA", "B": "TL_HV_SUBB", "C": "TL_HV_SUBC"}
            ln = self.topo.lines.get(feeder_map.get(z, ""))
            if ln and not ln.faulted:
                loss = line_loss(alloc, ln.voltage_kV, ln.R_ohm_per_km, ln.length_km)
                loading = alloc / ln.max_MW if ln.max_MW > 0 else 0
                zones[z].grid_import_MW  = alloc - loss
                zones[z].feeder_loading_pct = loading * 100
                if loading > OVERLOAD_TRIP_PCT:
                    alerts.append({
                        "severity": "CRITICAL",
                        "code":     "THERMAL_OVERLOAD",
                        "message":  f"HV feeder {feeder_map[z]} at {loading*100:.1f}% capacity",
                        "zone":     z,
                    })
                elif loading > OVERLOAD_WARN_PCT:
                    alerts.append({
                        "severity": "WARNING",
                        "code":     "HIGH_LOADING",
                        "message":  f"HV feeder {feeder_map[z]} at {loading*100:.1f}%",
                        "zone":     z,
                    })
            elif ln and ln.faulted:
                # Self-healing handled by self_healer.py — log the fault
                zones[z].grid_import_MW = 0.0
                zones[z].feeder_loading_pct = 0.0
                alerts.append({
                    "severity": "CRITICAL",
                    "code":     "FEEDER_FAULT",
                    "message":  f"HV feeder {feeder_map[z]} FAULTED — self-heal triggered",
                    "zone":     z,
                })

        # ── Step 4: Inter-zone balancing ──────────────────────────────
        inter_zone_flows: Dict[str, float] = {}
        for z in ["A", "B", "C"]:
            gi  = zones[z].grid_import_MW
            dem = zones[z].demand_MW
            lg  = zones[z].local_gen_MW
            bss = zones[z].bess_net_MW if z == "A" else 0.0
            zones[z].net_imbalance_MW = dem - lg - gi - bss

        # Push surplus from over-supplied zone to deficit zone via tie lines
        tie_lines = {
            "TL_SUBA_SUBB": ("A", "B"),
            "TL_SUBB_SUBC": ("B", "C"),
            "TL_SUBA_SUBC": ("A", "C"),
        }
        for lid, (z1, z2) in tie_lines.items():
            if lid in faulted_lines:
                continue
            ln = self.topo.lines.get(lid)
            if not ln:
                continue
            imb1, imb2 = zones[z1].net_imbalance_MW, zones[z2].net_imbalance_MW
            # Transfer from negative imbalance (surplus) to positive (deficit)
            if imb1 < -0.5 and imb2 > 0.5:
                xfer = min(-imb1, imb2, ln.max_MW)
                loss = line_loss(xfer, ln.voltage_kV, ln.R_ohm_per_km, ln.length_km)
                net  = xfer - loss
                zones[z1].net_imbalance_MW += xfer
                zones[z2].net_imbalance_MW -= net
                inter_zone_flows[lid] = xfer
            elif imb2 < -0.5 and imb1 > 0.5:
                xfer = min(-imb2, imb1, ln.max_MW)
                loss = line_loss(xfer, ln.voltage_kV, ln.R_ohm_per_km, ln.length_km)
                net  = xfer - loss
                zones[z2].net_imbalance_MW += xfer
                zones[z1].net_imbalance_MW -= net
                inter_zone_flows[lid] = -xfer

        # ── Step 5: Check for residual load shed ──────────────────────
        for z in ["A", "B", "C"]:
            if zones[z].net_imbalance_MW > 1.0:
                zones[z].shed_MW = zones[z].net_imbalance_MW
                alerts.append({
                    "severity": "CRITICAL",
                    "code":     "LOAD_SHED",
                    "message":  f"Zone {z}: {zones[z].net_imbalance_MW:.2f}MW unservable — load shedding",
                    "zone":     z,
                })

        # ── Step 6: Frequency ─────────────────────────────────────────
        total_gen = total_ext_gen + total_local + (bess_net if bess_net > 0 else 0)
        freq_result = frequency(total_gen, total_demand, self.prev_freq, dt_s)
        self.prev_freq = freq_result["frequency_Hz"]

        freq_status = "NORMAL"
        f_hz = freq_result["frequency_Hz"]
        if freq_result["under_freq"]:
            freq_status = "CRITICAL"
            alerts.append({
                "severity": "CRITICAL",
                "code":     "UNDER_FREQUENCY",
                "message":  f"Frequency {f_hz:.3f}Hz < 49.5Hz — UFLS relay armed",
                "zone":     "SYSTEM",
            })
        elif freq_result["over_freq"]:
            freq_status = "WARN"
            alerts.append({
                "severity": "WARNING",
                "code":     "OVER_FREQUENCY",
                "message":  f"Frequency {f_hz:.3f}Hz > 50.5Hz — reduce generation",
                "zone":     "SYSTEM",
            })
        elif abs(freq_result["delta_f"]) > 0.1:
            freq_status = "WARN"

        # ── Step 7: EV demand response signal ─────────────────────────
        total_gen_final = total_gen
        gen_load_ratio  = total_gen_final / max(total_demand, 1.0)
        if gen_load_ratio > 1.10:
            ev_signal = "CHARGE_NOW"      # Oversupply: incentivise EV charging
            ev_price  = 2.5
        elif gen_load_ratio < 0.95:
            ev_signal = "DEFER"            # Stress: defer EV charging
            ev_price  = 10.0
        else:
            ev_signal = "NORMAL"
            ev_price  = 5.0

        # ── Step 8: Assemble line loadings dict ───────────────────────
        line_loadings = {}
        for lid, ln in self.topo.lines.items():
            flow = inter_zone_flows.get(lid, 0.0)
            if lid in ("TL_HV_SUBA", "TL_HV_SUBB", "TL_HV_SUBC"):
                z_map = {"TL_HV_SUBA": "A", "TL_HV_SUBB": "B", "TL_HV_SUBC": "C"}
                flow = zones[z_map[lid]].grid_import_MW
            loading = abs(flow) / ln.max_MW * 100 if ln.max_MW > 0 else 0
            line_loadings[lid] = round(loading, 1)

        # ── Totals ─────────────────────────────────────────────────────
        total_loss = sum(
            line_loss(abs(inter_zone_flows.get(lid, 0)), ln.voltage_kV, ln.R_ohm_per_km, ln.length_km)
            for lid, ln in self.topo.lines.items()
        )
        ren_pct = (renewable_MW / max(total_gen_final, 1.0)) * 100

        return BalancerOutput(
            zones          = zones,
            ext_dispatch   = ext_dispatch,
            total_gen_MW   = round(total_gen_final, 3),
            total_demand_MW= round(total_demand, 3),
            total_loss_MW  = round(total_loss, 4),
            renewable_pct  = round(ren_pct, 1),
            bess_soc       = round(new_soc, 4),
            frequency_Hz   = round(f_hz, 4),
            rocof          = round(freq_result["rocof"], 4),
            frequency_status = freq_status,
            line_loadings  = line_loadings,
            alerts         = alerts,
            inter_zone_flows = {k: round(v, 3) for k, v in inter_zone_flows.items()},
            ev_signal      = ev_signal,
            ev_price_signal= ev_price,
            timestamp_ms   = ts_ms,
        )
