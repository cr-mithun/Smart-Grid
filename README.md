# TNEB Smart Grid Platform — Quickstart

## One-time setup (do this ONCE after extracting the zip)

```bash
cd smart_grid
chmod +x setup.sh run.sh
./setup.sh
```

This will:
1. Create a Python `.venv/` with all dependencies
2. Compile the C physics kernel → `backend/physics/power_flow.so`

**Requires:** Python 3.8+, gcc

- **Windows:** Install [Python](https://python.org/downloads) + [Git Bash](https://gitforwindows.org/) + gcc via MSYS2 (`winget install MSYS2.MSYS2`)
- **Mac:** `xcode-select --install` (installs gcc), Python from python.org
- **Linux:** `sudo apt install python3 python3-venv gcc` (Ubuntu/Debian)

---

## Start the server (every time)

```bash
./run.sh
```

Then open **http://localhost:8000** in your browser for the live SCADA dashboard.

---

## Place your zone data here

```
data/
  data_A/
    consumption.jsonl
    power_generation.jsonl
    weather.jsonl
  data_B/   ← same three files
  data_C/   ← same three files
```

If JSONL files are missing, the system auto-generates synthetic data (fully functional).

---

## API endpoints

| Endpoint | Description |
|---|---|
| `GET  /` | Live SCADA dashboard |
| `GET  /api/health` | Server health + tick counter |
| `GET  /api/grid` | Full system snapshot |
| `GET  /api/zones/A` | Zone A detail + forecast |
| `GET  /api/pricing` | Dynamic tariff signals |
| `GET  /api/alerts` | Recent anomaly alerts |
| `WS   /ws/grid` | 100ms real-time WebSocket stream |
| `POST /api/control/fault` | Inject/restore a line fault |

### Inject a fault (test self-healing):
```bash
curl -X POST http://localhost:8000/api/control/fault \
  -H "Content-Type: application/json" \
  -d '{"line_id": "TL_HV_SUBB", "action": "fault"}'
```

### Speed up simulation:
```bash
curl -X POST http://localhost:8000/api/control/speed \
  -H "Content-Type: application/json" \
  -d '{"speed": 10.0}'
```
