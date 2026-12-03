#!/usr/bin/env python3
"""Windows tuner wrapper: discover Bionic's CLI and unload only verified local models."""
import importlib.util
import json
import os
import shutil
import subprocess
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
_original_scan_cache = tuner.scan_cache
_original_memory_status = tuner.memory_status
_original_estimate = tuner.estimate
_local_models = []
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
    if values != _managed_values(data):
        raise RuntimeError(f"Written config values did not verify at {target}")
    print(f"APPLY verified_path={target} values={json.dumps(values, ensure_ascii=False)}")
    return backup


def _running_bionic_paths():
    """Ask Windows for the executable path of the running Bionic process."""
    if os.name != "nt":
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$p=Get-CimInstance Win32_Process | Where-Object { $_.Name -ieq 'Bionic.exe' }; "
        "@($p | ForEach-Object { $_.ExecutablePath } | Where-Object { $_ }) | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                text=True, capture_output=True, timeout=12, check=False)
        if result.returncode:
            return []
        paths = json.loads(result.stdout or "[]")
        if isinstance(paths, str):
            paths = [paths]
        return [Path(path) for path in paths if isinstance(path, str) and path]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return []


def _discover_bundled_lms(executable):
    """Search only Bionic's own install tree, bounded by depth and directory count."""
    install_root = executable.parent
    candidates = [
        install_root / "resources/app/.webpack/bin/lms.exe",
        install_root / "resources/app/.webpack/main/lms.exe",
        install_root / "resources/app.asar.unpacked/lms.exe",
        install_root / "bin/lms.exe",
    ]
    max_depth = 7
    visited = 0
    for current, dirs, files in os.walk(install_root, onerror=lambda _error: None):
        current_path = Path(current)
        try:
            depth = len(current_path.relative_to(install_root).parts)
        except ValueError:
            dirs[:] = []
            continue
        dirs[:] = [name for name in dirs if name.lower() not in {
            "locales", "crashpad", "gpu_cache", "code cache", "cache", "logs"
        }]
        if depth >= max_depth:
            dirs[:] = []
        visited += 1
        if visited > 6000:
            break
        if "lms.exe" in {name.casefold() for name in files}:
            candidates.append(current_path / next(name for name in files if name.casefold() == "lms.exe"))
    return candidates


def _lms_candidates(home):
    candidates = []
    configured = os.environ.get("BIONIC_LMS_PATH")
    if configured:
        candidates.append(Path(configured).expanduser())

    # Prefer the CLI shipped with the running Bionic installation over a global
    # LM Studio CLI, which may not know about the Bionic process/session.
    for executable in _running_bionic_paths():
        candidates.extend(_discover_bundled_lms(executable))

    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    for base in (local / "Programs/Bionic", local / "Programs/LM Studio",
                 program_files / "Bionic", program_files / "LM Studio"):
        candidates.extend(_discover_bundled_lms(base / "Bionic.exe") if (base / "Bionic.exe").is_file()
                          else [base / suffix for suffix in (
                              "resources/app/.webpack/bin/lms.exe",
                              "resources/app/.webpack/main/lms.exe", "bin/lms.exe")])
    found = shutil.which("lms")
    if found:
        candidates.append(Path(found))
    candidates.extend((home / ".lmstudio/bin/lms.exe", home / ".cache/lm-studio/bin/lms.exe"))

    unique = []
    seen = set()
    for path in candidates:
        key = str(path).casefold()
        if key not in seen and path.is_file():
            seen.add(key)
            unique.append(path)
    return unique


def _inventory(lms):
    result = tuner.run([str(lms), "ps", "--json"], timeout=15)
    if result.returncode:
        detail = " ".join((result.stderr or result.stdout).split())[:280]
        return None, detail or f"lms ps exited {result.returncode}"
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, "lms ps --json returned invalid JSON"
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return None, "lms ps --json returned an unrecognized inventory schema"
    return rows, None


def lms_path(home):
    """Find a CLI that returns the live inventory from this Bionic installation."""
    global _ACTIVE_LMS
    candidates = _lms_candidates(home)
    if not candidates:
        raise RuntimeError("No lms.exe found. Keep Bionic open or set BIONIC_LMS_PATH to its bundled CLI.")
    errors = []
    for candidate in candidates:
        _rows, error = _inventory(candidate)
        if not error:
            _ACTIVE_LMS = str(candidate)
            print(f"LMS CLI connected: {candidate}")
            return _ACTIVE_LMS
        errors.append(f"{candidate}: {error}")
    raise RuntimeError(
        "Found lms.exe candidate(s), but none can read the running Bionic inventory. "
        "No model was unloaded. Keep Bionic open and set BIONIC_LMS_PATH to the exact "
        "CLI that produced the working `lms ps --json` output. Tried: " + " | ".join(errors[:6])
    )


def scan_cache(root):
    global _local_models
    _local_models, skipped = _original_scan_cache(root)
    return _local_models, skipped


def _local_aliases():
    aliases = set()
    for model in _local_models:
        for value in (model.get("acceptedModelNames") or []) + (model.get("estimatorPaths") or []):
            if isinstance(value, str) and value.strip():
                aliases.add(value.strip().casefold())
        for value in (model.get("variantKey"), model.get("path")):
            if isinstance(value, str) and value.strip():
                aliases.add(value.strip().casefold())
    return aliases


def _local_rows(rows):
    """Only match explicit deviceIdentifier=null rows to verified local cache identities."""
    aliases = _local_aliases()
    matched = []
    for row in rows:
        # Fail closed: entries without an explicit local-device marker are not targets.
        if row.get("deviceIdentifier", "__unknown_device__") is not None:
            continue
        identities = [row.get(key) for key in ("modelKey", "identifier", "key", "modelIdentifier", "path")]
        if any(isinstance(value, str) and value.strip().casefold() in aliases for value in identities):
            matched.append(row)
    return matched


def unload_local_models(lms, reason):
    rows, error = _inventory(lms)
    if error:
        raise RuntimeError(f"Cannot inspect loaded models before {reason}: {error}")
    local = _local_rows(rows)
    if not local:
        print(f"UNLOAD ({reason}): no loaded instances matched verified local Bionic cache identities")
        return 0

    unloaded = set()
    for row in local:
        model_key = next((row.get(key) for key in ("modelKey", "identifier", "key", "modelIdentifier")
                          if isinstance(row.get(key), str) and row[key].strip()), None)
        if not model_key:
            raise RuntimeError(
                "A loaded row matches a local Bionic cache model but has no unload key; "
                f"refusing to guess. Row keys: {sorted(row)}"
            )
        if model_key in unloaded:
            continue
        result = tuner.run([str(lms), "unload", model_key], timeout=60)
        output = (result.stdout + result.stderr).strip()
        if result.returncode:
            raise RuntimeError(f"lms unload failed for verified local model {model_key!r}: {output[:300]}")
        print(f"UNLOAD ({reason}) local_model={model_key!r}: {(' '.join(output.split())[:220] or 'command succeeded')}")
        unloaded.add(model_key)

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        remaining_rows, error = _inventory(lms)
        if error:
            raise RuntimeError(f"Cannot verify unload after {reason}: {error}")
        if not _local_rows(remaining_rows):
            print(f"UNLOAD verified ({reason}): {len(unloaded)} local model(s) unloaded; remote/unknown instances untouched")
            return len(unloaded)
        time.sleep(1)
    raise RuntimeError(f"Local model(s) remain loaded after unload during {reason}; refusing to continue")


def memory_status():
    """Unload local cached models before measuring SCAN memory headroom."""
    if _ACTIVE_LMS and _local_models:
        unload_local_models(_ACTIVE_LMS, "SCAN preflight")
    return _original_memory_status()


def estimate(lms, model, context, ratio):
    return _original_estimate(lms, model, context, ratio)


def loaded_local(lms):
    """APPLY hook: unload verified local cache models before planning/writes."""
    if _local_models:
        unload_local_models(lms, "APPLY preflight")
    return []


def main():
    tuner.lms_path = lms_path
    tuner.scan_cache = scan_cache
    tuner.safe_config_path = safe_config_path
    tuner.atomic_write = atomic_write
    tuner.memory_status = memory_status
    tuner.estimate = estimate
    tuner.loaded_local = loaded_local
    tuner.main()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=tuner.sys.stderr)
        tuner.sys.exit(1)
