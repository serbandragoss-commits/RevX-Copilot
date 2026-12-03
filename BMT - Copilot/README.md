# Bionic Model Tuner — macOS / Apple Silicon

Initial macOS implementation for the iMac M4. The Python tool defaults to a read-only scan and uses Bionic's local model-index cache. Rows with a non-null `deviceIdentifier` (LM Link devices) are discarded before model identity or path fields are read. Only GGUF models with a confirmed local Bionic cache row and a model directory on a `/dev/...` filesystem are considered.

## Requirements

- macOS on Apple Silicon; Python 3 (no third-party Python packages).
- LM Studio/Bionic installed with its `lms` CLI and local model cache.
- The CLI's `load --estimate-only` output must include total and GPU memory estimates for recommendations or APPLY.

## Scan

From this directory, run:

```sh
bash "1 - SCAN Bionic Models.command"
```

Or invoke Python directly:

```sh
python3 bionic_model_tuner_macos.py
```

The report is written beside the script as `Bionic_Model_Tuner_Last_Scan.txt`. The scan does not load or unload models and does not change settings.

## Apply

Review the scan first, close workloads, and unload local models yourself. Then run:

```sh
bash "2 - APPLY Bionic Models.command"
```

The script requires typing `APPLY`. It only writes per-model defaults when the effective Bionic engine is verified as `llama.cpp`, the model and config schemas are understood, and LM Studio's estimate-only command produces valid estimates. It backs up existing JSON and verifies the write. It never changes global guardrails or unloads models. MLX, unknown engines, ambiguous inventory, unsupported output, and models that do not fit are skipped.

The Apple Silicon GPU does not have separate VRAM: Metal uses the Mac's unified memory. The tuner therefore budgets total estimated model memory against system headroom; the reported GPU estimate is a portion of that same pool and is not added as extra memory.

## Important limitations

- This is an initial implementation based on the sample Windows script and Bionic cache/config schema. Inspect the read-only report and verify compatibility with the installed Bionic/LM Studio version before applying.
- The first version only applies GGUF models using a verified `llama.cpp` engine. It does not configure MLX models, change sampling parameters, or tune concurrency.
- Memory headroom is a best-effort macOS `vm_stat` estimate. Leave other applications closed for the most reliable estimate.
- If Bionic data is outside `~/.lmstudio`, pass `--bionic-root "/absolute/path"` to the Python script. If `lms` is not discoverable, set `BIONIC_LMS_PATH` to its full path.
