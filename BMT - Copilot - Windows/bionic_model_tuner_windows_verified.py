#!/usr/bin/env python3
"""Windows tuner wrapper: report config targets, ensure lms is available, unload locals on APPLY."""
import importlib.util
import json
import re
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
_service_ready = set()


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


def estimate(lms, model, context, ratio):
    """Try cache-backed model keys before filenames; validate target case-insensitively."""
    ensure_lms_service(lms)
    candidates = model.get("estimatorPaths") or [model["path"]]
    selected = [model.get("selectedVariant"), model.get("path")]
    selected_folded = {value.casefold() for value in selected if isinstance(value, str)}

    # Bionic's model key (publisher/name, optionally with a quantization suffix)
    # is resolvable by `lms load`; a nested GGUF filename often is not. Try the
    # cache's canonical identifiers first, retaining filename aliases as fallback.
    candidates = sorted(
        dict.fromkeys(value for value in candidates
                      if isinstance(value, str) and value and ":" not in value),
        key=lambda value: (
            0 if value.casefold() in selected_folded else
            1 if not value.lower().endswith(".gguf") else 2,
            candidates.index(value) if value in candidates else 0,
        ),
    )
    accepted = {value.casefold() for value in
                (model.get("acceptedModelNames") or candidates)
                if isinstance(value, str)}
    # The canonical cache identity and its unquantized base are always valid
    # expected forms, even when older cache rows omit them from alias metadata.
    for value in selected:
        if isinstance(value, str) and value:
            accepted.add(value.casefold())
            accepted.add(value.split("@", 1)[0].casefold())

    errors = []
    for candidate in candidates:
        result = tuner.run([str(lms), "load", "--estimate-only", "--local", candidate, "-y",
                            "--context-length", str(context), "--gpu", str(ratio)], timeout=25)
        output = result.stdout + result.stderr
        if result.returncode:
            detail = " ".join(output.split())[:220]
            errors.append(f"{candidate}: {detail}")
            if re.search(r"model not found|no model found|could not find|unable to find", output, re.I):
                continue
            return None, f"estimate-only failed for local cache alias {candidate}: {detail}"

        identity = re.search(r"^Model:\s*(.+?)\s*$", output, re.I | re.M)
        if not identity:
            errors.append(f"{candidate}: estimator omitted model identity")
            continue
        reported = identity.group(1).strip()
        if reported.casefold() not in accepted:
            errors.append(f"{candidate}: resolved to unexpected model {reported!r}")
            continue

        context_match = re.search(r"^Context Length:\s*([\d,]+)\s*$", output, re.I | re.M)
        if not context_match or int(context_match.group(1).replace(",", "")) != context:
            return None, "estimator context did not match request"
        factors = {"b": 1, "byte": 1, "bytes": 1, "kb": 1e3, "kib": 1024,
                   "mb": 1e6, "mib": 1024**2, "gb": 1e9, "gib": tuner.GIB,
                   "tb": 1e12, "tib": 1024**4}
        pattern = r"Estimated (Total Memory|GPU Memory):\s*([\d.,]+)\s*(bytes?|[KMGT]i?B)\b"
        values = {}
        for label, amount, unit in re.findall(pattern, output, re.I):
            values[label.lower()] = float(amount.replace(",", "")) * factors[unit.lower()] / tuner.GIB
        if "total memory" not in values or "gpu memory" not in values:
            return None, "total/GPU memory estimate missing"
        total, gpu = values["total memory"], values["gpu memory"]
        if total <= 0 or gpu < 0 or gpu > total:
            return None, "invalid memory estimate"
        return (total, gpu), None

    detail = errors[-1] if errors else "no safe local cache aliases available"
    return None, "no verified local cache model key matched; " + detail


def loaded_local(lms):
    """Unload only local instances by a verified CLI key, then confirm none remain."""
    ensure_lms_service(lms)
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
tuner.estimate = estimate

if __name__ == "__main__":
    try:
        tuner.main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=tuner.sys.stderr)
        tuner.sys.exit(1)
