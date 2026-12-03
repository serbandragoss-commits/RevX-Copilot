#!/usr/bin/env python3
"""Host-only Bionic tuner for Windows, including the MSI Claw 8 profile.

Read-only scan is the default. Only model-cache rows explicitly marked
 deviceIdentifier=null are eligible. Non-local LM Link rows are discarded
 before model paths or identity are inspected. Discovered GGUF files without
 a matching verified local Bionic cache row are report-only, never tuned.
"""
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
TOTAL_RAM_RESERVE_GIB = 5.0
LIVE_RAM_RESERVE_GIB = 2.0


def run(command, timeout=30):
    return subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)


def lms_path(home):
    configured = os.environ.get("BIONIC_LMS_PATH")
    candidates = [Path(configured).expanduser()] if configured else []
    found = shutil.which("lms")
    if found:
        candidates.append(Path(found))
    candidates += [home / ".lmstudio/bin/lms.exe", home / ".cache/lm-studio/bin/lms.exe",
                   Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LM Studio/bin/lms.exe"]
    return next((str(path) for path in candidates if path.is_file()), None)


def fixed_volume_roots():
    if os.name != "nt":
        return []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [f"{chr(65 + i)}:\\" for i in range(26)
            if mask & (1 << i) and ctypes.windll.kernel32.GetDriveTypeW(f"{chr(65 + i)}:\\") == 3]


def is_on_fixed_volume(path):
    try:
        resolved = Path(path).resolve(strict=True)
        return resolved.is_dir() and bool(resolved.drive) \
            and ctypes.windll.kernel32.GetDriveTypeW(resolved.anchor) == 3
    except (OSError, ValueError, AttributeError):
        return False


def scan_cache(root):
    """Admit explicit local rows; Bionic versions need not store path/index aliases."""
    cache_file = root / "apps/bionic/.internal/model-index-cache.json"
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Bionic local cache unavailable/unreadable ({type(exc).__name__})") from exc
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Unrecognized Bionic model cache schema")

    eligible, skipped = [], []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or "deviceIdentifier" not in row:
            skipped.append("unknown device scope")
            continue
        # Any non-null device identifier belongs to another device; do not read other fields.
        if row["deviceIdentifier"] is not None:
            continue
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory = row.get("concreteModelDirAbsolutePath")
        identifier = row.get("defaultIdentifier")
        context = row.get("contextLength")
        if not isinstance(directory, str) or not isinstance(identifier, str) \
                or type(context) is not int or context < MIN_CONTEXT:
            skipped.append("local GGUF row missing directory, identifier, or context metadata")
            continue
        if not is_on_fixed_volume(directory):
            skipped.append("local GGUF directory missing or not on a fixed local drive")
            continue
        model_path = identifier.split("@", 1)[0]
        relative = Path(model_path)
        if not model_path or relative.is_absolute() or ".." in relative.parts or ":" in model_path:
            skipped.append("unsafe local GGUF identifier")
            continue

        # Candidate aliases come only from this verified local Bionic cache row.
        aliases = []
        for key in ("path", "indexedModelIdentifier", "originalIndexedModelIdentifier",
                    "cacheIndexedModelIdentifier", "cacheOriginalIndexedModelIdentifier",
                    "cacheConcreteModelIndexedModelIdentifier", "defaultIdentifier"):
            value = row.get(key)
            if isinstance(value, str) and value and ":" not in value and value not in aliases:
                aliases.append(value)
                base_value = value.split("@", 1)[0]
                if base_value and base_value not in aliases:
                    aliases.append(base_value)
        for value in (identifier, model_path):
            if value and value not in aliases:
                aliases.append(value)
        key = (str(Path(directory).resolve()).casefold(), identifier)
        if key in seen:
            continue
        seen.add(key)
        eligible.append({"path": model_path, "variantKey": identifier,
                         "maxContextLength": context, "format": "gguf",
                         "diskPath": str(Path(directory).resolve()),
                         "selectedVariant": identifier, "estimatorPaths": aliases,
                         "acceptedModelNames": aliases + [model_path, identifier]})
    return eligible, skipped


def discover_gguf(roots):
    """Read-only discovery, restricted to explicitly supplied verified local roots."""
    found, skipped = set(), []
    for root in roots:
        if not is_on_fixed_volume(root):
            skipped.append(f"ignored non-fixed or missing scan root: {root}")
            continue
        base = Path(root).resolve()
        for current, dirs, files in os.walk(base, onerror=lambda _error: None):
            dirs[:] = [name for name in dirs if name.lower() not in {
                "windows", "$recycle.bin", "system volume information", "programdata"}]
            for name in files:
                if name.lower().endswith(".gguf"):
                    found.add(str(Path(current, name)))
    return sorted(found), skipped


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
    """Use a single JSON object so CPU/GPU names cannot be mixed or lost."""
    script = ("$cpu=(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name); "
              "$gpus=@(Get-CimInstance Win32_VideoController | ForEach-Object {$_.Name}); "
              "@{cpu=$cpu;gpus=$gpus} | ConvertTo-Json -Compress")
    result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=20)
    if result.returncode:
        return "unknown", []
    try:
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            return "unknown", []
        names = value.get("gpus") or []
        if isinstance(names, str):
            names = [names]
        return value.get("cpu") or "unknown", [str(name) for name in names if name]
    except (json.JSONDecodeError, TypeError):
        return "unknown", []


def nvidia_budget():
    executable = shutil.which("nvidia-smi")
    if not executable:
        return None, "no verified dedicated NVIDIA VRAM source"
    result = run([executable, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"], 10)
    if result.returncode:
        return None, "nvidia-smi failed"
    rows = []
    try:
        for line in result.stdout.splitlines():
            name, total, free = [part.strip() for part in line.split(",")]
            total, free = int(total) / 1024, int(free) / 1024
            if total <= 0 or free < 0 or free > total:
                raise ValueError()
            rows.append({"name": name, "total": total, "free": free,
                         "budget": min(free * .85, total - 1.0)})
    except (ValueError, TypeError):
        return None, "unrecognized nvidia-smi data"
    if len(rows) != 1:
        return None, "single NVIDIA GPU required; multi-GPU VRAM selection is ambiguous"
    return rows[0], None


def is_integrated_only(gpu_names):
    if any(re.search(r"nvidia|geforce|quadro|rtx|gtx", name, re.I) for name in gpu_names):
        return False
    return any(re.search(r"intel|arc|uhd|iris|radeon graphics|amd radeon", name, re.I)
               for name in gpu_names)


def loaded_local(lms):
    result = run([lms, "ps", "--json"])
    if result.returncode:
        raise RuntimeError("Cannot verify loaded local models; refusing APPLY")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Loaded-model inventory is unreadable; refusing APPLY") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Loaded-model inventory schema unknown; refusing APPLY")
    local = []
    for row in rows:
        if "deviceIdentifier" not in row:
            raise RuntimeError("Loaded model device scope unknown; refusing APPLY")
        if row["deviceIdentifier"] is not None:
            continue
        local.append(row)
    return local


def estimate(lms, model, context, ratio):
    """Probe local aliases without CLI --exact, then verify the reported target identity."""
    candidates = model.get("estimatorPaths") or [model["path"]]
    accepted = {value.casefold() for value in (model.get("acceptedModelNames") or candidates)
                if isinstance(value, str)}
    errors = []
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate or ":" in candidate:
            continue
        # Deliberately omit --exact: Bionic/LM Studio can resolve indexed aliases
        # differently. --local limits lookup to this host, while the returned
        # Model identity is checked against this exact local cache row below.
        result = run([lms, "load", "--estimate-only", "--local", candidate, "-y",
                      "--context-length", str(context), "--gpu", str(ratio)], timeout=25)
        output = result.stdout + result.stderr
        if result.returncode:
            detail = " ".join(output.split())[:220]
            errors.append(f"{candidate}: {detail}")
            if re.search(r"model not found|no model found|could not find|unable to find", output, re.I):
                continue
            return None, "estimate-only failed for local cache alias " + candidate + ": " + detail
        match = re.search(r"^Model:\s*(.+?)\s*$", output, re.I | re.M)
        if not match:
            errors.append(f"{candidate}: estimator omitted model identity")
            continue
        reported_model = match.group(1).strip()
        if reported_model.casefold() not in accepted:
            errors.append(f"{candidate}: CLI resolved to unexpected model {reported_model!r}; candidate rejected")
            continue
        context_match = re.search(r"^Context Length:\s*([\d,]+)\s*$", output, re.I | re.M)
        if not context_match or int(context_match.group(1).replace(",", "")) != context:
            return None, "estimator context did not match request"
        factors = {"b": 1, "byte": 1, "bytes": 1, "kb": 1e3, "kib": 1024,
                   "mb": 1e6, "mib": 1024**2, "gb": 1e9, "gib": GIB,
                   "tb": 1e12, "tib": 1024**4}
        pattern = r"Estimated (Total Memory|GPU Memory):\s*([\d.,]+)\s*(bytes?|[KMGT]i?B)\b"
        values = {}
        for label, amount, unit in re.findall(pattern, output, re.I):
            values[label.lower()] = float(amount.replace(",", "")) * factors[unit.lower()] / GIB
        if "total memory" not in values or "gpu memory" not in values:
            return None, "total/GPU memory estimate missing"
        total, gpu = values["total memory"], values["gpu memory"]
        if total <= 0 or gpu < 0 or gpu > total:
            return None, "invalid memory estimate"
        return (total, gpu), None
    detail = errors[-1] if errors else "no safe local cache aliases available"
    return None, "no verified local alias matched; " + detail


def memory_budgets(profile, physical, available, gpu, gpu_names):
    """Separate theoretical RAM capacity from safe current headroom.

    Scan estimates the hardware-capacity plan: total physical RAM minus 5 GiB.
    APPLY still checks current available memory minus a reserve, so a busy host
    cannot be overcommitted just because it has large installed RAM.
    """
    integrated = is_integrated_only(gpu_names)
    theoretical_host = max(0.0, physical - TOTAL_RAM_RESERVE_GIB)
    live_host = max(0.0, available - LIVE_RAM_RESERVE_GIB)
    if profile == "claw8":
        live_host = max(0.0, available - 3.0)
    vram_budget = None if integrated or gpu is None else gpu["budget"]
    return theoretical_host, live_host, vram_budget, integrated


def fits_budget(memory, host_budget, vram_budget, integrated):
    total, gpu_est = memory
    if integrated:
        return total <= host_budget
    if vram_budget is not None:
        return gpu_est <= vram_budget and total - gpu_est <= host_budget
    return total <= host_budget


def safe_config_path(config_root, model_path):
    relative = Path(model_path)
    if relative.is_absolute() or ".." in relative.parts or ":" in model_path:
        raise ValueError("unsafe model config path")
    target = config_root / (model_path + ".json")
    if not target.resolve().is_relative_to(config_root.resolve()):
        raise ValueError("config path escapes Bionic config directory")
    return target


def upsert(fields, key, value):
    indexes = [i for i, field in enumerate(fields)
               if isinstance(field, dict) and field.get("key") == key]
    if not indexes:
        fields.append({"key": key, "value": value})
    else:
        fields[indexes[0]]["value"] = value
        for index in reversed(indexes[1:]):
            del fields[index]


def atomic_write(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target.with_name(target.name + f".{stamp}.bak") if target.exists() else None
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
    parser.add_argument("--confirm", default="", help="must equal APPLY together with --apply")
    parser.add_argument("--profile", choices=("windows", "claw8"), default="windows")
    parser.add_argument("--bionic-root", default=None)
    parser.add_argument("--scan-root", action="append", default=[],
                        help="extra local fixed-drive root to discover GGUF files; repeatable")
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
        raise RuntimeError("Bionic data root missing or not an absolute directory")
    lms = lms_path(home)
    if not lms:
        raise RuntimeError("lms.exe not found; set BIONIC_LMS_PATH")

    models, skipped = scan_cache(root)
    discovery_roots = list(args.scan_root) + [model["diskPath"] for model in models]
    discovered, discovery_skipped = discover_gguf(discovery_roots)
    model_dirs = {str(Path(model["diskPath"]).resolve()).casefold() for model in models}
    unmatched = [path for path in discovered
                 if not any(Path(path).resolve().is_relative_to(Path(directory)) for directory in model_dirs)]

    physical, available = memory_status()
    gpu, gpu_error = nvidia_budget()
    cpu, gpus = hardware()
    theoretical_host, live_host, vram_budget, integrated = memory_budgets(
        args.profile, physical, available, gpu, gpus)
    if args.apply:
        loaded = loaded_local(lms)
        if loaded:
            raise RuntimeError("Unload local models before APPLY; tuner does not unload models")
        if not integrated and gpu is None:
            raise RuntimeError("GPU type/VRAM is unverified; refusing APPLY")

    active_host_budget = live_host if args.apply else theoretical_host
    report_budget = active_host_budget + (vram_budget or 0.0)
    report = {"computer": os.environ.get("COMPUTERNAME", "unknown"), "os": "Windows",
              "profile": args.profile, "cpu": cpu, "gpus": gpus,
              "physicalRamGiB": round(physical, 2), "availableRamGiB": round(available, 2),
              "ramReserveGiB": TOTAL_RAM_RESERVE_GIB,
              "theoreticalHostRamBudgetGiB": round(theoretical_host, 2),
              "liveSafeHostRamBudgetGiB": round(live_host, 2),
              "modelBudgetGiB": round(report_budget, 2),
              "dedicatedVramBudgetGiB": round(vram_budget, 2) if vram_budget is not None else None,
              "memoryBudgetBasis": "SCAN: physical RAM minus 5 GiB; APPLY: current available RAM minus reserve; dedicated VRAM checked separately",
              "integratedGpu": integrated,
              "fixedLocalDrives": fixed_volume_roots(), "localCachedModelCount": len(models),
              "discoveredGgufFiles": len(discovered), "discoveredButNotMatchedToBionicLocalCache": len(unmatched),
              "unmatchedGgufExamples": unmatched[:50], "skippedRows": skipped + discovery_skipped,
              "inventoryScope": "host-only; explicit deviceIdentifier=null cache rows",
              "mode": "apply" if args.apply else "read-only scan"}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if not models:
        print("No verified local GGUF model entries found in Bionic cache.")

    config_root = root / "apps/bionic/.internal/user-concrete-model-default-config"
    for model in models:
        name = model["variantKey"]
        try:
            target = safe_config_path(config_root, model["path"])
            current = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {
                "preset": "", "operation": {"fields": []}, "load": {"fields": []}}
            if not isinstance(current, dict) or not isinstance(current.get("load"), dict) \
                    or not isinstance(current["load"].get("fields"), list):
                raise ValueError("unrecognized per-model config schema")
            choices = sorted({min(model["maxContextLength"], choice) for choice in
                              (model["maxContextLength"], 32768, 16384, 8192, MIN_CONTEXT)
                              if choice >= MIN_CONTEXT}, reverse=True)
            fit = None
            for context in choices:
                memory, error = estimate(lms, model, context, args.gpu_ratio)
                if error:
                    raise RuntimeError(error)
                if fits_budget(memory, active_host_budget, vram_budget, integrated):
                    fit = (context, memory[0], memory[1])
                    break
            if fit is None:
                print(f"UNSUITABLE SKIP {name}: no tested context fits {'live-safe' if args.apply else 'physical-RAM-minus-5-GiB'} budget")
                continue
            context, total_estimate, gpu_estimate = fit
            proposal = json.loads(json.dumps(current))
            fields = proposal["load"]["fields"]
            upsert(fields, CONTEXT_KEY, context)
            upsert(fields, AUTOFIT_KEY, False)
            upsert(fields, OFFLOAD_KEY, args.gpu_ratio)
            changed = proposal != current
            print(f"{'CHANGE' if changed else 'OK'} {name}: context={context}, total={total_estimate:.2f} GiB, "
                  f"GPU-estimate={gpu_estimate:.2f} GiB, ratio={args.gpu_ratio}, disk={model['diskPath']}")
            if args.apply and changed:
                backup = atomic_write(target, proposal)
                print(f"  verified={target}" + (f" backup={backup}" if backup else ""))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"UNVERIFIED SKIP {name}: {exc}")
    print("No remote LM Link models were inspected, loaded, unloaded, or modified.")
    print("SCAN recommendations use physical RAM minus 5 GiB. APPLY is additionally capped by current free RAM.")
    print("Changes apply on next model load; discovered files without a matching verified local Bionic cache row are not tuned.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
