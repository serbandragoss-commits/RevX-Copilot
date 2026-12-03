#!/bin/bash
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPORT="$SCRIPT_DIR/Bionic_Model_Tuner_Last_Apply.txt"
read -r -p "Type APPLY to write defaults for verified local GGUF models only: " CONFIRM
if [[ "$CONFIRM" != "APPLY" ]]; then
  echo "Apply cancelled. No settings were changed." | tee "$REPORT"
  exit 0
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required." | tee "$REPORT"
  exit 1
fi
python3 "$SCRIPT_DIR/bionic_model_tuner_macos.py" --apply --confirm APPLY "$@" 2>&1 | tee "$REPORT"
exit "${PIPESTATUS[0]}"
