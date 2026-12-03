#!/usr/bin/env python3
"""Windows tuner wrapper: report config targets, ensure lms is available, unload locals before scan/apply."""
import importlib.util
import json
import time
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
_original_loaded_local = tuner.loaded_local
_original_estimate = tuner.estimate
_original_memory_status = tuner.memory_status
_service_ready = set()
_ACTIVE_LMS = None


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
    expected = _managed_values(data)
    if values != expected:
        raise RuntimeError(f"Written config values did not verify at {target}")
    print(f"APPLY verified_path={target} values={json.dumps(values, ensure_ascii=False)}")
    return backup


def ensure_lms_service(lms):
    """Keep Bionic/LM Studio open; start the lms daemon only if CLI cannot reach it."""
    if lms in _service_ready:
        return

    def ps_inventory():
        result = tuner.run([lms, "ps", "--json"], timeout=15)
        if result.returncode:
            return None, " ".join((result.stderr or result.stdout).split())[:240]
        try:
            rows = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None, "lms ps --json returned invalid JSON"
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return None, "lms ps --json returned an unrecognized inventory"
        return rows, None

    _rows, error = ps_inventory()
    if error:
        start = tuner.run([lms, "daemon", "up"], timeout=20)
        start_detail = " ".join((start.stderr or start.stdout).split())[:240]
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            time.sleep(1)
            _rows, error = ps_inventory()
            if not error:
                _service_ready.add(lms)
                print("LMS SERVICE ready after daemon startup; Bionic UI was not closed")
                return
        raise RuntimeError(
            "Cannot reach the local LM Studio/Bionic service. Attempted 'lms daemon up' and "
            f"waited 25 seconds; daemon exit={start.returncode}, detail="
            f"{start_detail or error or 'no diagnostic output'}. Start/open Bionic manually and retry."
        )

    _service_ready.add(lms)


def unload_local_models(lms, reason):
    """Unload only local instances by a verified CLI key, then confirm none remain."""
    ensure_lms_service(lms)
    rows = _original_loaded_local(lms)
    if not rows:
        print(f"UNLOAD ({reason}): no local model instances loaded")
        return 0

    keys = ("identifier", "modelKey", "key", "modelIdentifier")
    unloaded = set()
    for row in rows:
        model_key = next((row.get(key) for key in keys
                          if isinstance(row.get(key), str) and row[key].strip()), None)
        if not model_key:
            raise RuntimeError(
                "A local model is loaded, but lms ps --json exposes no recognized unload key "
                f"({', '.join(keys)}); refusing to unload by guess. Row keys: {sorted(row)}"
            )
        if model_key in unloaded:
            continue
        result = tuner.run([lms, "unload", model_key], timeout=45)
        output = (result.stdout + result.stderr).strip()
        if result.returncode:
            raise RuntimeError(f"Could not unload local model {model_key!r}: {output[:300]}")
        print(f"UNLOAD ({reason}) local_model={model_key!r}: {(' '.join(output.split())[:220] or 'command succeeded')}")
        unloaded.add(model_key)

    remaining = _original_loaded_local(lms)
    if remaining:
        raise RuntimeError(f"Local models remain loaded after unload attempt ({len(remaining)}); refusing to continue")
    print(f"UNLOAD verified ({reason}): unloaded {len(unloaded)} local model instance(s); remote instances were not targeted")
    return len(unloaded)


def loaded_local(lms):
    """APPLY hook: force-unload local models before reading live budgets/writing configs."""
    unload_local_models(lms, "APPLY preflight")
    return []


def memory_status():
    """SCAN hook: free local model memory before collecting RAM for estimates."""
    if _ACTIVE_LMS:
        unload_local_models(_ACTIVE_LMS, "SCAN preflight")
    return _original_memory_status()


def estimate(lms, model, context, ratio):
    ensure_lms_service(lms)
    return _original_estimate(lms, model, context, ratio)


def main():
    global _ACTIVE_LMS
    _ACTIVE_LMS = tuner.lms_path(Path.home())
    tuner.main()


tuner.safe_config_path = safe_config_path
tuner.atomic_write = atomic_write
tuner.loaded_local = loaded_local
tuner.memory_status = memory_status
tuner.estimate = estimate

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=tuner.sys.stderr)
        tuner.sys.exit(1)
