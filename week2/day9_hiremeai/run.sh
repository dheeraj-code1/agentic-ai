#!/usr/bin/env bash
# Start the backend, run one or all HireMeAI platform bots, then stop the backend.
# Default platform is "naukri" (100% backwards-compatible with existing ./run.sh calls).
# Use --platform all to run naukri -> wellfound -> instahyre -> ats in one single command.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
PORT="${PORT:-8000}"

PLATFORM="naukri"
BOT_ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --platform)
            if [[ $# -lt 2 ]]; then
                echo "Missing value for --platform (expected: all|naukri|wellfound|instahyre|ats)" >&2
                exit 2
            fi
            PLATFORM="$2"
            shift 2
            ;;
        --platform=*)
            PLATFORM="${1#*=}"
            shift
            ;;
        *)
            BOT_ARGS+=("$1")
            shift
            ;;
    esac
done

case "$PLATFORM" in
    all)
        PLATFORMS=(naukri wellfound instahyre ats)
        ;;
    naukri|wellfound|instahyre|ats)
        PLATFORMS=("$PLATFORM")
        ;;
    *)
        echo "Unknown --platform '$PLATFORM'. Expected: all | naukri | wellfound | instahyre | ats" >&2
        exit 2
        ;;
esac

run_one_platform() {
    local plat="$1"
    local workdir script
    case "$plat" in
        naukri)
            workdir="$ROOT/bot"
            script="main.py"
            ;;
        wellfound)
            workdir="$ROOT"
            script="bots/wellfound.py"
            ;;
        instahyre)
            workdir="$ROOT"
            script="bots/instahyre.py"
            ;;
        ats)
            workdir="$ROOT"
            script="bots/ats_filler.py"
            ;;
    esac

    echo ""
    echo "============================================================"
    echo "  HireMeAI Platform: $plat"
    echo "============================================================"
    (
        cd "$workdir"
        HIREMEAI_PLATFORM="$plat" \
        HIREMEAI_COMBINED_REPORT_DIR="$COMBINED_REPORT_DIR" \
        API_BASE_URL="http://127.0.0.1:$PORT" \
        CHAT_API_URL="http://127.0.0.1:$PORT/chat_naukari" \
        SCORE_API_URL="http://127.0.0.1:$PORT/score" \
            uv run python "$script" "${BOT_ARGS[@]}"
    )
}

# Fast path: --help does not need the backend server running
for arg in "${BOT_ARGS[@]}"; do
    if [[ "$arg" == "-h" || "$arg" == "--help" ]]; then
        for plat in "${PLATFORMS[@]}"; do
            run_one_platform "$plat"
        done
        exit 0
    fi
done

COMBINED_REPORT_DIR=""
if [[ "${#PLATFORMS[@]}" -gt 1 ]]; then
    COMBINED_REPORT_DIR="$(mktemp -d /tmp/hiremeai_report_XXXXXX)"
fi

(cd "$ROOT/backend" && exec uv run uvicorn main:app --port "$PORT") &
BACKEND_PID=$!
INTERRUPTED=0
cleanup() {
    kill "$BACKEND_PID" 2>/dev/null || true
    wait "$BACKEND_PID" 2>/dev/null || true
    for dport in 9322 9323 9324; do
        pkill -f -- "--remote-debugging-port=$dport" 2>/dev/null || true
    done
    if [[ -n "$COMBINED_REPORT_DIR" && -d "$COMBINED_REPORT_DIR" ]]; then
        rm -rf "$COMBINED_REPORT_DIR" 2>/dev/null || true
    fi
}
on_interrupt() {
    INTERRUPTED=1
    cleanup
    exit 130
}
trap cleanup EXIT
trap on_interrupt INT TERM

echo "Waiting for backend on port $PORT..."
READY=0
for _ in $(seq 1 60); do
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "Backend failed to start (is port $PORT already in use?)." >&2
        exit 1
    fi
    if curl -sf "http://127.0.0.1:$PORT/health" | grep -q '"/fill_fields"'; then
        READY=1
        break
    fi
    sleep 1
done

if [[ "$READY" -ne 1 ]] || ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "Backend did not become ready on port $PORT." >&2
    exit 1
fi

OVERALL_RC=0
for plat in "${PLATFORMS[@]}"; do
    if [[ "$INTERRUPTED" -ne 0 ]] || ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "[STOP] Interrupted or backend stopped; aborting remaining platforms." >&2
        exit 130
    fi
    if ! run_one_platform "$plat"; then
        if [[ "$INTERRUPTED" -ne 0 ]] || ! kill -0 "$BACKEND_PID" 2>/dev/null; then
            exit 130
        fi
        echo "[WARN] Platform '$plat' exited with non-zero status; continuing..." >&2
        OVERALL_RC=1
    fi
done

if [[ -n "$COMBINED_REPORT_DIR" && -d "$COMBINED_REPORT_DIR" ]]; then
    (cd "$ROOT" && uv run python utils/report.py --combine "$COMBINED_REPORT_DIR")
fi

exit "$OVERALL_RC"
