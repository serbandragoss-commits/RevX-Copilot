#!/usr/bin/env python3
"""Compatibility overlay for local Bionic cache variants with null device IDs.

The first Windows tuner build over-constrained local cache rows by requiring
path and indexedModelIdentifier fields that are not present in every Bionic
cache schema. This overlay considers a row local only when deviceIdentifier is
explicitly null AND its concrete model directory resolves to a fixed local
volume and its exact model identifier is safe. Non-null/unknown device scope
is always rejected. No LM Link peer is queried.
"""
import json
import os
import re
import sys
from pathlib import Path

import bionic_model_tuner_windows as tuner


def _data_root():
    root = os.environ.get("BIONIC_LMSTUDIO_HOME") or str(Path.home() / ".lmstudio")
    args = sys.argv[1:]
    for i, arg in enumerate(args):
        if arg == "--bionic-root" and i + 1 < len(args):
            root = args[i + 1]
        elif arg.startswith("--bionic-root="):
            root = arg.split("=", 1)[1]
    return Path(root).expanduser()


def _read_local_rows(root):
    cache = json.loads((root / "apps/bionic/.internal/model-index-cache.json").read_text(encoding="utf-8"))
    rows = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("Unrecognized Bionic model cache schema")
    local = []
    for row in rows:
        if not isinstance(row, dict) or "deviceIdentifier" not in row:
            continue
        # First and only remote classification check: never inspect remote identity/path fields.
        if row["deviceIdentifier"] is not None:
            continue
        local.append(row)
    return local


def scan_cache(root):
    try:
        rows = _read_local_rows(root)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Bionic local cache unavailable or unrecognized ({type(exc).__name__})") from exc
    models, skipped = [], []
    for row in rows:
        if row.get("domain") != "llm" or row.get("format") != "gguf":
            continue
        directory = row.get("concreteModelDirAbsolutePath")
        identifier = row.get("defaultIdentifier")
        context = row.get("contextLength")
        if not isinstance(directory, str) or not isinstance(identifier, str) \
                or type(context) is not int or context < tuner.MIN_CONTEXT:
            skipped.append("local GGUF row missing directory, identifier, or context metadata")
            continue
        if not tuner.is_on_fixed_volume(directory):
            skipped.append("local GGUF directory missing or not on a fixed local drive")
            continue
        model_path = identifier.split("@", 1)[0]
        relative = Path(model_path)
        if not model_path or relative.is_absolute() or ".." in relative.parts or ":" in model_path:
            skipped.append("unsafe local GGUF identifier")
            continue
        models.append({"path": model_path, "variantKey": identifier,
                       "maxContextLength": context, "format": "gguf",
                       "diskPath": str(Path(directory).resolve()),
                       "selectedVariant": identifier,
                       "indexedModelIdentifier": row.get("indexedModelIdentifier")})
    return models, skipped


def discover_gguf(roots):
    """Search actual Bionic local model directories plus explicit scan roots."""
    candidate_roots = []
    for value in roots:
        try:
            path = Path(value)
            if path.is_dir() and tuner.is_on_fixed_volume(str(path)):
                candidate_roots.append(path.resolve())
        except (OSError, ValueError):
            continue
    for row in _read_local_rows(_data_root()):
        directory = row.get("concreteModelDirAbsolutePath")
        if isinstance(directory, str) and tuner.is_on_fixed_volume(directory):
            candidate_roots.append(Path(directory).resolve())
    found = set()
    for base in set(candidate_roots):
        for current, dirs, files in os.walk(base, onerror=lambda _error: None):
            dirs[:] = [d for d in dirs if d.lower() not in {
                "windows", "$recycle.bin", "system volume information", "programdata"}]
            for name in files:
                if name.lower().endswith(".gguf"):
                    found.add(str(Path(current, name)))
    return sorted(found), []


def hardware():
    powershell = r"$c=(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name); $g=@(Get-CimInstance Win32_VideoController | ForEach-Object {$_.Name}); @{cpu=$c;gpus=$g} | ConvertTo-Json -Compress"
    result = tuner.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", powershell], timeout=20)
    if result.returncode:
        return "unknown", []
    try:
        data = json.loads(result.stdout)
        if isinstance(data, dict):
            return data.get("cpu") or "unknown", data.get("gpus") or []
    except json.JSONDecodeError:
        pass
    return "unknown", []


tuner.scan_cache = scan_cache
tuner.discover_gguf = discover_gguf
tuner.hardware = hardware

if __name__ == "__main__":
    try:
        tuner.main()
    except (OSError, ValueError, RuntimeError, tuner.subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
