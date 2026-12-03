# Bionic Model Tuner — Windows host-only

Windows-only tuner. It reads Bionic's local model-index cache and admits only local GGUF rows explicitly scoped to this device (`deviceIdentifier=null`). Other-device LM Link rows are never unloaded, estimated, or tuned.

## Scan

Run `1 - SCAN Bionic Models.cmd`. Scan reports the exact per-model JSON config path and current managed values, unloads loaded model instances only when their CLI identity exactly matches an eligible local cache row, verifies they are unloaded, then takes memory readings and runs estimate-only planning. It does not write settings.

## Apply

Review the scan report and run `2 - APPLY Bionic Models.cmd`. Apply performs the same verified local-only unload, checks the live memory budget, writes only eligible per-model JSON defaults, and verifies each write. Existing files are backed up. Settings apply on the model's next load.

The scripts keep the Bionic/LM Studio UI open. They discover an `lms.exe` that can connect to the running app; if none can connect, they stop without killing processes or guessing. Set `BIONIC_LMS_PATH` to the CLI bundled with Bionic if it is installed outside standard locations.

Requirements: Windows 10/11, Python 3, Bionic/LM Studio, and a working local `lms` CLI connection. Dedicated NVIDIA APPLY requires a verified single-device `nvidia-smi` reading. Unmatched GGUF files are report-only.
