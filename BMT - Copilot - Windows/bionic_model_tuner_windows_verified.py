#!/usr/bin/env python3
"""Windows tuner wrapper: report the exact config target and safely unload local models for APPLY."""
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
_original_loaded_local = tuner.loaded_local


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
    print(f"APPLY verified_path={target} values={json.dumps(_managed_values(verified), ensure_ascii=False)}")
    return backup


def loaded_local(lms):
    """Unload only local instances, by their CLI model key, then verify none remain."""
    rows = _original_loaded_local(lms)
    if not rows:
        print("UNLOAD: no local model instances loaded")
        return []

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
        print(f"UNLOAD local_model={model_key!r}: {(' '.join(output.split())[:220] or 'command succeeded')}")
        unloaded.add(model_key)

    remaining = _original_loaded_local(lms)
    if remaining:
        raise RuntimeError(f"Local models remain loaded after unload attempt ({len(remaining)}); refusing APPLY")
    print(f"UNLOAD verified: unloaded {len(unloaded)} local model instance(s); remote instances were not targeted")
    return []


tuner.safe_config_path = safe_config_path
tuner.atomic_write = atomic_write
tuner.loaded_local = loaded_local

if __name__ == "__main__":
    try:
        tuner.main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=tuner.sys.stderr)
        tuner.sys.exit(1)
