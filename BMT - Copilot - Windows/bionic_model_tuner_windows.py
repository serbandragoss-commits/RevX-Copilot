#!/usr/bin/env python3
"""Bionic Windows tuner. SCAN is read-only; APPLY requires exact confirmation."""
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
RAM_RESERVE = 5.0


def run(command, timeout=30):
    return subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)


def lms_path(home):
    choices = []
    configured = os.environ.get("BIONIC_LMS_PATH")
    if configured:
        choices.append(Path(configured).expanduser())
    found = shutil.which("lms")
    if found:
        choices.append(Path(found))
    choices.extend((home / ".lmstudio/bin/lms.exe", home / ".cache/lm-studio/bin/lms.exe",
                    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LM Studio/bin/lms.exe"))
    return next((str(path) for path in choices if path.is_file()), None)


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


def bionic_install_dirs():
    """Use Windows process/Uninstall registry data; never assume Bionic is on C:."""
    if os.name != "nt":
        return []
    script = r"""
$ErrorActionPreference='SilentlyContinue'
$paths = @()
$paths += Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(Bionic|LM Studio)(\.exe)?$' } | ForEach-Object { $_.ExecutablePath }
$keys = @('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')
$paths += Get-ItemProperty $keys | Where-Object { $_.DisplayName -match 'Bionic|LM Studio' } | ForEach-Object { if ($_.InstallLocation) { $_.InstallLocation } elseif ($_.DisplayIcon) { $_.DisplayIcon -replace ',\d+$','' } }
@($paths | Where-Object { $_ } | Select-Object -Unique) | ConvertTo-Json -Compress
"""
    try:
        result = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], 15)
        if result.returncode:
            return []
        values = json.loads(result.stdout or "[]")
        if isinstance(values, str):
            values = [values]
        dirs = []
        for value in values:
            if isinstance(value, str):
                path = Path(value.strip('"')).expanduser()
                if path.suffix.lower() == ".exe":
                    path = path.parent
                if path.is_dir():
                    dirs.append(path.resolve())
        return dirs
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return []


def data_root(home):
    return Path(os.environ.get("BIONIC_LMSTUDIO_HOME", home / ".lmstudio")).expanduser().resolve()


def scan_cache(root):
    file = root / "apps/bionic/.internal/model-index-cache.json"
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read Bionic model index ({type(exc).__name__}): {file}") from exc
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Unrecognized Bionic model cache schema")
    models, skipped, seen_configs = [], [], set()
    for row in rows:
        if not isinstance(row, dict) or "deviceIdentifier" not in row:
            skipped.append("unknown device scope")
            continue
        # Do not inspect any other field of remote or unknown device rows.
        if row["deviceIdentifier"] is not None:
            continue
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory, identifier, context = (row.get("concreteModelDirAbsolutePath"),
                                          row.get("defaultIdentifier"), row.get("contextLength"))
        if not isinstance(directory, str) or not isinstance(identifier, str) or type(context) is not int or context < MIN_CONTEXT:
            skipped.append("local GGUF row missing directory, identifier, or valid context")
            continue
        if not is_fixed_directory(directory):
            skipped.append("local GGUF directory missing or not on a fixed drive")
            continue
        model_path = identifier.split("@", 1)[0]
        relative = Path(model_path)
        if not model_path or relative.is_absolute() or ".." in relative.parts or ":" in model_path:
            skipped.append("unsafe local GGUF identifier")
            continue
        config_key = model_path.replace("\\", "/").casefold()
        if config_key in seen_configs:
            skipped.append(f"duplicate config target skipped: {model_path}")
            continue
        seen_configs.add(config_key)
        aliases = []
        for key in ("path", "indexedModelIdentifier", "originalIndexedModelIdentifier",
                    "cacheIndexedModelIdentifier", "cacheOriginalIndexedModelIdentifier",
                    "cacheConcreteModelIndexedModelIdentifier", "defaultIdentifier"):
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


def model_search_roots(existing, root):
    """Collect configured/cache roots and bounded models folders under the actual app install."""
    home = Path.home()
    candidates = [Path(value).expanduser() for value in
                  (os.environ.get("BIONIC_MODELS_DIR", ""), os.environ.get("LMSTUDIO_MODELS_DIR", "")) if value]
    candidates += [root / "models", home / ".cache/lm-studio/models"]
    for name in ("LMSTUDIO_HOME", "BIONIC_LMSTUDIO_HOME"):
        value = os.environ.get(name)
        if value:
            candidates.append(Path(value).expanduser() / "models")
    for install in bionic_install_dirs():
        candidates.extend((install / "models", install / "resources/models"))
        # Search only a bounded app-install subtree for directories literally named models.
        visited = 0
        for current, dirs, _files in os.walk(install, onerror=lambda _error: None):
            base = Path(current)
            try:
                depth = len(base.relative_to(install).parts)
            except ValueError:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d.lower() not in {"cache", "logs", "locales", "crashpad", "gpu_cache", "code cache"}]
            if depth >= 5:
                dirs[:] = []
            visited += 1
            if visited > 3000:
                break
            candidates.extend(base / d for d in dirs if d.casefold() == "models")
    result, seen = [], set()
    for item in [*existing, *candidates]:
        try:
            path = Path(item).expanduser().resolve(strict=True)
            key = str(path).casefold()
            if path.is_dir() and key not in seen and is_fixed_directory(path):
                seen.add(key)
                result.append(path)
        except (OSError, ValueError, TypeError):
            continue
    return result


def discover_gguf(roots, root):
    found, skipped = set(), []
    for item in model_search_roots(roots, root):
        for current, dirs, files in os.walk(item, onerror=lambda _error: None):
            dirs[:] = [d for d in dirs if d.lower() not in {"windows", "$recycle.bin", "system volume information", "programdata"}]
            for name in files:
                if name.lower().endswith(".gguf"):
                    found.add(str(Path(current, name).resolve()))
    # Explicit roots that cannot be read are reported; all paths are normalized first.
    for value in roots:
        try:
            path = Path(value).expanduser()
            if not path.is_dir():
                skipped.append(f"ignored missing scan root: {value}")
        except (OSError, ValueError, TypeError):
            skipped.append(f"ignored invalid scan root: {value}")
    return sorted(found), skipped


def memory_status():
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                    ("totalPhys", ctypes.c_ulonglong), ("availPhys", ctypes.c_ulonglong),
                    ("totalPageFile", ctypes.c_ulonglong), ("availPageFile", ctypes.c_ulonglong),
                    ("totalVirtual", ctypes.c_ulonglong), ("availVirtual", ctypes.c_ulonglong),
                    ("availExtendedVirtual", ctypes.c_ulonglong)]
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
        if not isinstance(value, dict): return "unknown", []
        names = value.get("gpus") or []
        if isinstance(names, str): names = [names]
        return value.get("cpu") or "unknown", [str(x) for x in names if x]
    except (json.JSONDecodeError, TypeError):
        return "unknown", []


def nvidia_budget():
    exe = shutil.which("nvidia-smi")
    if not exe: return None
    result = run([exe, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"], 10)
    if result.returncode: return None
    try:
        rows = []
        for line in result.stdout.splitlines():
            name, total, free = [x.strip() for x in line.split(",")]
            total, free = int(total)/1024, int(free)/1024
            if total <= 0 or free < 0 or free > total: return None
            rows.append({"name": name, "budget": min(free*.85, total-1.0)})
        return rows[0] if len(rows) == 1 else None
    except (ValueError, TypeError):
        return None


def integrated_only(names):
    if any(re.search(r"nvidia|geforce|quadro|rtx|gtx", n, re.I) for n in names): return False
    return any(re.search(r"intel|arc|uhd|iris|radeon graphics|amd radeon", n, re.I) for n in names)


def loaded_local(lms):
    result = run([lms, "ps", "--json"], 15)
    if result.returncode: raise RuntimeError("Cannot verify loaded models; refusing APPLY")
    try: rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc: raise RuntimeError("Loaded-model inventory is invalid; refusing APPLY") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Loaded-model inventory schema unknown; refusing APPLY")
    local = []
    for row in rows:
        if "deviceIdentifier" not in row: raise RuntimeError("Loaded-model device scope unknown; refusing APPLY")
        if row["deviceIdentifier"] is None: local.append(row)
    return local


def estimate(lms, model, context, ratio):
    candidates = list(dict.fromkeys(x for x in model["estimatorPaths"] if isinstance(x, str) and x and ":" not in x))
    selected = model["selectedVariant"]
    candidates.sort(key=lambda x: (0 if x.casefold() == selected.casefold() else 1 if not x.lower().endswith(".gguf") else 2))
    accepted = {x.casefold() for x in model["acceptedModelNames"]}
    errors = []
    for candidate in candidates:
        result = run([lms, "load", "--estimate-only", "--local", candidate, "-y",
                      "--context-length", str(context), "--gpu", str(ratio)], 30)
        output = result.stdout + result.stderr
        if result.returncode:
            detail = " ".join(output.split())[:220]
            if re.search(r"model not found|no model found", output, re.I):
                errors.append(f"{candidate}: {detail}"); continue
            if re.search(r"no running LM Studio or Bionic app|failed to start or connect", output, re.I):
                return None, "Bionic/LM Studio local service is unavailable to estimate-only. Open the local Bionic app and rerun SCAN; remote-only lms ps output does not prove a local service is running. " + detail
            return None, f"estimate-only failed for {candidate}: {detail}"
        identity = re.search(r"^Model:\s*(.+?)\s*$", output, re.I | re.M)
        if not identity:
            errors.append(f"{candidate}: estimator omitted model identity"); continue
        if identity.group(1).strip().casefold() not in accepted:
            errors.append(f"{candidate}: unexpected resolved identity {identity.group(1).strip()!r}"); continue
        ctx = re.search(r"^Context Length:\s*([\d,]+)\s*$", output, re.I | re.M)
        if not ctx or int(ctx.group(1).replace(",", "")) != context:
            return None, "estimator context did not match request"
        units = {"b":1,"byte":1,"bytes":1,"kb":1e3,"kib":1024,"mb":1e6,"mib":1024**2,"gb":1e9,"gib":GIB,"tb":1e12,"tib":1024**4}
        values = {}
        for label, amount, unit in re.findall(r"Estimated (Total Memory|GPU Memory):\s*([\d.,]+)\s*(bytes?|[KMGT]i?B)\b", output, re.I):
            values[label.lower()] = float(amount.replace(",", ""))*units[unit.lower()]/GIB
        if "total memory" not in values or "gpu memory" not in values: return None, "total/GPU memory estimate missing"
        total, gpu = values["total memory"], values["gpu memory"]
        if total <= 0 or gpu < 0 or gpu > total: return None, "invalid memory estimate"
        return (total, gpu), None
    return None, "no verified local alias matched; " + (errors[-1] if errors else "no safe aliases")


def safe_config(config_root, model_path):
    rel = Path(model_path)
    if rel.is_absolute() or ".." in rel.parts or ":" in model_path: raise ValueError("unsafe model config path")
    target = config_root / (model_path + ".json")
    if not target.resolve().is_relative_to(config_root.resolve()): raise ValueError("config path escapes Bionic config directory")
    return target


def upsert(fields, key, value):
    matches = [i for i, item in enumerate(fields) if isinstance(item, dict) and item.get("key") == key]
    if not matches: fields.append({"key": key, "value": value})
    else:
        fields[matches[0]]["value"] = value
        for i in reversed(matches[1:]): del fields[i]


def atomic_write(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".bak") if target.exists() else None
    if backup: shutil.copy2(target, backup)
    temp = target.with_name(target.name + f".{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(data, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")
        if json.loads(temp.read_text(encoding="utf-8")) != data: raise RuntimeError("temporary config verification failed")
        os.replace(temp, target)
        if json.loads(target.read_text(encoding="utf-8")) != data: raise RuntimeError("written config verification failed")
    except Exception:
        temp.unlink(missing_ok=True)
        if backup: shutil.copy2(backup, target)
        elif target.exists(): target.unlink()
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
    if os.name != "nt": raise RuntimeError("Windows-only tuner")
    if args.apply and args.confirm != "APPLY": raise RuntimeError("APPLY requires --confirm APPLY")
    if not 0 <= args.gpu_ratio <= 1: parser.error("--gpu-ratio must be 0..1")
    home = Path.home()
    root = Path(args.bionic_root or os.environ.get("BIONIC_LMSTUDIO_HOME") or home/".lmstudio").expanduser()
    if not root.is_absolute() or not root.is_dir(): raise RuntimeError("Bionic data root missing; use --bionic-root or BIONIC_LMSTUDIO_HOME")
    lms = lms_path(home)
    if not lms: raise RuntimeError("lms.exe not found; set BIONIC_LMS_PATH")
    models, skipped = scan_cache(root)
    roots = list(args.scan_root) + [m["diskPath"] for m in models]
    discovered, discovery_skipped = discover_gguf(roots, root)
    model_dirs = [Path(m["diskPath"]).resolve() for m in models]
    unmatched = [p for p in discovered if not any(Path(p).resolve().is_relative_to(d) for d in model_dirs)]
    physical, available = memory_status()
    gpu, = (nvidia_budget(),)
    cpu, gpus = hardware()
    integrated = integrated_only(gpus)
    theoretical = max(0.0, physical-RAM_RESERVE)
    live = max(0.0, available-(3.0 if args.profile == "claw8" else 2.0))
    vram = None if integrated or gpu is None else gpu["budget"]
    if args.apply:
        if loaded_local(lms): raise RuntimeError("Unload local models manually before APPLY; tuner never unloads models")
        if not integrated and vram is None: raise RuntimeError("Dedicated GPU VRAM is unverified; refusing APPLY")
    host_budget = live if args.apply else theoretical
    report = {"computer":os.environ.get("COMPUTERNAME","unknown"),"os":"Windows","profile":args.profile,"cpu":cpu,"gpus":gpus,
              "physicalRamGiB":round(physical,2),"availableRamGiB":round(available,2),"ramReserveGiB":RAM_RESERVE,
              "theoreticalHostRamBudgetGiB":round(theoretical,2),"liveSafeHostRamBudgetGiB":round(live,2),
              "modelBudgetGiB":round(host_budget+(vram or 0),2),"dedicatedVramBudgetGiB":round(vram,2) if vram is not None else None,
              "integratedGpu":integrated,"fixedLocalDrives":fixed_volume_roots(),"localCachedModelCount":len(models),
              "discoveredGgufFiles":len(discovered),"discoveredButNotMatchedToBionicLocalCache":len(unmatched),
              "unmatchedGgufExamples":unmatched[:50],"skippedRows":skipped+discovery_skipped,
              "inventoryScope":"host-only; explicit deviceIdentifier=null cache rows","mode":"apply" if args.apply else "read-only scan"}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if unmatched: print("DISCOVERY ONLY: GGUF files without verified local Bionic cache identity are not estimated or tuned.")
    config_root = root / "apps/bionic/.internal/user-concrete-model-default-config"
    for model in models:
        try:
            target = safe_config(config_root, model["path"])
            try: current = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"preset":"","operation":{"fields":[]},"load":{"fields":[]}}
            except json.JSONDecodeError: raise ValueError("per-model config JSON is invalid")
            print(f"CONFIG path={target} exists={target.is_file()}")
            if not isinstance(current,dict) or not isinstance(current.get("load"),dict) or not isinstance(current["load"].get("fields"),list): raise ValueError("unrecognized per-model config schema")
            choices=sorted({min(model["maxContextLength"],c) for c in (model["maxContextLength"],32768,16384,8192,MIN_CONTEXT) if c>=MIN_CONTEXT},reverse=True)
            fit=None
            for context in choices:
                memory,error=estimate(lms,model,context,args.gpu_ratio)
                if error: raise RuntimeError(error)
                total,gpu_est=memory
                fits=(total<=host_budget) if integrated or vram is None else gpu_est<=vram and total-gpu_est<=host_budget
                if fits: fit=(context,total,gpu_est); break
            if fit is None: print(f"UNSUITABLE SKIP {model['variantKey']}: no tested context fits budget"); continue
            context,total,gpu_est=fit
            proposal=json.loads(json.dumps(current)); fields=proposal["load"]["fields"]
            upsert(fields,CONTEXT_KEY,context); upsert(fields,AUTOFIT_KEY,False); upsert(fields,OFFLOAD_KEY,args.gpu_ratio)
            changed=proposal!=current
            print(f"{'CHANGE' if changed else 'OK'} {model['variantKey']}: context={context}, total={total:.2f} GiB, GPU-estimate={gpu_est:.2f} GiB, ratio={args.gpu_ratio}")
            if args.apply and changed:
                backup=atomic_write(target,proposal); print(f"APPLY verified={target}"+(f" backup={backup}" if backup else ""))
        except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired) as exc:
            print(f"UNVERIFIED SKIP {model['variantKey']}: {exc}")
    print("No remote LM Link models were inspected, loaded, unloaded, or modified.")
    print("SCAN is read-only. APPLY requires exact APPLY confirmation and no loaded local models.")


if __name__ == "__main__":
    try: main()
    except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}",file=sys.stderr); sys.exit(1)
