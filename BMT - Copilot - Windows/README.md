# Bionic Model Tuner — Windows host-only

## Active files

This folder has one implementation: `bionic_model_tuner_windows.py`; the two `.cmd` files call it directly. `1 - SCAN Bionic Models.cmd` is read-only. `2 - APPLY Bionic Models.cmd` runs only after the user types the exact uppercase text `APPLY`. APPLY refuses to proceed if local models are loaded; unload them manually first.

## Model discovery and identity

The tuner reads Bionic's local model-index cache to establish model identity and the safe Bionic per-model configuration target. It searches GGUF files beneath cached model directories, configured `BIONIC_MODELS_DIR` / `LMSTUDIO_MODELS_DIR`, the Bionic data root, and bounded `models` directories found under Windows-reported Bionic/LM Studio installation locations. It does not assume the app is installed on C:. Use repeatable `--scan-root` arguments or the environment variables for a custom model directory that is not discovered automatically.

A discovered GGUF that has no verified local Bionic cache identity is reported as discovery-only. It is intentionally not estimated or modified: a disk filename alone does not establish the model key or Bionic config path. Open/import the model in Bionic so its local index has a verified row before expecting it to be tunable. The scanner must not invent a config target for an unindexed model.

## Local estimator service

`lms load --estimate-only` requires an accessible local Bionic/LM Studio service. `lms ps --json` can show remote LM Link models and does not prove a local estimator service is running. If estimate-only reports that no local Bionic/LM Studio app is running, open Bionic on this machine and rerun SCAN. The scanner does not start a daemon or contact a remote device; it reports the model as unverified and does not apply its settings.

## Requirements

Windows 10/11, Python 3, and Bionic/LM Studio `lms.exe`. Optional environment variables: `BIONIC_LMS_PATH`, `BIONIC_LMSTUDIO_HOME`, `BIONIC_MODELS_DIR`, and `LMSTUDIO_MODELS_DIR`. You may also pass `--bionic-root` and repeat `--scan-root`.
