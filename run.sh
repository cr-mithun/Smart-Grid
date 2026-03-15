#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# run.sh — Start the TNEB Smart Grid server (run this every time)
#
# Automatically activates the .venv created by setup.sh
# ─────────────────────────────────────────────────────────────────────────────
set -e

CYAN='\033[0;36m'
YELLOW='\033[1;33m'
GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'

ROOT="$(cd "$(dirname "$0")" && pwd)"
VENV="$ROOT/.venv"

# ── Guard: setup must have been run first ────────────────────────────────────
if [ ! -d "$VENV" ]; then
  echo -e "${RED}[ERROR]${NC} .venv/ not found. Run ./setup.sh first."
  exit 1
fi

if [ ! -f "$ROOT/backend/physics/power_flow.so" ]; then
  echo -e "${YELLOW}[WARN]${NC}  power_flow.so not found — using Python physics fallback"
  echo "       (run ./setup.sh to compile the C kernel for full performance)"
fi

# ── Activate venv (Windows = Scripts/activate, Linux/Mac = bin/activate) ─────
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
  source "$VENV/Scripts/activate"
  VENV_PY="$VENV/Scripts/python.exe"
else
  source "$VENV/bin/activate"
  VENV_PY="$VENV/bin/python"
fi

# ── Launch ────────────────────────────────────────────────────────────────────
echo -e "${CYAN}╔══════════════════════════════════════════════════════════╗${NC}"
echo -e "${CYAN}║  TNEB Smart Grid Platform — Starting...                  ║${NC}"
echo -e "${CYAN}╠══════════════════════════════════════════════════════════╣${NC}"
echo -e "${CYAN}║  Dashboard:   ${GREEN}http://localhost:8000${CYAN}                       ║${NC}"
echo -e "${CYAN}║  API docs:    ${GREEN}http://localhost:8000/docs${CYAN}                  ║${NC}"
echo -e "${CYAN}║  WebSocket:   ${GREEN}ws://localhost:8000/ws/grid${CYAN}                 ║${NC}"
echo -e "${CYAN}║  Health:      ${GREEN}http://localhost:8000/api/health${CYAN}            ║${NC}"
echo -e "${CYAN}║                                                          ║${NC}"
echo -e "${CYAN}║  Test it:     ./test_connection.sh  (in another terminal)║${NC}"
echo -e "${CYAN}║  Stop:        Ctrl+C                                     ║${NC}"
echo -e "${CYAN}╚══════════════════════════════════════════════════════════╝${NC}"
echo ""

cd "$ROOT"
"$VENV_PY" backend/main.py
