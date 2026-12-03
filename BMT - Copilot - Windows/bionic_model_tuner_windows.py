#!/usr/bin/env python3
"""Windows host-only Bionic model tuner. SCAN is read-only; APPLY is fail-closed."""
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
RAM_RESERVE_GIB = 5.0
CONTEXT_KEY = "llm.load.contextLength"
AUTOFIT_KEY = "llm.load.llama.autoFit"
OFFLOAD_KEY = "llm.load.llama.acceleration.offloadRatio"
IDENTITY_FIELDS = ("defaultIdentifier", "indexedModelIdentifier", "originalIndexedModelIdentifier",
                   "cacheIndexedModelIdentifier", "cacheOriginalIndexedModelIdentifier",
                   "cacheConcreteModelIndexedModelIdentifier")
SKIP_DIRS = {"windows", "$recycle.bin", "system volume information", "programdata", "cache", "logs", "locales", "crashpad", "gpu_cache", "code cache", "bundled-skills"}


def run(command, timeout=30, env=None):
    return subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False, env=env)


def lms_environment(root):
    """Point lms at Bionic's published local API info, not a possibly different LM Studio home.

    lms discovers its home using ~/.lmstudio-home-pointer. Bionic may publish its
    server metadata under ~/.lmstudio/apps/bionic/.internal while lms resolves its
    home to ~/.cache/lm-studio (or vice versa). Without this override, a running
    Bionic UI can be invisible to the CLI and it emits the misleading
    'No running LM Studio or Bionic app' message.
    """
    env = os.environ.copy()
    candidates = (
        root / "apps/bionic/.internal/http-server.json",
        root / ".internal/http-server.json",
    )
    info_file = next((path.resolve() for path in candidates if path.is_file()), None)
    if info_file:
        env["LMS_API_SERVER_INFO_PATH"] = str(info_file)
    else:
        # An inherited stale override disables lms's normal discovery/fallback.
        env.pop("LMS_API_SERVER_INFO_PATH", None)
    return env, str(info_file) if info_file else None


def windows_install_roots():
    """Find actual Bionic/LM Studio install directories from process and uninstall metadata."""
    if os.name != "nt":
        return []
    script = r"""
$ErrorActionPreference='SilentlyContinue'
$p=@()
$p += Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(Bionic|LM ?Studio)(\.exe)?$' } | ForEach-Object { $_.ExecutablePath }
$k=@('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')
$p += Get-ItemProperty $k | Where-Object { $_.DisplayName -match 'Bionic|LM Studio' } | ForEach-Object { if ($_.InstallLocation) {$_.InstallLocation} elseif ($_.DisplayIcon) {$_.DisplayIcon -replace ',\d+$',''} }
@($p | Where-Object {$_} | Select-Object -Unique) | ConvertTo-Json -Compress
"""
    try:
        result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], 15)
        if result.returncode:
            return []
        values = json.loads(result.stdout or "[]")
        if isinstance(values, str):
            values = [values]
        roots, seen = [], set()
        for value in values:
            if not isinstance(value, str) or not value.strip():
                continue
            path = Path(value.strip().strip('"')).expanduser()
            if path.suffix.casefold() == ".exe":
                path = path.parent
            try:
                path = path.resolve()
                key = str(path).casefold()
                if path.is_dir() and key not in seen:
                    roots.append(path)
                    seen.add(key)
            except OSError:
                continue
        return roots
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return []


def lms_paths(home):
    """Discover CLI candidates; actual app/API pairing is done via Bionic server-info override."""
    explicit = os.environ.get("BIONIC_LMS_PATH")
    choices, seen = [], set()

    def add(path):
        try:
            path = Path(path).expanduser()
            if path.is_file():
                resolved = path.resolve()
                key = str(resolved).casefold()
                if key not in seen:
                    choices.append(str(resolved))
                    seen.add(key)
        except (OSError, ValueError, TypeError):
            pass

    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise RuntimeError(f"BIONIC_LMS_PATH is not a file: {path}")
        add(path)

    for root in windows_install_roots():
        for direct in (root / "lms.exe", root / "bin/lms.exe", root / "resources/lms.exe",
                       root / "resources/app/bin/lms.exe"):
            add(direct)
        visited = 0
        for current, dirs, files in os.walk(root, onerror=lambda _error: None):
            base = Path(current)
            try:
                depth = len(base.relative_to(root).parts)
            except ValueError:
                dirs[:] = []
                continue
            dirs[:] = [name for name in dirs if name.casefold() not in SKIP_DIRS]
            if depth >= 7:
                dirs[:] = []
            visited += 1
            if visited > 5000:
                break
            for name in files:
                if name.casefold() == "lms.exe":
                    add(base / name)

    for path in (shutil.which("lms") or shutil.which("lms.exe"),
                 home / ".lmstudio/bin/lms.exe", home / ".cache/lm-studio/bin/lms.exe",
                 Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local")) / "Programs/LM Studio/lms.exe",
                 Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LM Studio/lms.exe"):
        if path:
            add(path)
    if not choices:
        raise RuntimeError("lms.exe not found. Set BIONIC_LMS_PATH to the CLI executable installed with Bionic/LM Studio.")
    return choices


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


def valid_model_key(value):
    if not isinstance(value, str) or not value.strip():
        return False
    value = value.strip()
    path = Path(value)
    return (not path.is_absolute() and ".." not in path.parts and ":" not in value
            and "\\" not in value and not value.casefold().endswith(".gguf"))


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
        if row["deviceIdentifier"] is not None:
            continue
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory, identifier, context = row.get("concreteModelDirAbsolutePath"), row.get("defaultIdentifier"), row.get("contextLength")
        if not isinstance(directory, str) or not valid_model_key(identifier) or type(context) is not int or context < MIN_CONTEXT:
            skipped.append("local GGUF row missing directory, valid identifier, or context")
            continue
        if not is_fixed_directory(directory):
            skipped.append("local GGUF directory missing or not on a fixed drive")
            continue
        model_path = identifier.split("@", 1)[0]
        if not valid_model_key(model_path):
            skipped.append("unsafe local model identifier")
            continue
        config_key = Path(model_path.replace("\\", "/")).as_posix().casefold()
        if config_key in seen_config:
            skipped.append(f"duplicate config target skipped: {model_path}")
            continue
        seen_config.add(config_key)
        aliases = []
        for field in IDENTITY_FIELDS:
            value = row.get(field)
            if valid_model_key(value):
                for candidate in (value.strip(), value.strip().split("@", 1)[0]):
                    if candidate and candidate not in aliases:
                        aliases.append(candidate)
        for candidate in (identifier, model_path):
            if candidate not in aliases:
                aliases.append(candidate)
        models.append({"path": model_path, "variantKey": identifier, "maxContextLength": context,
                       "diskPath": str(Path(directory).resolve()), "selectedVariant": identifier,
                       "estimatorPaths": aliases,
                       "acceptedModelNames": list(dict.fromkeys(aliases + [identifier, model_path]))})
    return models, skipped


def model_roots(extra, root, models):
    candidates = [Path(value).expanduser() for value in extra]
    for name in ("BIONIC_MODELS_DIR", "LMSTUDIO_MODELS_DIR"):
        if os.environ.get(name):
            candidates.append(Path(os.environ[name]).expanduser())
    candidates.extend((Path.home() / ".lmstudio/models", root / "models"))
    candidates.extend(Path(model["diskPath"]) for model in models)
    roots, seen = [], set()
    for candidate in candidates:
        try:
            path = Path(candidate).expanduser().resolve(strict=True)
            key = str(path).casefold()
            if path.is_dir() and key not in seen and is_fixed_directory(path):
                roots.append(path)
                seen.add(key)
        except (OSError, ValueError, TypeError):
            continue
    return roots


def discover_gguf(extra, root, models):
    found, skipped = set(), []
    roots = model_roots(extra, root, models)
    for base in roots:
        for current, dirs, names in os.walk(base, onerror=lambda _error: None):
            dirs[:] = [name for name in dirs if name.casefold() not in SKIP_DIRS]
            for name in names:
                if name.casefold().endswith(".gguf"):
                    try:
                        found.add(str((Path(current) / name).resolve()))
                    except OSError:
                        continue
    for value in extra:
        if not is_fixed_directory(value):
            skipped.append(f"ignored missing, non-fixed, or unreadable explicit root: {value}")
    return sorted(found), skipped, [str(path) for path in roots]


def memory_status():
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                    ("totalPhys", ctypes.c_ulonglong), ("availPhys", ctypes.c_ulonglong),
                    ("totalPageFile", ctypes.c_ulonglong), ("availPageFile", ctypes.c_ulonglong),
                    ("totalVirtual", ctypes.c_ulonglong), ("availVirtual", ctypes.c_ulonglong),
                    ("availExtendedVirtual", ctypes.c_ulonglong)]
    status = Status()
    status.length = ctypes.sizeof(status)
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
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            return "unknown", []
        gpus = data.get("gpus") or []
        if isinstance(gpus, str):
            gpus = [gpus]
        return data.get("cpu") or "unknown", [str(name) for name in gpus if name]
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
            name, total, free = [part.strip() for part in line.split(",")]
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


def loaded_local(lms_candidates, env):
    errors = []
    for lms in lms_candidates:
        result = run([lms, "ps", "--json"], 15, env=env)
        if result.returncode:
            errors.append(f"{lms}: {' '.join((result.stdout + result.stderr).split())[:160]}")
            continue
        try:
            rows = json.loads(result.stdout)
        except json.JSONDecodeError:
            errors.append(f"{lms}: ps output is not JSON")
            continue
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            errors.append(f"{lms}: unsupported ps inventory schema")
            continue
        local = []
        for row in rows:
            if "deviceIdentifier" not in row:
                raise RuntimeError("Loaded-model device scope unknown; refusing APPLY")
            if row["deviceIdentifier"] is None:
                local.append(row)
        return local
    raise RuntimeError("Cannot verify lms ps inventory from candidate CLIs; refusing APPLY. " + " | ".join(errors))


def estimate(lms_candidates, model, context, ratio, env):
    aliases = list(dict.fromkeys(value for value in model["estimatorPaths"] if valid_model_key(value)))
    aliases.sort(key=lambda value: 0 if value.casefold() == model["selectedVariant"].casefold() else 1)
    accepted = {value.casefold() for value in model["acceptedModelNames"] if valid_model_key(value)}
    errors, service_errors = [], []
    for lms in lms_candidates:
        for alias in aliases:
            result = run([lms, "load", "--estimate-only", "--local", alias, "-y",
                          "--context-length", str(context), "--gpu", str(ratio)], 30, env=env)
            output = result.stdout + result.stderr
            if result.returncode:
                detail = " ".join(output.split())[:220]
                if re.search(r"no running LM Studio or Bionic app|failed to start or connect", output, re.I):
                    service_errors.append(f"{lms}: {detail}")
                    break
                errors.append(f"{lms} [{alias}]: {detail}")
                continue
            identity = re.search(r"^Model:\s*(.+?)\s*$", output, re.I | re.M)
            if not identity or identity.group(1).strip().casefold() not in accepted:
                errors.append(f"{lms} [{alias}]: estimator model identity missing or mismatched")
                continue
            match = re.search(r"^Context Length:\s*([\d,]+)\s*$", output, re.I | re.M)
            if not match or int(match.group(1).replace(",", "")) != context:
                return None, "estimator context did not match request"
            units = {"b": 1, "byte": 1, "bytes": 1, "kb": 1e3, "kib": 1024, "mb": 1e6,
                     "mib": 1024**2, "gb": 1e9, "gib": GIB, "tb": 1e12, "tib": 1024**4}
            values = {}
            pattern = r"Estimated (Total Memory|GPU Memory):\s*([\d.,]+)\s*(bytes?|[KMGT]i?B)\b"
            for label, amount, unit in re.findall(pattern, output, re.I):
                values[label.lower()] = float(amount.replace(",", "")) * units[unit.lower()] / GIB
            if "total memory" not in values or "gpu memory" not in values:
                return None, "total/GPU memory estimate missing"
            total, gpu = values["total memory"], values["gpu memory"]
            if total <= 0 or gpu < 0 or gpu > total:
                return None, "invalid memory estimate"
            return (total, gpu), None
    if service_errors:
        return None, "LOCAL_SERVICE_UNAVAILABLE: Bionic API discovery was forced to its published server-info path, but the CLI still could not connect. " + " | ".join(service_errors)
    return None, "no registered local model key matched the cache row: " + (errors[-1] if errors else "no safe aliases")


def safe_config(config_root, model_path):
    relative = Path(model_path)
    if relative.is_absolute() or ".." in relative.parts or ":" in model_path:
        raise ValueError("unsafe model config path")
    base = config_root.resolve()
    target = (config_root / (model_path + ".json")).resolve()
    if not target.is_relative_to(base):
        raise ValueError("config path escapes Bionic config directory")
    return target


def upsert(fields, key, value):
    matches = [index for index, item in enumerate(fields) if isinstance(item, dict) and item.get("key") == key]
    if not matches:
        fields.append({"key": key, "value": value})
    else:
        fields[matches[0]]["value"] = value
        for index in reversed(matches[1:]):
            del fields[index]


def atomic_batch_write(plans):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    staged, backups, replaced = [], {}, []
    try:
        for index, (target, data) in enumerate(plans):
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = target.with_name(target.name + f".{stamp}.{index}.bak") if target.exists() else None
            if backup:
                shutil.copy2(target, backup)
            backups[target] = backup
            temp = target.with_name(target.name + f".{os.getpid()}.{index}.tmp")
            temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            if json.loads(temp.read_text(encoding="utf-8")) != data:
                raise RuntimeError(f"temporary config verification failed: {target}")
            staged.append((target, temp, data))
        for target, temp, expected in staged:
            os.replace(temp, target)
            replaced.append(target)
            if json.loads(target.read_text(encoding="utf-8")) != expected:
                raise RuntimeError(f"written config verification failed: {target}")
    except Exception:
        for target in reversed(replaced):
            backup = backups[target]
            if backup:
                shutil.copy2(backup, target)
            elif target.exists():
                target.unlink()
        for _target, temp, _data in staged:
            temp.unlink(missing_ok=True)
        raise
    return backups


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

    lms_candidates = lms_paths(home)
    lms_env, server_info_path = lms_environment(root)
    models, skipped = scan_cache(root)
    discovered, discovery_skipped, roots = discover_gguf(args.scan_root, root, models)
    model_dirs = [Path(model["diskPath"]).resolve() for model in models]
    unmatched = [path for path in discovered if not any(Path(path).resolve().is_relative_to(directory) for directory in model_dirs)]
    physical, available = memory_status()
    gpu = nvidia_budget()
    cpu, gpus = hardware()
    integrated = integrated_only(gpus)
    theoretical_host = max(0.0, physical - RAM_RESERVE_GIB)
    live_host = max(0.0, available - (3.0 if args.profile == "claw8" else 2.0))
    vram = None if integrated or gpu is None else gpu["budget"]
    if args.apply:
        if loaded_local(lms_candidates, lms_env):
            raise RuntimeError("Unload local models manually before APPLY; tuner does not unload models")
        if not integrated and vram is None:
            raise RuntimeError("Dedicated GPU VRAM is unverified; refusing APPLY")
    host_budget = live_host if args.apply else theoretical_host
    report = {"computer": os.environ.get("COMPUTERNAME", "unknown"), "os": "Windows", "profile": args.profile,
              "cpu": cpu, "gpus": gpus, "physicalRamGiB": round(physical, 2), "availableRamGiB": round(available, 2),
              "ramReserveGiB": RAM_RESERVE_GIB, "theoreticalHostRamBudgetGiB": round(theoretical_host, 2),
              "liveSafeHostRamBudgetGiB": round(live_host, 2), "modelBudgetGiB": round(host_budget + (vram or 0), 2),
              "dedicatedVramBudgetGiB": round(vram, 2) if vram is not None else None, "integratedGpu": integrated,
              "fixedLocalDrives": fixed_volume_roots(), "modelSearchRoots": roots, "lmsCandidates": lms_candidates,
              "bionicServerInfoPath": server_info_path,
              "localCachedModelCount": len(models), "discoveredGgufFiles": len(discovered),
              "discoveredButNotMatchedToBionicLocalCache": len(unmatched), "unmatchedGgufExamples": unmatched[:50],
              "skippedRows": skipped + discovery_skipped, "inventoryScope": "host-only; explicit deviceIdentifier=null cache rows",
              "mode": "apply" if args.apply else "read-only scan"}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if unmatched:
        print("DISCOVERY ONLY: GGUF files without verified local Bionic cache identity are not estimated or tuned.")

    config_root = root / "apps/bionic/.internal/user-concrete-model-default-config"
    plans, failures, seen_targets = [], [], set()
    for model in models:
        try:
            target = safe_config(config_root, model["path"])
            key = str(target).casefold()
            if key in seen_targets:
                raise ValueError("duplicate normalized config target")
            seen_targets.add(key)
            current = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"preset": "", "operation": {"fields": []}, "load": {"fields": []}}
            if not isinstance(current, dict) or not isinstance(current.get("load"), dict) or not isinstance(current["load"].get("fields"), list):
                raise ValueError("unrecognized per-model config schema")
            choices = sorted({min(model["maxContextLength"], value) for value in
                              (model["maxContextLength"], 32768, 16384, 8192, MIN_CONTEXT) if value >= MIN_CONTEXT}, reverse=True)
            fit = None
            for context in choices:
                memory, error = estimate(lms_candidates, model, context, args.gpu_ratio, lms_env)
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

    for model, _target, current, proposal, context, total, gpu_est in plans:
        print(f"{'CHANGE' if proposal != current else 'OK'} {model['variantKey']}: context={context}, total={total:.2f} GiB, GPU-estimate={gpu_est:.2f} GiB, disk={model['diskPath']}")
    for name, error in failures:
        print(f"UNVERIFIED SKIP {name}: {error}")
    if args.apply and failures:
        print("APPLY ABORTED: at least one model failed verification; no config files were written.")
    elif args.apply:
        changed = [(target, proposal) for _model, target, current, proposal, _ctx, _total, _gpu in plans if proposal != current]
        backups = atomic_batch_write(changed) if changed else {}
        for target, _proposal in changed:
            backup = backups[target]
            print(f"APPLY verified={target}" + (f" backup={backup}" if backup else ""))
    print("No remote LM Link models were inspected, loaded, unloaded, or modified.")
    print("SCAN is read-only; APPLY writes nothing unless every cached model is verified and staging succeeds.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
