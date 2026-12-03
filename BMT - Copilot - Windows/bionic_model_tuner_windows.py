#!/usr/bin/env python3
"""Windows host-only Bionic tuner. Scan is read-only; APPLY is fail-closed."""
import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

GIB = 1024 ** 3
MIN_CONTEXT = 4096
CONTEXT_KEY = "llm.load.contextLength"
OFFLOAD_KEY = "llm.load.llama.acceleration.offloadRatio"
AUTOFIT_KEY = "llm.load.llama.autoFit"
RAM_RESERVE_GIB = 5.0
SKIP_DIRS = {"windows", "$recycle.bin", "system volume information", "programdata", "cache", "logs", "locales", "crashpad", "gpu_cache", "code cache"}


def run(command, timeout=30):
    return subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)


def fixed_volume_roots():
    if os.name != "nt":
        return []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [f"{chr(65+i)}:\\" for i in range(26)
            if mask & (1 << i) and ctypes.windll.kernel32.GetDriveTypeW(f"{chr(65+i)}:\\") == 3]


def is_fixed_directory(value):
    try:
        path = Path(value).expanduser().resolve(strict=True)
        return path.is_dir() and bool(path.drive) and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def installation_dirs():
    """Find app locations from running process and Windows uninstall registry; no C: assumption."""
    if os.name != "nt":
        return []
    ps = r"""
$ErrorActionPreference='SilentlyContinue'
$p=@()
$p += Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(Bionic|LM Studio)(\.exe)?$' } | ForEach-Object { $_.ExecutablePath }
$k=@('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')
$p += Get-ItemProperty $k | Where-Object { $_.DisplayName -match 'Bionic|LM Studio' } | ForEach-Object { if ($_.InstallLocation) {$_.InstallLocation} elseif ($_.DisplayIcon) {$_.DisplayIcon -replace ',\d+$',''} }
@($p | Where-Object {$_} | Select-Object -Unique) | ConvertTo-Json -Compress
"""
    try:
        result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 15)
        if result.returncode:
            return []
        values = json.loads(result.stdout or "[]")
        if isinstance(values, str):
            values = [values]
        found, seen = [], set()
        for value in values:
            if not isinstance(value, str):
                continue
            path = Path(value.strip('"')).expanduser()
            if path.suffix.lower() == ".exe":
                path = path.parent
            if path.is_dir():
                path = path.resolve()
                if str(path).casefold() not in seen:
                    seen.add(str(path).casefold())
                    found.append(path)
        return found
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return []


def lms_path(home):
    choices = []
    configured = os.environ.get("BIONIC_LMS_PATH")
    if configured:
        choices.append(Path(configured).expanduser())
    found = shutil.which("lms")
    if found:
        choices.append(Path(found))
    choices.extend((home / ".lmstudio/bin/lms.exe", home / ".cache/lm-studio/bin/lms.exe"))
    for install in installation_dirs():
        choices.extend((install / "lms.exe", install / "bin/lms.exe", install / "resources/app/bin/lms.exe"))
        # Bounded lookup catches package layouts where lms.exe is nested.
        visited = 0
        for current, dirs, files in os.walk(install, onerror=lambda _e: None):
            base = Path(current)
            try:
                depth = len(base.relative_to(install).parts)
            except ValueError:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP_DIRS]
            if depth >= 5:
                dirs[:] = []
            visited += 1
            if visited > 2500:
                break
            if "lms.exe" in {f.casefold() for f in files}:
                choices.append(base / "lms.exe")
    for path in choices:
        try:
            if path.is_file():
                return str(path.resolve())
        except OSError:
            continue
    return None


def scan_cache(root):
    cache = root / "apps/bionic/.internal/model-index-cache.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read Bionic model index ({type(exc).__name__}): {cache}") from exc
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Unrecognized Bionic model-index schema")
    models, skipped, seen_config = [], [], set()
    for row in rows:
        if not isinstance(row, dict) or "deviceIdentifier" not in row:
            skipped.append("unknown device scope")
            continue
        # Do not inspect remote row fields after device-scope classification.
        if row["deviceIdentifier"] is not None:
            continue
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory, identifier, context = row.get("concreteModelDirAbsolutePath"), row.get("defaultIdentifier"), row.get("contextLength")
        if not isinstance(directory, str) or not isinstance(identifier, str) or type(context) is not int or context < MIN_CONTEXT:
            skipped.append("local GGUF row missing directory, identifier, or valid context")
            continue
        if not is_fixed_directory(directory):
            skipped.append("local GGUF directory missing or not on a fixed drive")
            continue
        model_path = identifier.split("@", 1)[0]
        rel = Path(model_path)
        if not model_path or rel.is_absolute() or ".." in rel.parts or ":" in model_path:
            skipped.append("unsafe local GGUF identifier")
            continue
        config_key = Path(model_path.replace("\\", "/")).as_posix().casefold()
        if config_key in seen_config:
            skipped.append(f"duplicate config target skipped: {model_path}")
            continue
        seen_config.add(config_key)
        aliases = []
        for key in ("path", "indexedModelIdentifier", "originalIndexedModelIdentifier", "cacheIndexedModelIdentifier",
                    "cacheOriginalIndexedModelIdentifier", "cacheConcreteModelIndexedModelIdentifier", "defaultIdentifier"):
            value = row.get(key)
            if isinstance(value, str) and value and ":" not in value:
                for candidate in (value, value.split("@", 1)[0]):
                    if candidate and candidate not in aliases:
                        aliases.append(candidate)
        for candidate in (identifier, model_path):
            if candidate not in aliases:
                aliases.append(candidate)
        models.append({"path": model_path, "variantKey": identifier, "maxContextLength": context,
                       "diskPath": str(Path(directory).resolve()), "selectedVariant": identifier,
                       "estimatorPaths": aliases, "acceptedModelNames": list(dict.fromkeys(aliases + [identifier, model_path]))})
    return models, skipped


def _candidate_values(value, key=""):
    """Extract only plausible model-directory settings from app JSON, never arbitrary strings."""
    found = []
    if isinstance(value, dict):
        for child_key, child in value.items():
            normalized = re.sub(r"[^a-z]", "", str(child_key).casefold())
            looks_like_setting = "model" in normalized and any(token in normalized for token in ("dir", "path", "location", "storage", "root"))
            if looks_like_setting:
                if isinstance(child, str):
                    found.append(child)
                elif isinstance(child, list):
                    found.extend(x for x in child if isinstance(x, str))
            found.extend(_candidate_values(child, str(child_key)))
    elif isinstance(value, list):
        for child in value:
            found.extend(_candidate_values(child, key))
    return found


def configured_model_roots(root, installs):
    """Read explicit model-directory settings from small settings/config JSON files."""
    search_dirs = [root, root / "apps/bionic/.internal"]
    search_dirs.extend(installs)
    files, seen = [], set()
    for base in search_dirs:
        if not base.is_dir():
            continue
        visited = 0
        for current, dirs, names in os.walk(base, onerror=lambda _e: None):
            folder = Path(current)
            try:
                depth = len(folder.relative_to(base).parts)
            except ValueError:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP_DIRS]
            if depth >= 4:
                dirs[:] = []
            visited += 1
            if visited > 1200:
                break
            for name in names:
                low = name.casefold()
                if low.endswith(".json") and any(token in low for token in ("setting", "config", "preference")):
                    path = folder / name
                    try:
                        if path.stat().st_size <= 2 * 1024 * 1024 and str(path).casefold() not in seen:
                            seen.add(str(path).casefold())
                            files.append(path)
                    except OSError:
                        pass
    values = []
    for path in files:
        try:
            values.extend(_candidate_values(json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError):
            continue
    return values


def model_search_roots(extra, root):
    installs = installation_dirs()
    candidates = [Path(p).expanduser() for p in extra]
    candidates.extend(Path(os.environ[name]).expanduser() for name in ("BIONIC_MODELS_DIR", "LMSTUDIO_MODELS_DIR") if os.environ.get(name))
    candidates.extend((root / "models", Path.home() / ".cache/lm-studio/models"))
    for name in ("LMSTUDIO_HOME", "BIONIC_LMSTUDIO_HOME"):
        if os.environ.get(name):
            candidates.append(Path(os.environ[name]).expanduser() / "models")
    candidates.extend(Path(value).expanduser() for value in configured_model_roots(root, installs))
    for install in installs:
        candidates.extend((install / "models", install / "resources/models"))
        visited = 0
        for current, dirs, _files in os.walk(install, onerror=lambda _e: None):
            base = Path(current)
            try:
                depth = len(base.relative_to(install).parts)
            except ValueError:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP_DIRS]
            if depth >= 5:
                dirs[:] = []
            visited += 1
            if visited > 2500:
                break
            candidates.extend(base / d for d in dirs if d.casefold() == "models")
    result, seen = [], set()
    for candidate in candidates:
        try:
            path = Path(candidate).expanduser().resolve(strict=True)
            key = str(path).casefold()
            if path.is_dir() and key not in seen and is_fixed_directory(path):
                seen.add(key)
                result.append(path)
        except (OSError, ValueError, TypeError):
            continue
    return result


def discover_gguf(extra, root):
    files, skipped = set(), []
    roots = model_search_roots(extra, root)
    for base in roots:
        for current, dirs, names in os.walk(base, onerror=lambda _e: None):
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP_DIRS]
            for name in names:
                if name.casefold().endswith(".gguf"):
                    try:
                        files.add(str((Path(current) / name).resolve()))
                    except OSError:
                        continue
    for item in extra:
        if not is_fixed_directory(item):
            skipped.append(f"ignored missing, non-fixed, or unreadable scan root: {item}")
    return sorted(files), skipped, [str(p) for p in roots]


def memory_status():
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("totalPhys", ctypes.c_ulonglong),
                    ("availPhys", ctypes.c_ulonglong), ("totalPageFile", ctypes.c_ulonglong), ("availPageFile", ctypes.c_ulonglong),
                    ("totalVirtual", ctypes.c_ulonglong), ("availVirtual", ctypes.c_ulonglong), ("availExtendedVirtual", ctypes.c_ulonglong)]
    status = Status(); status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise RuntimeError("Windows could not report physical memory")
    return status.totalPhys / GIB, status.availPhys / GIB


def hardware():
    script = ("$cpu=(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name); "
              "$gpus=@(Get-CimInstance Win32_VideoController | ForEach-Object {$_.Name}); "
              "@{cpu=$cpu;gpus=$gpus} | ConvertTo-Json -Compress")
    result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], 20)
    if result.returncode:
        return "unknown", []
    try:
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            return "unknown", []
        names = value.get("gpus") or []
        if isinstance(names, str):
            names = [names]
        return value.get("cpu") or "unknown", [str(x) for x in names if x]
    except (json.JSONDecodeError, TypeError):
        return "unknown", []


def nvidia_budget():
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    result = run([exe, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"], 10)
    if result.returncode:
        return None
    try:
        rows = []
        for line in result.stdout.splitlines():
            name, total, free = [x.strip() for x in line.split(",")]
            total, free = int(total) / 1024, int(free) / 1024
            if total <= 0 or free < 0 or free > total:
                return None
            rows.append({"name": name, "budget": min(free * .85, total - 1.0)})
        return rows[0] if len(rows) == 1 else None
    except (ValueError, TypeError):
        return None


def integrated_only(names):
    if any(re.search(r"nvidia|geforce|quadro|rtx|gtx", name, re.I) for name in names):
        return False
    return any(re.search(r"intel|arc|uhd|iris|radeon graphics|amd radeon", name, re.I) for name in names)


def loaded_local(lms):
    result = run([lms, "ps", "--json"], 15)
    if result.returncode:
        raise RuntimeError("Cannot verify loaded-model inventory; refusing APPLY")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Loaded-model inventory is invalid; refusing APPLY") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Loaded-model inventory schema unknown; refusing APPLY")
    local = []
    for row in rows:
        if "deviceIdentifier" not in row:
            raise RuntimeError("Loaded-model device scope unknown; refusing APPLY")
        if row["deviceIdentifier"] is None:
            local.append(row)
    return local


def estimate(lms, model, context, ratio):
    candidates = list(dict.fromkeys(x for x in model["estimatorPaths"] if isinstance(x, str) and x and ":" not in x))
    selected = model["selectedVariant"]
    candidates.sort(key=lambda x: (0 if x.casefold() == selected.casefold() else 1 if not x.lower().endswith(".gguf") else 2))
    accepted = {x.casefold() for x in model["acceptedModelNames"]}
    errors = []
    for candidate in candidates:
        result = run([lms, "load", "--estimate-only", "--local", candidate, "-y", "--context-length", str(context), "--gpu", str(ratio)], 30)
        output = result.stdout + result.stderr
        if result.returncode:
            detail = " ".join(output.split())[:220]
            if re.search(r"model not found|no model found", output, re.I):
                errors.append(f"{candidate}: {detail}")
                continue
            if re.search(r"no running LM Studio or Bionic app|failed to start or connect", output, re.I):
                return None, "LOCAL_SERVICE_UNAVAILABLE: estimate-only cannot connect to a local Bionic/LM Studio service. Open Bionic on this machine and rerun SCAN; lms ps alone does not verify the estimator service. " + detail
            return None, f"estimate-only failed for {candidate}: {detail}"
        identity = re.search(r"^Model:\s*(.+?)\s*$", output, re.I | re.M)
        if not identity:
            errors.append(f"{candidate}: estimator omitted model identity")
            continue
        if identity.group(1).strip().casefold() not in accepted:
            errors.append(f"{candidate}: unexpected model identity {identity.group(1).strip()!r}")
            continue
        match = re.search(r"^Context Length:\s*([\d,]+)\s*$", output, re.I | re.M)
        if not match or int(match.group(1).replace(",", "")) != context:
            return None, "estimator context did not match request"
        factors = {"b": 1, "byte": 1, "bytes": 1, "kb": 1e3, "kib": 1024, "mb": 1e6, "mib": 1024**2,
                   "gb": 1e9, "gib": GIB, "tb": 1e12, "tib": 1024**4}
        values = {}
        for label, amount, unit in re.findall(r"Estimated (Total Memory|GPU Memory):\s*([\d.,]+)\s*(bytes?|[KMGT]i?B)\b", output, re.I):
            values[label.lower()] = float(amount.replace(",", "")) * factors[unit.lower()] / GIB
        if "total memory" not in values or "gpu memory" not in values:
            return None, "total/GPU memory estimate missing"
        total, gpu = values["total memory"], values["gpu memory"]
        if total <= 0 or gpu < 0 or gpu > total:
            return None, "invalid memory estimate"
        return (total, gpu), None
    return None, "no verified local alias matched; " + (errors[-1] if errors else "no safe aliases")


def safe_config(config_root, model_path):
    relative = Path(model_path)
    if relative.is_absolute() or ".." in relative.parts or ":" in model_path:
        raise ValueError("unsafe model config path")
    root = config_root.resolve()
    target = (config_root / (model_path + ".json")).resolve()
    if not target.is_relative_to(root):
        raise ValueError("config path escapes Bionic config directory")
    return target


def upsert(fields, key, value):
    matches = [i for i, item in enumerate(fields) if isinstance(item, dict) and item.get("key") == key]
    if not matches:
        fields.append({"key": key, "value": value})
    else:
        fields[matches[0]]["value"] = value
        for index in reversed(matches[1:]):
            del fields[index]


def atomic_write(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".bak") if target.exists() else None
    if backup:
        shutil.copy2(target, backup)
    temp = target.with_name(target.name + f".{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if json.loads(temp.read_text(encoding="utf-8")) != data:
            raise RuntimeError("temporary config verification failed")
        os.replace(temp, target)
        if json.loads(target.read_text(encoding="utf-8")) != data:
            raise RuntimeError("written config verification failed")
    except Exception:
        temp.unlink(missing_ok=True)
        if backup:
            shutil.copy2(backup, target)
        elif target.exists():
            target.unlink()
        raise
    return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", default="")
    parser.add_argument("--profile", choices=("windows", "claw8"), default="windows")
    parser.add_argument("--bionic-root")
    parser.add_argument("--scan-root", action="append", default=[])
    parser.add_argument("--gpu-ratio", type=float, default=.2)
    args = parser.parse_args()
    if os.name != "nt":
        raise RuntimeError("Windows-only tuner")
    if args.apply and args.confirm != "APPLY":
        raise RuntimeError("APPLY requires --confirm APPLY")
    if not 0 <= args.gpu_ratio <= 1:
        parser.error("--gpu-ratio must be 0..1")
    home = Path.home()
    root = Path(args.bionic_root or os.environ.get("BIONIC_LMSTUDIO_HOME") or home / ".lmstudio").expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise RuntimeError("Bionic data root missing; set --bionic-root or BIONIC_LMSTUDIO_HOME")
    lms = lms_path(home)
    if not lms:
        raise RuntimeError("lms.exe not found; set BIONIC_LMS_PATH")

    models, skipped = scan_cache(root)
    discovered, discovery_skipped, model_roots = discover_gguf(args.scan_root + [m["diskPath"] for m in models], root)
    model_dirs = [Path(m["diskPath"]).resolve() for m in models]
    unmatched = [p for p in discovered if not any(Path(p).resolve().is_relative_to(d) for d in model_dirs)]
    physical, available = memory_status()
    gpu = nvidia_budget()
    cpu, gpus = hardware()
    integrated = integrated_only(gpus)
    theoretical_host = max(0.0, physical - RAM_RESERVE_GIB)
    live_host = max(0.0, available - (3.0 if args.profile == "claw8" else 2.0))
    vram = None if integrated or gpu is None else gpu["budget"]
    if args.apply:
        if loaded_local(lms):
            raise RuntimeError("Unload local models manually before APPLY; tuner does not unload models")
        if not integrated and vram is None:
            raise RuntimeError("Dedicated GPU VRAM is unverified; refusing APPLY")
    host_budget = live_host if args.apply else theoretical_host
    report = {"computer": os.environ.get("COMPUTERNAME", "unknown"), "os": "Windows", "profile": args.profile,
              "cpu": cpu, "gpus": gpus, "physicalRamGiB": round(physical, 2), "availableRamGiB": round(available, 2),
              "ramReserveGiB": RAM_RESERVE_GIB, "theoreticalHostRamBudgetGiB": round(theoretical_host, 2),
              "liveSafeHostRamBudgetGiB": round(live_host, 2), "modelBudgetGiB": round(host_budget + (vram or 0), 2),
              "dedicatedVramBudgetGiB": round(vram, 2) if vram is not None else None, "integratedGpu": integrated,
              "fixedLocalDrives": fixed_volume_roots(), "modelSearchRoots": model_roots,
              "localCachedModelCount": len(models), "discoveredGgufFiles": len(discovered),
              "discoveredButNotMatchedToBionicLocalCache": len(unmatched), "unmatchedGgufExamples": unmatched[:50],
              "skippedRows": skipped + discovery_skipped, "inventoryScope": "host-only; explicit deviceIdentifier=null cache rows",
              "mode": "apply" if args.apply else "read-only scan"}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if unmatched:
        print("DISCOVERY ONLY: files without a verified local Bionic cache identity are not estimated or tuned.")

    config_root = root / "apps/bionic/.internal/user-concrete-model-default-config"
    plans, failures = [], []
    seen_targets = set()
    for model in models:
        try:
            target = safe_config(config_root, model["path"])
            key = str(target).casefold()
            if key in seen_targets:
                raise ValueError("duplicate normalized config target; refusing duplicate tuning")
            seen_targets.add(key)
            current = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"preset": "", "operation": {"fields": []}, "load": {"fields": []}}
            if not isinstance(current, dict) or not isinstance(current.get("load"), dict) or not isinstance(current["load"].get("fields"), list):
                raise ValueError("unrecognized per-model config schema")
            choices = sorted({min(model["maxContextLength"], c) for c in (model["maxContextLength"], 32768, 16384, 8192, MIN_CONTEXT) if c >= MIN_CONTEXT}, reverse=True)
            fit = None
            for context in choices:
                memory, error = estimate(lms, model, context, args.gpu_ratio)
                if error:
                    raise RuntimeError(error)
                total, gpu_est = memory
                fits = total <= host_budget if integrated or vram is None else gpu_est <= vram and total - gpu_est <= host_budget
                if fits:
                    fit = (context, total, gpu_est)
                    break
            if fit is None:
                raise RuntimeError("no tested context fits the selected memory budget")
            context, total, gpu_est = fit
            proposal = json.loads(json.dumps(current))
            fields = proposal["load"]["fields"]
            upsert(fields, CONTEXT_KEY, context)
            upsert(fields, AUTOFIT_KEY, False)
            upsert(fields, OFFLOAD_KEY, args.gpu_ratio)
            plans.append((model, target, current, proposal, context, total, gpu_est))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            failures.append((model["variantKey"], str(exc)))

    # APPLY is transactional at the planning level: never write a subset if any model estimate is unverified.
    for model, target, current, proposal, context, total, gpu_est in plans:
        print(f"{'CHANGE' if proposal != current else 'OK'} {model['variantKey']}: context={context}, total={total:.2f} GiB, GPU-estimate={gpu_est:.2f} GiB, disk={model['diskPath']}")
    for name, error in failures:
        print(f"UNVERIFIED SKIP {name}: {error}")
    if args.apply and failures:
        print("APPLY ABORTED: at least one model could not be fully verified; no config files were written.")
    elif args.apply:
        for model, target, current, proposal, _context, _total, _gpu_est in plans:
            if proposal != current:
                backup = atomic_write(target, proposal)
                print(f"APPLY verified={target}" + (f" backup={backup}" if backup else ""))
    print("No remote LM Link models were inspected, loaded, unloaded, or modified.")
    print("SCAN is read-only. APPLY uses current available RAM and writes nothing unless every planned model is verified.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
