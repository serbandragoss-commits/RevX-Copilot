#!/bin/bash
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPORT="$SCRIPT_DIR/Bionic_Model_Tuner_Last_Scan.txt"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required." | tee "$REPORT"
  exit 1
fi
python3 "$SCRIPT_DIR/bionic_model_tuner_macos.py" "$@" 2>&1 | tee "$REPORT"
exit "${PIPESTATUS[0]}"
