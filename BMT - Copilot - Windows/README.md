# Bionic Model Tuner — Windows host-only

Windows-only tuner. It reads Bionic's local model-index cache and admits only local GGUF rows explicitly scoped to this device (`deviceIdentifier=null`). Other-device LM Link rows are never unloaded, estimated, or tuned.

## Scan

Run `1 - SCAN Bionic Models.cmd` with Bionic open and local models manually ejected. SCAN reports exact config targets, measures memory, and estimates candidate contexts without writing settings.

The estimator uses `lms load --estimate-only --local` and intentionally omits `--exact`, which can prevent Bionic from resolving indexed model aliases. Each candidate alias comes only from a verified local cache row, and SCAN verifies the CLI-reported model identity before accepting estimates. A mismatched model is rejected; it is never used for recommendations or writes.

## Apply

Review the SCAN report and run `2 - APPLY Bionic Models.cmd` with local models ejected. APPLY checks live memory, writes only eligible per-model JSON defaults, and verifies each write. Existing files are backed up. Settings apply on the model's next load.

The scripts never terminate Bionic or `lms.exe`, and do not automatically unload models. Remote LM Link instances are not targeted. If the CLI reports that it cannot reach Bionic, keep Bionic open and verify the same `lms` command works in the current Windows account before retrying.

Requirements: Windows 10/11, Python 3, Bionic/LM Studio with a working local `lms` CLI connection. Dedicated NVIDIA APPLY requires a verified single-device `nvidia-smi` reading. Unmatched GGUF files are report-only.
