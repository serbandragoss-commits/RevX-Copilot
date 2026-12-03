#!/usr/bin/env python3
"""Windows tuner wrapper: report config targets and unload locals only on APPLY."""
import importlib.util
import json
import os
import re
import subprocess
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
_original_discover_gguf = tuner.discover_gguf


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


def _running_bionic_install_dirs():
    """Find the actual running Bionic install location instead of assuming C:."""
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
        return [Path(value).resolve().parent for value in paths
                if isinstance(value, str) and value]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return []


def _model_search_roots(existing):
    """Discover likely model stores from env, user data, and the running app tree."""
    home = Path.home()
    candidates = [Path(value).expanduser() for value in (
        os.environ.get("BIONIC_MODELS_DIR", ""),
        os.environ.get("LMSTUDIO_MODELS_DIR", ""),
    ) if value]
    data_roots = [Path(os.environ.get("BIONIC_LMSTUDIO_HOME", home / ".lmstudio")).expanduser()]
    configured_home = os.environ.get("LMSTUDIO_HOME")
    if configured_home:
        data_roots.append(Path(configured_home).expanduser())
    candidates.extend(root / "models" for root in data_roots)
    candidates.append(home / ".cache/lm-studio/models")

    # The Bionic app can be installed on any fixed drive. Check conventional
    # model-store locations beside it, then discover nested dirs named models
    # within its own bounded install tree.
    for install_dir in _running_bionic_install_dirs():
        candidates.extend((install_dir / "models", install_dir / "resources/models"))
        visited = 0
        for current, dirs, _files in os.walk(install_dir, onerror=lambda _error: None):
            current_path = Path(current)
            try:
                depth = len(current_path.relative_to(install_dir).parts)
            except ValueError:
                dirs[:] = []
                continue
            dirs[:] = [name for name in dirs if name.lower() not in {
                "locales", "crashpad", "gpu_cache", "code cache", "cache", "logs"
            }]
            if depth >= 6:
                dirs[:] = []
            visited += 1
            if visited > 5000:
                break
            candidates.extend(current_path / name for name in dirs if name.casefold() == "models")

    result, seen = [], set()
    for path in [*existing, *candidates]:
        try:
            # Cache paths arrive as strings; normalize every candidate before
            # using pathlib methods so cache-backed discovery works as well.
            resolved = Path(path).expanduser().resolve(strict=True)
            if resolved.is_dir() and str(resolved).casefold() not in seen:
                seen.add(str(resolved).casefold())
                result.append(resolved)
        except (OSError, ValueError, TypeError):
            continue
    return result


def discover_gguf(roots):
    """Scan cache paths plus discovered app/model roots; unmatched files stay report-only."""
    return _original_discover_gguf(_model_search_roots(roots))


def estimate(lms, model, context, ratio):
    """Try cache-backed local keys directly; no daemon startup or --exact flag."""
    candidates = model.get("estimatorPaths") or [model["path"]]
    selected = [model.get("selectedVariant"), model.get("path")]
    selected_folded = {value.casefold() for value in selected if isinstance(value, str)}
    candidates = list(dict.fromkeys(
        value for value in candidates
        if isinstance(value, str) and value and ":" not in value
    ))
    candidates.sort(key=lambda value: (
        0 if value.casefold() in selected_folded else
        1 if not value.lower().endswith(".gguf") else 2
    ))
    accepted = {value.casefold() for value in
                (model.get("acceptedModelNames") or candidates)
                if isinstance(value, str)}
    for value in selected:
        if isinstance(value, str) and value:
            accepted.add(value.casefold())
            accepted.add(value.split("@", 1)[0].casefold())

    errors = []
    for candidate in candidates:
        command = [str(lms), "load", "--estimate-only", "--local", candidate, "-y",
                   "--context-length", str(context), "--gpu", str(ratio)]
        result = tuner.run(command, timeout=25)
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
    """Unload only local instances on APPLY, based on the CLI's live inventory."""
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
        result = tuner.run([str(lms), "unload", model_key], timeout=45)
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
tuner.discover_gguf = discover_gguf

if __name__ == "__main__":
    try:
        tuner.main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=tuner.sys.stderr)
        tuner.sys.exit(1)
