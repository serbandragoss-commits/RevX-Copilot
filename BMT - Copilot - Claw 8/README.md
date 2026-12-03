# Bionic Model Tuner — MSI Claw 8 profile

This folder provides a separate launcher/profile for the MSI Claw 8 AI+ A2VMX, which is a Windows handheld with 32 GiB shared LPDDR5x memory and integrated Intel Arc graphics. It reuses the host-only Windows tuner; no device-specific hardware is assumed to be attached to a network, and no LM Link peer is queried.

Run `1 - SCAN Claw 8.cmd` for a read-only scan. Run `2 - APPLY Claw 8.cmd` only after reviewing results and unloading local models. The Claw profile caps the model budget at 16 GiB and reserves at least 3 GiB of current headroom for Windows and handheld workloads. Integrated GPU memory is part of shared system RAM and is never counted as extra VRAM. It does not modify power plans, battery profiles, fan curves, or gaming settings.

This targets the A2VMX family profile; detected CPU/GPU/memory from Windows are reported. Hardware variants and current memory headroom may differ. The script only estimates and applies verified local GGUF/llama.cpp settings; unverified model/runtime cases are skipped.

Requirements and local-only scope are documented in `../BMT - Copilot - Windows/README.md`.
