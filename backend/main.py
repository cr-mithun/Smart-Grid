"""
main.py — TNEB Smart Grid Platform API  (entry point)
Run from project root:  python backend/main.py

FastAPI server:
  WebSocket  /ws/grid         → 100ms real-time grid state
  GET        /api/grid        → latest snapshot
  GET        /api/zones/{z}   → zone detail + forecast
  GET        /api/alerts      → recent alerts
  GET        /api/forecast    → AI predictions
  GET        /api/pricing     → current pricing signals
  GET        /api/health      → health check
  POST       /api/control/fault   → inject / restore line fault
  POST       /api/control/speed   → adjust simulation speed
  GET        /                → serve SCADA dashboard HTML
"""

import asyncio
import json
import logging
import pathlib
import sys
import time
from contextlib import asynccontextmanager
from typing import Dict, List, Optional, Set

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

# ── Path setup: add backend/ to sys.path so sub-packages resolve ──────────
_BACKEND = pathlib.Path(__file__).parent          # .../smart_grid/backend
_ROOT    = _BACKEND.parent                         # .../smart_grid  (project root)
sys.path.insert(0, str(_BACKEND))

from simulation.data_streamer import GridDataStream
from core.load_balancer       import LoadBalancer
from core.self_healer         import SelfHealer
from core.pricing             import PricingEngine
from ai.holt_predictor        import SystemPredictor
from ai.anomaly_detector      import SystemAnomalyDetector

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("grid_api")

FRONTEND_DIR = _ROOT / "frontend"


# ── Shared mutable state ──────────────────────────────────────────────────
class GridState:
    def __init__(self):
        self.latest:     Optional[dict] = None
        self.tick:       int = 0
        self.running:    bool = False
        self.speed:      float = 1.0
        self.faulted_lines: Set[str] = set()
        self.ws_clients: Set[WebSocket] = set()


grid_state = GridState()


# ── External wind curve (IEC 61400-12) ───────────────────────────────────
def _ext_wind(v_ms: float, cap: float,
              v_ci: float = 3.0, v_r: float = 12.0, v_co: float = 25.0) -> float:
    if v_ms < v_ci or v_ms >= v_co:
        return 0.0
    if v_ms >= v_r:
        return cap
    return cap * ((v_ms - v_ci) / (v_r - v_ci)) ** 3


# ── 100ms orchestration loop ──────────────────────────────────────────────
async def grid_loop():
    """
    Core real-time loop:
      raw telemetry → physics (C kernel) → load balancer
        → self-healer → AI predictor → anomaly detector
        → pricing → broadcast JSON over WebSocket
    Each tick runs in ~0.5ms; wall-clock limited to 100ms.
    """
    stream    = GridDataStream(speed_multiplier=grid_state.speed, interval_ms=100.0)
    balancer  = LoadBalancer(initial_bess_soc=0.45)
    healer    = SelfHealer()
    pricer    = PricingEngine()
    predictor = SystemPredictor()
    detector  = SystemAnomalyDetector()

    all_alerts: List[dict] = []

    log.info("Grid orchestration loop STARTED (100ms tick)")

    async for tick_data in stream.stream():
        grid_state.tick += 1
        t0 = time.monotonic()

        zones = tick_data["zones"]
        hour  = tick_data["sim_hour"]

        # ── Extract demands and local generation ───────────────────────
        zone_demands   = {z: zones[z]["demand"]["total"]        for z in "ABC"}
        zone_local_gen = {
            z: (zones[z]["gen"]["solar"]
                + zones[z]["gen"]["wind"]
                + max(0.0, zones[z]["gen"]["bess"]))
            for z in "ABC"
        }

        # ── Weather-driven external availability ───────────────────────
        # Solar farm: proportional to average irradiance across zones
        avg_irr = sum(zones[z]["weather"]["solar_irradiance"] for z in "ABC") / 3.0
        ext_solar = min(150.0, 150.0 * avg_irr / 950.0) if avg_irr > 5 else 0.0

        # External wind farm at Udumalpet (ridge → 1.2× zone wind speed)
        avg_wind_v = sum(zones[z]["weather"]["wind_speed_ms"] for z in "ABC") / 3.0
        ext_wind   = _ext_wind(avg_wind_v * 1.2, 120.0)

        ext_avail = {
            "SOLAR_FARM_EXT_01": ext_solar,
            "WIND_FARM_EXT_01":  ext_wind,
            "COAL_PLANT_EXT_01": 300.0,   # coal always available
            "COAL_PLANT_EXT_02": 200.0,
        }

        # ── Load balancer (merit-order dispatch + BESS + I²R) ─────────
        balance = balancer.update(
            zone_demands  = zone_demands,
            local_gen     = zone_local_gen,
            ext_available = ext_avail,
            faulted_lines = list(grid_state.faulted_lines),
            dt_s          = 0.1,
        )

        # ── Self-healer (BFS min-loss rerouting) ──────────────────────
        heal_actions, heal_alerts = healer.process_tick(
            line_loadings_pct = balance.line_loadings,
            faulted_lines     = grid_state.faulted_lines,
            zone_demands      = zone_demands,
        )
        for a in heal_alerts:
            a["ts"] = tick_data["sim_time_str"]
            all_alerts.insert(0, a)

        # ── Pricing engine ────────────────────────────────────────────
        pricing = pricer.compute(
            gen_MW        = balance.total_gen_MW,
            demand_MW     = balance.total_demand_MW,
            frequency_Hz  = balance.frequency_Hz,
            renewable_pct = balance.renewable_pct,
            hour_of_day   = hour,
            line_loadings = balance.line_loadings,
            ext_dispatch  = balance.ext_dispatch,
        )

        # ── AI predictor ──────────────────────────────────────────────
        zone_demand_comps = {z: zones[z]["demand"] for z in "ABC"}
        zone_gen_sources  = {z: zones[z]["gen"]    for z in "ABC"}
        predictor.update(
            zone_demands = zone_demand_comps,
            zone_gen     = zone_gen_sources,
            frequency_Hz = balance.frequency_Hz,
            hv_load_MW   = balance.total_gen_MW,
        )
        forecast = predictor.get_system_forecast()

        # ── Anomaly detection (3-layer: physics + stat + temporal) ────
        zone_imports  = {z: balance.zones[z].grid_import_MW for z in "ABC"}
        zone_voltages = {z: balance.zones[z].voltage_pu     for z in "ABC"}
        zone_irr      = {z: zones[z]["weather"]["solar_irradiance"] for z in "ABC"}
        anom_alerts, anom_count = detector.process_tick(
            zone_demands    = zone_demand_comps,
            zone_gen        = zone_gen_sources,
            zone_imports    = zone_imports,
            zone_voltages   = zone_voltages,
            zone_irradiance = zone_irr,
            hour_of_day     = hour,
            frequency_Hz    = balance.frequency_Hz,
            holt_residuals  = {},
        )
        for a in anom_alerts + balance.alerts:
            a["ts"] = tick_data["sim_time_str"]
            all_alerts.insert(0, a)

        all_alerts = all_alerts[:200]

        # ── Build broadcast payload ───────────────────────────────────
        payload = {
            "tick":     grid_state.tick,
            "sim_time": tick_data["sim_time_str"],
            "sim_hour": round(hour, 3),
            "system": {
                "total_gen_MW":     balance.total_gen_MW,
                "total_demand_MW":  balance.total_demand_MW,
                "total_loss_MW":    balance.total_loss_MW,
                "renewable_pct":    balance.renewable_pct,
                "frequency_Hz":     balance.frequency_Hz,
                "rocof":            balance.rocof,
                "frequency_status": balance.frequency_status,
                "bess_soc_pct":     round(balance.bess_soc * 100, 1),
                "ev_signal":        balance.ev_signal,
                "ev_price":         balance.ev_price_signal,
                "anomaly_count":    anom_count,
            },
            "pricing":  pricing.to_dict(),
            "zones": {
                z: {
                    "demand_MW":          round(balance.zones[z].demand_MW, 2),
                    "local_gen_MW":       round(balance.zones[z].local_gen_MW, 2),
                    "grid_import_MW":     round(balance.zones[z].grid_import_MW, 2),
                    "bess_net_MW":        round(balance.zones[z].bess_net_MW, 2),
                    "net_imbalance_MW":   round(balance.zones[z].net_imbalance_MW, 2),
                    "feeder_loading_pct": round(balance.zones[z].feeder_loading_pct, 1),
                    "voltage_pu":         round(balance.zones[z].voltage_pu, 3),
                    "shed_MW":            round(balance.zones[z].shed_MW, 2),
                    "weather":            zones[z]["weather"],
                    "gen_breakdown":      zones[z]["gen"],
                    "demand_breakdown":   zones[z]["demand"],
                }
                for z in "ABC"
            },
            "ext_dispatch":     {k: round(v, 2) for k, v in balance.ext_dispatch.items()},
            "line_loadings":    balance.line_loadings,
            "inter_zone_flows": balance.inter_zone_flows,
            "faults":           healer.get_active_faults(),
            "forecast":         forecast,
            "alerts":           all_alerts[:20],
            "loop_ms":          round((time.monotonic() - t0) * 1000, 2),
        }

        grid_state.latest = payload

        # ── Broadcast ─────────────────────────────────────────────────
        if grid_state.ws_clients:
            msg  = json.dumps(payload)
            dead: Set[WebSocket] = set()
            for ws in list(grid_state.ws_clients):
                try:
                    await ws.send_text(msg)
                except Exception:
                    dead.add(ws)
            grid_state.ws_clients -= dead


# ── FastAPI app ───────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(grid_loop())
    log.info("TNEB Smart Grid Platform started — http://localhost:8000")
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    log.info("Grid loop stopped")


app = FastAPI(
    title="TNEB Smart Grid Platform",
    version="2.0.0",
    description="Autonomous real-time grid management — Coimbatore Multi-Zone",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Static frontend ───────────────────────────────────────────────────────
@app.get("/", include_in_schema=False)
async def serve_dashboard():
    html_path = FRONTEND_DIR / "index.html"
    if html_path.exists():
        return FileResponse(str(html_path))
    return {"message": "Put index.html in frontend/ directory"}


# ── WebSocket ─────────────────────────────────────────────────────────────
@app.websocket("/ws/grid")
async def ws_grid(ws: WebSocket):
    await ws.accept()
    grid_state.ws_clients.add(ws)
    log.info(f"WS client connected ({len(grid_state.ws_clients)} total)")
    try:
        # Send cached state immediately on connect
        if grid_state.latest:
            await ws.send_text(json.dumps(grid_state.latest))
        while True:
            await asyncio.wait_for(ws.receive_text(), timeout=30.0)
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    finally:
        grid_state.ws_clients.discard(ws)
        log.info(f"WS client disconnected ({len(grid_state.ws_clients)} remaining)")


# ── REST endpoints ────────────────────────────────────────────────────────
@app.get("/api/grid")
async def get_grid():
    if not grid_state.latest:
        raise HTTPException(503, "Grid not yet initialised — wait 1s")
    return grid_state.latest


@app.get("/api/zones/{zone_id}")
async def get_zone(zone_id: str):
    zone_id = zone_id.upper()
    if zone_id not in ("A", "B", "C"):
        raise HTTPException(400, f"Unknown zone '{zone_id}'. Valid: A B C")
    if not grid_state.latest:
        raise HTTPException(503, "Grid not yet initialised")
    return {
        "zone": zone_id,
        **grid_state.latest["zones"][zone_id],
        "forecast": grid_state.latest.get("forecast", {}).get("zones", {}).get(zone_id, {}),
    }


@app.get("/api/alerts")
async def get_alerts():
    return {"alerts": (grid_state.latest or {}).get("alerts", [])}


@app.get("/api/forecast")
async def get_forecast():
    if not grid_state.latest:
        raise HTTPException(503, "Grid not yet initialised")
    return grid_state.latest.get("forecast", {})


@app.get("/api/pricing")
async def get_pricing():
    if not grid_state.latest:
        raise HTTPException(503, "Grid not yet initialised")
    return grid_state.latest.get("pricing", {})


@app.get("/api/healer")
async def get_healer():
    return {
        "active_faults": [],   # populated by SelfHealer singleton
        "heal_log":      [],
    }


@app.get("/api/health")
async def health():
    return {
        "status":   "running" if grid_state.tick > 0 else "starting",
        "tick":     grid_state.tick,
        "ws_clients": len(grid_state.ws_clients),
        "faulted_lines": list(grid_state.faulted_lines),
        "speed":    grid_state.speed,
    }


# ── Control endpoints ─────────────────────────────────────────────────────
class FaultRequest(BaseModel):
    line_id: str
    action: str   # "fault" | "restore"


@app.post("/api/control/fault")
async def inject_fault(req: FaultRequest):
    VALID_LINES = {
        "TL_COAL1_HV", "TL_COAL2_HV", "TL_SOLAR_HV", "TL_WIND_HV",
        "TL_HV_SUBA", "TL_HV_SUBB", "TL_HV_SUBC",
        "TL_SUBA_SUBB", "TL_SUBB_SUBC", "TL_SUBA_SUBC",
    }
    if req.line_id not in VALID_LINES:
        raise HTTPException(400, f"Unknown line '{req.line_id}'")
    if req.action == "fault":
        grid_state.faulted_lines.add(req.line_id)
        log.warning(f"MANUAL FAULT: {req.line_id}")
        return {"status": "ok", "faulted": req.line_id}
    elif req.action == "restore":
        grid_state.faulted_lines.discard(req.line_id)
        log.info(f"MANUAL RESTORE: {req.line_id}")
        return {"status": "ok", "restored": req.line_id}
    raise HTTPException(400, "action must be 'fault' or 'restore'")


class SpeedRequest(BaseModel):
    speed: float   # 1.0 = real-time, 10.0 = 10× accelerated


@app.post("/api/control/speed")
async def set_speed(req: SpeedRequest):
    if not (0.1 <= req.speed <= 100.0):
        raise HTTPException(400, "speed must be between 0.1 and 100.0")
    grid_state.speed = req.speed
    return {"status": "ok", "speed": req.speed}


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        log_level="info",
    )
