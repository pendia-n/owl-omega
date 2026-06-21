#!/bin/bash
# OWL Trading Loop - runs owl.py every 5 minutes after previous run completes

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_FILE="${SCRIPT_DIR}/owl_loop.log"
PID_FILE="${SCRIPT_DIR}/owl_loop.pid"

# Use the same venv Python as zen.py
PYTHON="${SCRIPT_DIR}/zen/venv/bin/python3"

# Kill existing loop if running
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Killing existing loop PID $OLD_PID" | tee -a "$LOG_FILE"
        kill "$OLD_PID" 2>/dev/null
        sleep 2
    fi
    rm -f "$PID_FILE"
fi

echo $$ > "$PID_FILE"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] OWL loop started, PID $$" | tee -a "$LOG_FILE"

while true; do
    TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')
    echo "[$TIMESTAMP] Starting cycle..." | tee -a "$LOG_FILE"

    START_MS=$($PYTHON -c "import time; print(int(time.time()*1000))")

    $PYTHON "${SCRIPT_DIR}/owl.py" run >> "$LOG_FILE" 2>&1

    EXIT_CODE=$?
    END_MS=$($PYTHON -c "import time; print(int(time.time()*1000))")
    ELAPSED_MS=$((END_MS - START_MS))
    ELAPSED_SEC=$((ELAPSED_MS / 1000))

    TIMESTAMP_END=$(date '+%Y-%m-%d %H:%M:%S')

    if [ $EXIT_CODE -eq 0 ]; then
        echo "[$TIMESTAMP_END] Cycle completed in ${ELAPSED_MS}ms" | tee -a "$LOG_FILE"
    else
        echo "[$TIMESTAMP_END] Cycle FAILED (exit $EXIT_CODE) in ${ELAPSED_MS}ms" | tee -a "$LOG_FILE"
    fi

    # Sleep 60 seconds flat (responsive enough for 15m/30m/1h data)
    SLEEP_SEC=60

    echo "[$TIMESTAMP_END] Sleeping ${SLEEP_SEC}s..." | tee -a "$LOG_FILE"
    sleep "$SLEEP_SEC"
done
