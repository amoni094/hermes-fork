#!/usr/bin/env python3
"""MCP least-privilege auditor — fork profile wrapper.

Delegates to the canonical implementation in hermes-scripts so the fork
always runs the latest version including JSON findings output.
"""
import runpy
import sys
from pathlib import Path

_CANONICAL = Path('/var/home/rainbow/.hermes/hermes-scripts/mcp-privilege-audit.py')
runpy.run_path(str(_CANONICAL), run_name='__main__')
