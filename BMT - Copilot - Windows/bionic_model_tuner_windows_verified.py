#!/usr/bin/env python3
"""Deprecated compatibility entry point; all implementation lives in bionic_model_tuner_windows.py."""
import runpy
from pathlib import Path
runpy.run_path(str(Path(__file__).with_name("bionic_model_tuner_windows.py")), run_name="__main__")
