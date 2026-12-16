"""Load the repo root as an importable package for tests.

The plugin root layout is the KiraAI plugin layout: main.py, bridge/, jev/...
live at the repository root. Tests import it under a synthetic package name
so relative imports inside main.py keep working regardless of the checkout
directory name.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = "jev_game_plugin"

if PKG not in sys.modules:
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(ROOT)]
    pkg.__package__ = PKG
    sys.modules[PKG] = pkg
