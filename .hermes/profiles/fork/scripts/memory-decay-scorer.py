#!/usr/bin/env python3
"""Ebbinghaus retention scorer — fork profile wrapper.

Delegates to the canonical implementation in hermes-scripts so the fork
always runs the latest version including low_retention_scores output.
"""
import runpy
import sys
from pathlib import Path

_CANONICAL = Path('/var/home/rainbow/.hermes/hermes-scripts/memory-decay-scorer.py')
runpy.run_path(str(_CANONICAL), run_name='__main__')
