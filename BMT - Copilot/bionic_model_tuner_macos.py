#!/usr/bin/env python3
"""Conservative Bionic Model Tuner for macOS (Apple Silicon / Metal).

Default mode is read-only. APPLY is limited to verified local GGUF models
running llama.cpp; MLX and unknown runtimes are reported but never rewritten.
Remote LM Link rows are discarded before their model identity is inspected.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

GIB = 1024 ** 3
CONTEXT_KEY = "llm.load.contextLength"
OFFLOAD_KEY = "llm.load.llama.acceleration.offloadRatio"
AUTOFIT_KEY = "llm.load.llama.autoFit"
MIN_CONTEXT = 4096


def run(args, timeout=20):
    return subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=False)


def command_json(args, label):
    result = run(args)
    if result.returncode:
        raise RuntimeError(f"{label} failed: {(result.stderr or result.stdout).strip()[:240]}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{label} returned invalid JSON") from exc


def lms_binary(home):
    configured = os.environ.get("BIONIC_LMS_PATH")
    candidates = [Path(configured).expanduser()] if configured else []
    found = shutil.which("lms")
    if found:
        candidates.append(Path(found))
    candidates += [home / ".lmstudio/bin/lms", home / ".cache/lm-studio/bin/lms",
                   Path("/Applications/LM Studio.app/Contents/Resources/app/.webpack/bin/lms"),
                   Path("/Applications/LM Studio Bionic.app/Contents/Resources/app/.webpack/bin/lms")]
    return next((str(path) for path in candidates if path.is_file()), None)


def machine_scope(row):
    """Only prove local scope from deviceIdentifier; unknown is never local."""
    if not isinstance(row, dict) or "deviceIdentifier" not in row:
        return "unknown"
    device = row["deviceIdentifier"]
    if device is not None:
        return "remote" if isinstance(device, str) and device else "unknown"
    path, indexed = row.get("path"), row.get("indexedModelIdentifier")
    if isinstance(path, str) and isinstance(indexed, str) and ":" not in path and ":" not in indexed:
        return "local"
    return "unknown"


def local_cache_models(root):
    cache_path = root / "apps/bionic/.internal/model-index-cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Bionic model-index-cache.json unavailable/unreadable ({type(exc).__name__})") from exc
    rows = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Unrecognized Bionic model cache schema")

    models, skipped = [], []
    for row in rows:
        if not isinstance(row, dict) or "deviceIdentifier" not in row:
            skipped.append("unknown device scope")
            continue
        # Important: do not inspect identity, path, status, or metadata of remote rows.
        if row["deviceIdentifier"] is not None:
            continue
        if machine_scope(row) != "local":
            skipped.append("ambiguous local identity")
            continue
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory = row.get("concreteModelDirAbsolutePath")
        model_id = row.get("defaultIdentifier")
        context = row.get("contextLength")
        if not isinstance(directory, str) or not isinstance(model_id, str) or type(context) is not int or context < MIN_CONTEXT:
            skipped.append("incomplete local GGUF metadata")
            continue
        disk_dir = Path(directory).expanduser()
        if not disk_dir.is_absolute() or not disk_dir.is_dir():
            skipped.append("model directory missing or not absolute")
            continue
        # Reject network filesystems. df must report a local device-backed mount.
        df = run(["df", "-P", str(disk_dir)])
        source = df.stdout.splitlines()[-1].split()[0] if df.returncode == 0 and len(df.stdout.splitlines()) > 1 else ""
        if not source.startswith("/dev/"):
            skipped.append("model directory is not on a verified local device filesystem")
            continue
        model_path = model_id.split("@", 1)[0]
        relative = Path(model_path)
        if not model_path or relative.is_absolute() or ".." in relative.parts or ":" in model_path:
            skipped.append("unsafe model identifier")
            continue
        models.append({"path": model_path, "variantKey": model_id, "format": "gguf",
                       "maxContextLength": context, "diskPath": str(disk_dir),
                       "indexedModelIdentifier": row["indexedModelIdentifier"],
                       "selectedVariant": model_id})
    return models, skipped


def memory_info():
    result = run(["sysctl", "-n", "hw.memsize"])
    if result.returncode or not result.stdout.strip().isdigit():
        raise RuntimeError("Cannot read physical unified memory")
    total = int(result.stdout.strip()) / GIB
    vm = run(["vm_stat"])
    if vm.returncode:
        raise RuntimeError("Cannot read macOS VM statistics; refusing to estimate a safe budget")
    page = re.search(r"page size of\s+(\d+)\s+bytes", vm.stdout, re.I)
    if not page:
        raise RuntimeError("Unrecognized vm_stat output")
    pages = {}
    for label in ("Pages free", "Pages inactive", "Pages speculative"):
        match = re.search(rf"^{re.escape(label)}:\s+([\d,]+)", vm.stdout, re.M)
        if match:
            pages[label] = int(match.group(1).replace(",", ""))
    if "Pages free" not in pages or "Pages inactive" not in pages:
        raise RuntimeError("Incomplete vm_stat memory counters")
    available = sum(pages.values()) * int(page.group(1)) / GIB
    budget = min(total * 0.70, max(0, available - 2.0))
    return total, available, budget


def hardware_info():
    result = run(["system_profiler", "SPHardwareDataType", "SPDisplaysDataType", "-json"], timeout=30)
    if result.returncode:
        return platform.processor() or "Apple Silicon (unverified)", [], "unverified"
    try:
        data = json.loads(result.stdout)
        hw = (data.get("SPHardwareDataType") or [{}])[0]
        displays = data.get("SPDisplaysDataType") or []
        chip = hw.get("chip_type") or hw.get("cpu_type") or platform.processor() or "unknown"
        gpus = [d.get("sppci_model", "unknown") for d in displays]
        metal = "supported" if any("metal" in str(d.get("sppci_metal_support", "")).lower() for d in displays) else "not reported"
        return chip, gpus, metal
    except (ValueError, AttributeError):
        return platform.processor() or "unknown", [], "unverified"


def loaded_local_models(lms):
    rows = command_json([lms, "ps", "--json"], "lms ps --json")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Loaded-model inventory schema unknown")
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


def effective_runtime(root, model):
    pref_path = root / "apps/bionic/.internal/backend-preferences-v2.json"
    index_path = root / "apps/bionic/.internal/internal-engine-index.json"
    try:
        prefs = json.loads(pref_path.read_text(encoding="utf-8"))
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "Bionic runtime selection files missing/unreadable"
    name = (prefs.get("formatDefaults") or {}).get("gguf")
    version = (prefs.get("versions") or {}).get(name) if name else None
    rows = index.get("json") if isinstance(index, dict) else None
    if not isinstance(name, str) or not isinstance(version, str) or not isinstance(rows, list):
        return None, "Bionic runtime selection schema unverified"
    matches = []
    for item in rows:
        manifest = item.get("manifest") if isinstance(item, dict) else None
        if not isinstance(manifest, dict):
            continue
        if manifest.get("name") == name and str(manifest.get("version")) == version \
                and (item.get("backendCompatibility") or {}).get("status") == "compatible" \
                and isinstance(item.get("dirPath"), str) and Path(item["dirPath"]).is_dir():
            matches.append(manifest.get("engine"))
    if len(matches) != 1:
        return None, "Effective Bionic engine missing, incompatible, or ambiguous"
    engine = matches[0]
    if not isinstance(engine, str):
        return None, "Effective Bionic engine type unrecognized"
    if engine.lower().startswith("llama.cpp"):
        return "llama.cpp", None
    return engine, None


def estimate(lms, model, context, gpu_ratio):
    command = [lms, "load", "--estimate-only", "--exact", "--local", model["path"], "-y",
               "--context-length", str(context), "--gpu", str(gpu_ratio)]
    result = run(command, timeout=25)
    text = result.stdout + result.stderr
    if result.returncode:
        return None, "estimate-only failed: " + " ".join(text.split())[:220]
    units = {"b": 1, "byte": 1, "bytes": 1, "kb": 1e3, "kib": 1024,
             "mb": 1e6, "mib": 1024**2, "gb": 1e9, "gib": GIB,
             "tb": 1e12, "tib": 1024**4}
    pattern = r"Estimated (Total Memory|GPU Memory):\s*([\d.,]+)\s*(bytes?|[KMGT]i?B)\b"
    values = {}
    for label, amount, unit in re.findall(pattern, text, re.I):
        values[label.lower()] = float(amount.replace(",", "")) * units[unit.lower()] / GIB
    if "total memory" not in values or "gpu memory" not in values:
        return None, "LM Studio did not report both total and GPU memory estimates"
    if values["total memory"] <= 0 or values["gpu memory"] < 0 or values["gpu memory"] > values["total memory"]:
        return None, "Estimator returned invalid unified-memory values"
    return (values["total memory"], values["gpu memory"]), None


def upsert(fields, key, value):
    if not isinstance(fields, list):
        raise ValueError("Unrecognized Bionic field list")
    matches = [i for i, item in enumerate(fields) if isinstance(item, dict) and item.get("key") == key]
    if not matches:
        fields.append({"key": key, "value": value})
    else:
        fields[matches[0]]["value"] = value
        for index in reversed(matches[1:]):
            del fields[index]


def write_config(target, proposal):
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target.with_name(target.name + f".{stamp}.bak") if target.exists() else None
    if backup:
        shutil.copy2(target, backup)
    temp = target.with_name(target.name + f".{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(proposal, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if json.loads(temp.read_text(encoding="utf-8")) != proposal:
            raise RuntimeError("Temporary config verification failed")
        os.replace(temp, target)
        if json.loads(target.read_text(encoding="utf-8")) != proposal:
            raise RuntimeError("Written config verification failed")
    except Exception:
        temp.unlink(missing_ok=True)
        if backup and backup.exists():
            shutil.copy2(backup, target)
        elif target.exists():
            target.unlink()
        raise
    return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write verified per-model Bionic defaults")
    parser.add_argument("--confirm", default="", help="must equal APPLY when --apply is used")
    parser.add_argument("--bionic-root", help="LM Studio data root (default: ~/.lmstudio)")
    parser.add_argument("--gpu-ratio", type=float, default=0.5, help="Metal offload ratio to estimate (0.0-1.0)")
    args = parser.parse_args()
    if sys.platform != "darwin":
        raise RuntimeError("This tuner targets macOS / Apple Silicon")
    if not 0 <= args.gpu_ratio <= 1:
        parser.error("--gpu-ratio must be between 0.0 and 1.0")
    if args.apply and args.confirm != "APPLY":
        raise RuntimeError("APPLY requires --confirm APPLY")
    home = Path.home()
    root = Path(args.bionic_root or os.environ.get("BIONIC_LMSTUDIO_HOME") or home / ".lmstudio").expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise RuntimeError("Bionic/LM Studio data root missing or not an absolute directory")
    lms = lms_binary(home)
    if not lms:
        raise RuntimeError("LM Studio lms CLI not found; set BIONIC_LMS_PATH")
    models, skipped = local_cache_models(root)
    if args.apply:
        loaded = loaded_local_models(lms)
        if loaded:
            raise RuntimeError("Unload local models before APPLY; this tuner never unloads models")
    total, available, budget = memory_info()
    chip, gpus, metal = hardware_info()
    version = run([lms, "--version"])
    report = {"computer": platform.node(), "os": platform.platform(), "chip": chip,
              "gpu": gpus, "metal": metal, "unifiedMemoryGiB": round(total, 2),
              "reclaimableMemoryEstimateGiB": round(available, 2),
              "modelBudgetGiB": round(budget, 2),
              "memoryModel": "Apple Silicon unified memory; GPU memory is part of total, not additive VRAM",
              "localModelCount": len(models), "skippedLocalRows": skipped,
              "modelSource": "Bionic local model-index-cache; deviceIdentifier=null; local device-backed paths",
              "lms": lms, "lmsVersion": version.stdout.strip() if version.returncode == 0 else "unknown",
              "bionicRoot": str(root), "mode": "apply" if args.apply else "read-only scan"}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    config_root = root / "apps/bionic/.internal/user-concrete-model-default-config"
    for model in models:
        label = model["variantKey"]
        runtime, runtime_error = effective_runtime(root, model)
        if runtime_error or runtime != "llama.cpp":
            print(f"SKIP {label}: {runtime_error or 'runtime=' + str(runtime) + ' not supported for writes'}")
            continue
        if model["selectedVariant"] != model["variantKey"]:
            print(f"SKIP {label}: exact selected variant is not verified")
            continue
        target = config_root / (model["path"] + ".json")
        if target.is_absolute() is False or ".." in Path(model["path"]).parts:
            print(f"SKIP {label}: unsafe config path")
            continue
        try:
            current = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {
                "preset": "", "operation": {"fields": []}, "load": {"fields": []}}
            if not isinstance(current, dict) or not isinstance(current.get("load"), dict) \
                    or not isinstance(current["load"].get("fields"), list):
                raise ValueError("unrecognized per-model config schema")
            contexts = [model["maxContextLength"]]
            contexts += [n for n in (32768, 16384, 8192, MIN_CONTEXT)
                         if MIN_CONTEXT <= n < model["maxContextLength"]]
            selected = None
            for context in contexts:
                memory, error = estimate(lms, model, context, args.gpu_ratio)
                if error:
                    raise RuntimeError(error)
                if memory[0] <= budget:
                    selected = (context, memory)
                    break
            if selected is None:
                print(f"UNSUITABLE {label}: no tested context fits unified memory budget {budget:.2f} GiB")
                continue
            context, (total_estimate, gpu_estimate) = selected
            proposal = copy.deepcopy(current)
            upsert(proposal["load"]["fields"], CONTEXT_KEY, context)
            upsert(proposal["load"]["fields"], AUTOFIT_KEY, False)
            upsert(proposal["load"]["fields"], OFFLOAD_KEY, args.gpu_ratio)
            changed = proposal != current
            print(f"{'CHANGE' if changed else 'OK'} {label}: context={context}, estimatedUnified={total_estimate:.2f} GiB, "
                  f"estimatedMetalShare={gpu_estimate:.2f} GiB, gpuRatio={args.gpu_ratio}, file={target}")
            if args.apply and changed:
                backup = write_config(target, proposal)
                print(f"  verified={target}" + (f" backup={backup}" if backup else ""))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"UNVERIFIED SKIP {label}: {exc}")
    print("No remote LM Link models are inspected or modified. Models take updated defaults on next load.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
