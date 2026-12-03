# Bionic Model Tuner — Windows host-only

Separate Windows implementation; the existing macOS files are untouched. It runs only on the current Windows host. It does not connect to, discover, query, load, or tune other LM Link devices.

## Scan

Run `1 - SCAN Bionic Models.cmd`. Scan is read-only. It reads Bionic's local model-index cache and admits only local GGUF rows whose `deviceIdentifier` is null, whose model directory exists on a fixed local drive, and whose identity is unambiguous. It checks all fixed disks for conventional folders and accepts extra locations through repeatable `--scan-root` arguments. Example:

```cmd
"1 - SCAN Bionic Models.cmd" --scan-root "D:\AI\Models" --scan-root "E:\LM Studio"
```

GGUF files discovered outside an eligible Bionic local-cache record are reported as discovery-only and are not estimated or changed: a file path alone is insufficient to prove Bionic's exact local model identity/config target.

## Apply

Review the report, unload local models yourself, then run `2 - APPLY Bionic Models.cmd`. It requires typing `APPLY`, verifies no local model is loaded, requires an understood local inventory/config schema and a successful exact `lms load --estimate-only --local` estimate, backs up changed JSON, verifies the write, and restores on failure. No global settings, guardrails, sampling, concurrency, or remote device settings are changed. Settings apply at next model load.

For dedicated NVIDIA GPUs, a verified single-device `nvidia-smi` reading is required for APPLY. For integrated GPUs, the GPU estimate is treated as part of system RAM, not added as separate VRAM. Ambiguous multi-GPU and unverified cases fail closed.

Requirements: Windows 10/11, Python 3, Bionic/LM Studio `lms.exe`. Set `BIONIC_LMS_PATH` or pass `--bionic-root` if installed outside defaults.
