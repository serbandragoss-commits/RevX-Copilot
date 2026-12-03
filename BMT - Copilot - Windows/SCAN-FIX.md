## Scan compatibility update (2026-12-03)

The original Windows scan required `path` and `indexedModelIdentifier` in every local cache entry, which can reject valid Bionic local rows. The launchers now use `bionic_model_tuner_windows_localfix.py`: it treats only an explicit `deviceIdentifier: null` row as local, then independently verifies its GGUF metadata and concrete model directory on a fixed local volume. It gets scan roots directly from these verified local cache rows, so custom model storage directories such as `D:\LMStudio\models` are covered automatically. Rows with non-null or unknown device scope are not admitted. GGUF files found without a matching verified local Bionic cache row remain discovery-only.

The updated scanner is intended to address `ambiguous local identity` and the missed custom model directory in the first report. Please run SCAN again and review its report; do not run APPLY until the inventory and model estimates look correct.
