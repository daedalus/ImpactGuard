#!/bin/bash
# Download tla2tools.jar (TLC model checker) for tools/tla_extract.py --check.
# Lands at ~/.cache/impactguard/tla/tla2tools.jar (override: IMPACTGUARD_TLA_JAR);
# needs java on PATH to run.
#
# Usage:
#   formal/vendor_tla.sh                    # Download & verify
#   formal/vendor_tla.sh --version=1.8.0    # Specific release (default: 1.8.0)
#
# Requirements: curl, java

set -e

TLA_VERSION="${TLA_VERSION:-1.8.0}"
for arg in "$@"; do
    case "$arg" in
        --version=*) TLA_VERSION="${arg#*=}" ;;
    esac
done

JAR="${IMPACTGUARD_TLA_JAR:-$HOME/.cache/impactguard/tla/tla2tools.jar}"
TLA_DIR="$(dirname "$JAR")"
DOWNLOAD_URL="https://github.com/tlaplus/tlaplus/releases/download/v${TLA_VERSION}/tla2tools.jar"

mkdir -p "$TLA_DIR"

# ── Step 1: Download ─────────────────────────────────────────────
if [ ! -f "$JAR" ]; then
    echo "[1/2] Downloading tla2tools.jar $TLA_VERSION..."
    tmp="$(mktemp "$TLA_DIR/tla2tools.XXXXXX")"
    curl -fSL -o "$tmp" "$DOWNLOAD_URL" || {
        rm -f "$tmp"
        echo "ERROR: Download failed. Try a different version with --version=N"
        exit 1
    }
    mv "$tmp" "$JAR"
    echo "  OK: $JAR"
else
    echo "[1/2] tla2tools.jar already at $JAR"
fi

# ── Step 2: Verify ──────────────────────────────────────────────
echo "[2/2] Verifying..."
command -v java &>/dev/null || { echo "ERROR: java not on PATH"; exit 1; }
# SANY (the parser TLC uses) on the hand-written outcome model: proves the jar runs and the model parses.
java -cp "$JAR" tla2sany.SANY "$(dirname "$0")/tla/Guards.tla" &>/dev/null || {
    echo "ERROR: $JAR cannot parse formal/tla/Guards.tla"
    exit 1
}
echo "  OK: SANY parses Guards.tla"

echo "=== TLC vendored ==="
echo "Check a guard subsystem with:"
echo "  python tools/tla_extract.py gate --check"
