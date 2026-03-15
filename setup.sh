#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# setup.sh — ONE-TIME setup for TNEB Smart Grid Platform
#
# Run this ONCE after cloning / first download.
# After this, just use ./run.sh every time you want to start the server.
#
# What this does:
#   1. Creates a Python virtual environment in .venv/
#   2. Installs all pip dependencies INTO the venv (not your global Python)
#   3. Compiles the C physics kernel → backend/physics/power_flow.so
#
# You do NOT need to re-run this unless you:
#   - Delete the .venv/ folder
#   - Delete backend/physics/power_flow.so
#   - Update requirements.txt
#   - Change power_flow.c
# ─────────────────────────────────────────────────────────────────────────────
set -e

CYAN='\033[0;36m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

ROOT="$(cd "$(dirname "$0")" && pwd)"
VENV="$ROOT/.venv"
SO_FILE="$ROOT/backend/physics/power_flow.so"

echo -e "${CYAN}╔══════════════════════════════════════════════════╗${NC}"
echo -e "${CYAN}║     TNEB Smart Grid — One-Time Setup             ║${NC}"
echo -e "${CYAN}╚══════════════════════════════════════════════════╝${NC}"
echo ""

# ── Detect Python command (Windows = python, Linux/Mac = python3) ────────────
if command -v python3 &>/dev/null && python3 -c "import sys; sys.exit(0 if sys.version_info>=(3,8) else 1)" 2>/dev/null; then
  PY="python3"
elif command -v python &>/dev/null && python -c "import sys; sys.exit(0 if sys.version_info>=(3,8) else 1)" 2>/dev/null; then
  PY="python"
else
  echo -e "${RED}[ERROR]${NC} Python 3.8+ not found."
  echo "  Windows: install from https://www.python.org/downloads/ (check 'Add to PATH')"
  echo "  Then close and reopen Git Bash and retry."
  exit 1
fi
echo -e "      Detected Python command: ${GREEN}$PY${NC} ($($PY --version))"
echo ""

# ── Detect OS for venv activate path ─────────────────────────────────────────
# Windows Git Bash: .venv/Scripts/activate
# Linux / macOS:    .venv/bin/activate
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
  ACTIVATE="$VENV/Scripts/activate"
  IS_WINDOWS=true
else
  ACTIVATE="$VENV/bin/activate"
  IS_WINDOWS=false
fi

# ── Step 1: Virtual environment ─────────────────────────────────────────────
if [ -d "$VENV" ]; then
  echo -e "${YELLOW}[1/3]${NC} .venv/ already exists — skipping venv creation"
  echo "       (delete .venv/ and re-run setup.sh for a clean install)"
else
  echo -e "${CYAN}[1/3]${NC} Creating Python virtual environment at .venv/ ..."
  "$PY" -m venv "$VENV"
  echo -e "${GREEN}      ✓ Virtual environment created${NC}"
fi

source "$ACTIVATE"

# On Windows Git Bash, 'which python' resolves oddly — use $VENV path directly
if [ "$IS_WINDOWS" = true ]; then
  VENV_PY="$VENV/Scripts/python.exe"
else
  VENV_PY="$VENV/bin/python"
fi
echo -e "      Using Python: $VENV_PY ($("$VENV_PY" --version))"
echo ""

# ── Step 2: Install pip dependencies ────────────────────────────────────────
echo -e "${CYAN}[2/3]${NC} Installing Python dependencies into .venv/ ..."
"$VENV_PY" -m pip install --upgrade pip --quiet
"$VENV_PY" -m pip install -r "$ROOT/requirements.txt"
echo -e "${GREEN}      ✓ All packages installed${NC}"
echo ""

# ── Step 3: Compile C physics kernel ────────────────────────────────────────
SKIP_C=false
for arg in "$@"; do
  [[ "$arg" == "--skip-c" ]] && SKIP_C=true
done

if [ "$SKIP_C" = true ]; then
  echo -e "${YELLOW}[SKIP]${NC} --skip-c flag set — skipping C kernel compilation"
  echo "       The server will use the pure-Python physics fallback."
elif [ -f "$SO_FILE" ]; then
  echo -e "${YELLOW}[SKIP]${NC} power_flow.so already compiled — skipping"
  echo "       (delete $SO_FILE and re-run setup.sh to recompile)"
else
  echo -e "${CYAN}[3/3]${NC} Compiling C physics kernel ..."

  if ! command -v gcc &>/dev/null; then
    echo -e "${YELLOW}[WARN]${NC}  gcc not found — skipping C kernel."
    if [ "$IS_WINDOWS" = true ]; then
      echo ""
      echo "  To get gcc on Windows (optional — only needed for max performance):"
      echo "  1. Run in PowerShell:  winget install -e --id MSYS2.MSYS2"
      echo "  2. Open 'MSYS2 UCRT64' from Start Menu and run:"
      echo "       pacman -S --noconfirm mingw-w64-ucrt-x86_64-gcc"
      echo "  3. Add C:\\msys64\\ucrt64\\bin to Windows PATH"
      echo "  4. Restart Git Bash and re-run ./setup.sh"
    fi
    echo ""
    echo -e "  ${YELLOW}Continuing with Python physics fallback (fully functional, ~50x slower).${NC}"
  else
    cd "$ROOT/backend/physics"
    make clean 2>/dev/null || true
    make
    cd "$ROOT"
    echo -e "${GREEN}      ✓ power_flow.so compiled successfully${NC}"
  fi
fi
echo ""

# ── Done ─────────────────────────────────────────────────────────────────────
echo -e "${GREEN}╔══════════════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║  Setup complete!                                 ║${NC}"
echo -e "${GREEN}║                                                  ║${NC}"
echo -e "${GREEN}║  Start the server:   ./run.sh                    ║${NC}"
echo -e "${GREEN}║  Test everything:    ./test_connection.sh        ║${NC}"
echo -e "${GREEN}╚══════════════════════════════════════════════════╝${NC}"
