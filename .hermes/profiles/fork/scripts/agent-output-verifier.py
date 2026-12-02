#!/usr/bin/env python3
'''Fork profile wrapper: delegates to hermes-scripts implementation.'''
import importlib.util
import os
import sys
from pathlib import Path

def _hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME", "").strip()
    p = Path(env) if env else Path.home() / ".hermes"
    if p.name != ".hermes" and p.parent.name == "profiles":
        return p.parent.parent
    return p

TARGET = _hermes_home() / "hermes-scripts" / "agent-output-verifier.py"
if not TARGET.exists():
    print("ERROR: target script missing: " + str(TARGET), file=sys.stderr)
    sys.exit(2)

_spec = importlib.util.spec_from_file_location("_fork_agent_output_verifier", TARGET)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

# Re-export public API for layer1 / import tests
for _n in dir(_mod):
    if not _n.startswith("_"):
        globals()[_n] = getattr(_mod, _n)

if __name__ == "__main__":
    sys.argv[0] = str(TARGET)
    raise SystemExit(_mod.main())
