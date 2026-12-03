#!/usr/bin/env python3
"""Windows tuner wrapper: report exact per-model config paths and verify APPLY writes.

This wrapper deliberately does not start, stop, or unload models. Before SCAN and
APPLY, manually eject local models in Bionic so memory measurements are not
skewed. Keep Bionic running so its local lms service remains available.
"""
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE / "bionic_model_tuner_windows.py"
SPEC = importlib.util.spec_from_file_location("bionic_model_tuner_windows_core", CORE)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"Cannot load Windows tuner core: {CORE}")
tuner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tuner)

_original_safe_config_path = tuner.safe_config_path
_original_atomic_write = tuner.atomic_write


def _managed_values(data):
    fields = ((data.get("load") or {}).get("fields") or []) if isinstance(data, dict) else []
    values = {}
    for key in (tuner.CONTEXT_KEY, tuner.AUTOFIT_KEY, tuner.OFFLOAD_KEY):
        matches = [item.get("value") for item in fields
                   if isinstance(item, dict) and item.get("key") == key]
        values[key] = matches[0] if matches else "<missing>"
    return values


def safe_config_path(config_root, model_path):
    target = _original_safe_config_path(config_root, model_path)
    try:
        data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
        values = _managed_values(data) if data is not None else "<config file missing>"
    except (OSError, json.JSONDecodeError) as exc:
        values = f"<unreadable: {type(exc).__name__}>"
    print(f"CONFIG path={target} exists={target.is_file()} current={json.dumps(values, ensure_ascii=False)}")
    return target


def atomic_write(target, data):
    backup = _original_atomic_write(target, data)
    verified = json.loads(target.read_text(encoding="utf-8"))
    values = _managed_values(verified)
    if values != _managed_values(data):
        raise RuntimeError(f"Written config values did not verify at {target}")
    print(f"APPLY verified_path={target} values={json.dumps(values, ensure_ascii=False)}")
    return backup


tuner.safe_config_path = safe_config_path
tuner.atomic_write = atomic_write

if __name__ == "__main__":
    try:
        tuner.main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=tuner.sys.stderr)
        tuner.sys.exit(1)
