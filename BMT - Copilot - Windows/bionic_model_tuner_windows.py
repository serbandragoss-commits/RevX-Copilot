#!/usr/bin/env python3
"""Host-only Bionic tuner for Windows, including the MSI Claw 8 profile.

Read-only scan is the default. Only cache entries explicitly marked
 deviceIdentifier=null are eligible for estimation or config writes. No remote
LM Link inventory rows are queried, loaded, unloaded, or modified.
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
    return next((str(p) for p in candidates if p.is_file()), None)


def fixed_volume_roots():
    """Return fixed local Windows drive roots only (not network/removable)."""
    if os.name != "nt":
        return []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    roots = []
    for number in range(26):
        if mask & (1 << number):
            root = f"{chr(65 + number)}:\\"
            if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:  # DRIVE_FIXED
                roots.append(root)
    return roots


def is_on_fixed_volume(path):
    try:
        resolved = Path(path).resolve(strict=True)
        if not resolved.is_dir() or not resolved.drive:
            return False
        return ctypes.windll.kernel32.GetDriveTypeW(resolved.anchor) == 3
    except (OSError, ValueError, AttributeError):
        return False


def machine_scope(row):
    if not isinstance(row, dict) or "deviceIdentifier" not in row:
        return "unknown"
    value = row["deviceIdentifier"]
    if value is not None:
        return "remote" if isinstance(value, str) and value else "unknown"
    path, indexed = row.get("path"), row.get("indexedModelIdentifier")
    if isinstance(path, str) and isinstance(indexed, str) and ":" not in path and ":" not in indexed:
        return "local"
    return "unknown"


def scan_cache(root):
    cache_file = root / "apps/bionic/.internal/model-index-cache.json"
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Bionic local cache unavailable/unreadable ({type(exc).__name__})") from exc
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Unrecognized Bionic model cache schema")
    eligible, skipped = [], []
    for row in rows:
        if not isinstance(row, dict) or "deviceIdentifier" not in row:
            skipped.append("unknown device scope")
            continue
        # Deliberately discard every non-local row before reading identity/path/metadata.
        if row["deviceIdentifier"] is not None:
            continue
        if machine_scope(row) != "local":
            skipped.append("ambiguous local identity")
            continue
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory, identifier, context = (row.get("concreteModelDirAbsolutePath"),
                                          row.get("defaultIdentifier"), row.get("contextLength"))
        if not isinstance(directory, str) or not isinstance(identifier, str) \
                or type(context) is not int or context < MIN_CONTEXT:
            skipped.append("incomplete local GGUF metadata")
            continue
        if not is_on_fixed_volume(directory):
            skipped.append("model directory missing, network, removable, or non-fixed volume")
            continue
        model_path = identifier.split("@", 1)[0]
        relative = Path(model_path)
        if not model_path or relative.is_absolute() or ".." in relative.parts or ":" in model_path:
            skipped.append("unsafe model identifier")
            continue
        eligible.append({"path": model_path, "variantKey": identifier,
                         "maxContextLength": context, "format": "gguf",
                         "diskPath": str(Path(directory).resolve()),
                         "selectedVariant": identifier,
                         "indexedModelIdentifier": row.get("indexedModelIdentifier")})
    return eligible, skipped


def discover_gguf(roots):
    """Find GGUF files under user-selected roots on fixed local drives; read-only."""
    found, skipped = [], []
    for root in roots:
        if not is_on_fixed_volume(root):
            skipped.append(f"ignored non-fixed or missing scan root: {root}")
            continue
        base = Path(root).resolve()
        for current, dirs, files in os.walk(base, onerror=lambda _e: None):
            dirs[:] = [d for d in dirs if d.lower() not in {"windows", "$recycle.bin", "system volume information", "programdata"}]
            for name in files:
                if name.lower().endswith(".gguf"):
                    found.append(str(Path(current, name)))
    return sorted(set(found)), skipped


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
    ps = "@(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name); @(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) | ConvertTo-Json -Compress"
    result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=20)
    if result.returncode:
        return "unknown", []
    try:
        value = json.loads(result.stdout)
        values = value if isinstance(value, list) else [value]
        lines = [str(x) for x in values if x]
        return (lines[0] if lines else "unknown"), lines[1:]
    except json.JSONDecodeError:
        return "unknown", []


def nvidia_budget():
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None, "no verified dedicated GPU VRAM source"
    result = run([exe, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"], 10)
    if result.returncode:
        return None, "nvidia-smi failed"
    rows = []
    try:
        for line in result.stdout.splitlines():
            name, total, free = [x.strip() for x in line.split(",")]
            total, free = int(total) / 1024, int(free) / 1024
            if total <= 0 or free < 0 or free > total:
                raise ValueError()
            rows.append({"name": name, "total": total, "free": free,
                         "budget": min(free * .85, total - 1.0)})
    except (ValueError, TypeError):
        return None, "unrecognized nvidia-smi data"
    if len(rows) != 1:
        return None, "multi-NVIDIA-GPU selection is ambiguous"
    return rows[0], None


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
        if machine_scope(row) != "local":
            raise RuntimeError("Loaded local model identity ambiguous; refusing APPLY")
        local.append(row)
    return local


def estimate(lms, model, context, ratio):
    result = run([lms, "load", "--estimate-only", "--exact", "--local", model["path"], "-y",
                  "--context-length", str(context), "--gpu", str(ratio)], timeout=25)
    output = result.stdout + result.stderr
    if result.returncode:
        return None, "estimate-only failed: " + " ".join(output.split())[:220]
    match = re.search(r"^Model:\s*(.+?)\s*$", output, re.I | re.M)
    if match and match.group(1).strip() not in {model["path"], model["variantKey"], model["path"].split("/")[-1]}:
        return None, "estimator target did not match the exact local model"
    ctx = re.search(r"^Context Length:\s*([\d,]+)\s*$", output, re.I | re.M)
    if not ctx or int(ctx.group(1).replace(",", "")) != context:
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


def target_budget(profile, physical, available, gpu, gpu_error, gpu_names):
    # Windows integrated GPU shares system RAM; do not double-count its estimate as VRAM.
    is_integrated = any(re.search(r"intel|arc|uhd|iris|radeon graphics|amd radeon\(tm\) graphics", n, re.I)
                        for n in gpu_names)
    reserve = 2.0
    fraction = .55 if profile == "claw8" else .70
    system_budget = min(physical * fraction, max(0.0, available - reserve))
    if is_integrated or not gpu:
        return system_budget, None, "shared/system memory; no separate VRAM added", is_integrated
    return system_budget + gpu["budget"], gpu["budget"], "dedicated NVIDIA VRAM plus host RAM, separate reserves", False


def safe_config_path(config_root, model_path):
    relative = Path(model_path)
    if relative.is_absolute() or ".." in relative.parts or ":" in model_path:
        raise ValueError("unsafe model config path")
    target = config_root / (model_path + ".json")
    if not target.resolve().is_relative_to(config_root.resolve()):
        raise ValueError("config path escapes Bionic config directory")
    return target


def upsert(fields, key, value):
    indexes = [i for i, item in enumerate(fields) if isinstance(item, dict) and item.get("key") == key]
    if not indexes:
        fields.append({"key": key, "value": value})
    else:
        fields[indexes[0]]["value"] = value
        for i in reversed(indexes[1:]):
            del fields[i]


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
    parser.add_argument("--confirm", default="", help="must be APPLY together with --apply")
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
    discovery_roots = list(args.scan_root)
    # Standard per-user Bionic/LM Studio model locations on every fixed volume.
    for drive in fixed_volume_roots():
        discovery_roots += [os.path.join(drive, "Users", os.environ.get("USERNAME", ""), ".lmstudio"),
                            os.path.join(drive, "LM Studio"), os.path.join(drive, "Models")]
    discovered, discovery_skipped = discover_gguf(discovery_roots)
    cached_paths = {str(Path(m["diskPath"]).resolve()).casefold() for m in models}
    unmatched = [p for p in discovered if str(Path(p).parent.resolve()).casefold() not in cached_paths]
    # A discovered arbitrary GGUF cannot safely be tuned without a matching Bionic local-cache identity.
    physical, available = memory_status()
    gpu, gpu_error = nvidia_budget()
    cpu, gpus = hardware()
    budget, vram_budget, budget_basis, integrated = target_budget(
        args.profile, physical, available, gpu, gpu_error, gpus)
    if args.profile == "claw8":
        # MSI Claw 8 AI+ A2VMX has 32 GiB shared LPDDR5x; reserve more for Windows/handheld workloads.
        budget = min(budget, 16.0, max(0.0, available - 3.0))
    if args.apply:
        loaded = loaded_local(lms)
        if loaded:
            raise RuntimeError("Unload local models before APPLY; tuner does not unload models")
        if not integrated and gpu is None:
            raise RuntimeError("Dedicated GPU memory is unverified; refusing APPLY")
    report = {"computer": os.environ.get("COMPUTERNAME", "unknown"), "os": "Windows",
              "profile": args.profile, "cpu": cpu, "gpus": gpus,
              "physicalRamGiB": round(physical, 2), "availableRamGiB": round(available, 2),
              "modelBudgetGiB": round(budget, 2), "dedicatedVramBudgetGiB": round(vram_budget, 2) if vram_budget else None,
              "memoryBudgetBasis": budget_basis, "integratedGpu": integrated,
              "fixedLocalDrives": fixed_volume_roots(), "localCachedModelCount": len(models),
              "discoveredGgufFiles": len(discovered), "discoveredButNotMatchedToBionicLocalCache": len(unmatched),
              "unmatchedGgufExamples": unmatched[:50], "skippedRows": skipped + discovery_skipped,
              "inventoryScope": "host-only; deviceIdentifier=null local cache records only",
              "mode": "apply" if args.apply else "read-only scan"}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if not models:
        print("No verified local GGUF model entries found in Bionic cache.")
    config_root = root / "apps/bionic/.internal/user-concrete-model-default-config"
    for model in models:
        name = model["variantKey"]
        try:
            current_path = safe_config_path(config_root, model["path"])
            if current_path.exists():
                current = json.loads(current_path.read_text(encoding="utf-8"))
            else:
                current = {"preset": "", "operation": {"fields": []}, "load": {"fields": []}}
            if not isinstance(current, dict) or not isinstance(current.get("load"), dict) \
                    or not isinstance(current["load"].get("fields"), list):
                raise ValueError("unrecognized per-model config schema")
            choices = sorted({min(model["maxContextLength"], c) for c in
                              (model["maxContextLength"], 32768, 16384, 8192, MIN_CONTEXT)
                              if c >= MIN_CONTEXT}, reverse=True)
            fit = None
            for context in choices:
                memory, error = estimate(lms, model, context, args.gpu_ratio)
                if error:
                    raise RuntimeError(error)
                total, gpu_est = memory
                if integrated:
                    fits = total <= budget
                elif vram_budget is not None:
                    fits = gpu_est <= vram_budget and total - gpu_est <= max(0, budget - vram_budget)
                else:
                    fits = total <= budget
                if fits:
                    fit = (context, total, gpu_est)
                    break
            if fit is None:
                print(f"UNSUITABLE SKIP {name}: no tested context fits verified memory budget")
                continue
            context, total_est, gpu_est = fit
            proposal = json.loads(json.dumps(current))
            fields = proposal["load"]["fields"]
            upsert(fields, CONTEXT_KEY, context)
            upsert(fields, AUTOFIT_KEY, False)
            upsert(fields, OFFLOAD_KEY, args.gpu_ratio)
            changed = proposal != current
            print(f"{'CHANGE' if changed else 'OK'} {name}: context={context}, total={total_est:.2f} GiB, "
                  f"GPU-estimate={gpu_est:.2f} GiB, ratio={args.gpu_ratio}, disk={model['diskPath']}")
            if args.apply and changed:
                backup = atomic_write(current_path, proposal)
                print(f"  verified={current_path}" + (f" backup={backup}" if backup else ""))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"UNVERIFIED SKIP {name}: {exc}")
    print("No remote LM Link models were inspected, loaded, unloaded, or modified.")
    print("Changes apply on the next model load. Extra GGUF files without matching local Bionic cache identity are discovery-only.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
