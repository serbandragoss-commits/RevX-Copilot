# Bionic Model Tuner — Windows host-only

Windows-only tuner. It reads Bionic's local model-index cache and admits only local GGUF rows explicitly scoped to this device (`deviceIdentifier=null`). Other-device LM Link rows are never unloaded, estimated, or tuned.

## Before SCAN

Open Bionic and manually eject/unload any locally loaded model in its Loaded Instances view. The SCAN script does not unload or terminate models. Keep Bionic open so the local `lms` service is available for estimate-only planning. Then run `1 - SCAN Bionic Models.cmd`.

SCAN reports the exact per-model JSON config path and current managed values, discovers eligible local GGUF models, measures available memory, and estimates candidate contexts. It does not write settings or alter loaded instances.

## Apply

Review the SCAN report. Manually eject local models in Bionic again if any were loaded since scanning, then run `2 - APPLY Bionic Models.cmd`. APPLY refuses to proceed if local models remain loaded, checks the live memory budget, writes only eligible per-model JSON defaults, and verifies each write. Existing files are backed up. Settings apply on the model's next load.

The scripts never terminate Bionic or `lms.exe`, and do not automatically unload models. Remote LM Link instances are not targeted. If the CLI reports that it cannot reach Bionic, keep Bionic open and verify the `lms` command works in the same Windows account before retrying.

Requirements: Windows 10/11, Python 3, Bionic/LM Studio with a working local `lms` CLI connection. Dedicated NVIDIA APPLY requires a verified single-device `nvidia-smi` reading. Unmatched GGUF files are report-only.
