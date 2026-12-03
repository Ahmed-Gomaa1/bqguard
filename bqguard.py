"""Zero-setup local entrypoint for running bqguard without setting PYTHONPATH."""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = str(Path(__file__).resolve().parent / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from bqguard.cli import main

if __name__ == "__main__":
    main()
