# Bionic Model Tuner — Windows host-only

## Active files

The Windows tool has one implementation: `bionic_model_tuner_windows.py`. Run `1 - SCAN Bionic Models.cmd` for a read-only scan, or `2 - APPLY Bionic Models.cmd` to apply verified local defaults. The APPLY launcher proceeds only when the exact text `APPLY` is entered. APPLY refuses to proceed while local models are loaded; unload them manually first.

The scanner reads the Bionic local model-index cache for model identity and config targets. It discovers GGUF files under cached model directories, configured `BIONIC_MODELS_DIR` / `LMSTUDIO_MODELS_DIR`, the Bionic data root, and bounded `models` folders found under the actual Bionic/LM Studio install reported by Windows process/registry data. It does not assume the application is installed on C:. Newly discovered GGUFs lacking a verified local cache identity are reported only; they are not estimated or modified.

`lms load --estimate-only` requires an accessible local Bionic/LM Studio service. A successful `lms ps --json` listing of remote LM Link instances does not prove the local service is available. If estimate-only reports no running local app, open Bionic locally and rerun SCAN. The scanner fails closed and never targets a remote model.

Requirements: Windows 10/11, Python 3, Bionic/LM Studio `lms.exe`. Optional environment variables: `BIONIC_LMS_PATH`, `BIONIC_LMSTUDIO_HOME`, `BIONIC_MODELS_DIR`, and `LMSTUDIO_MODELS_DIR`. You may pass `--bionic-root` and repeat `--scan-root`.
