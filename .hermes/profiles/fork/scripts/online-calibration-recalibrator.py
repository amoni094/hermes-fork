#!/usr/bin/env python3
"""ORCA: test-time conformal recalibration for skill routing.

Reads calibration-log.jsonl, estimates rolling-window coverage, and emits a
scale factor when empirical accuracy falls more than 0.1 below predicted
confidence.

Usage:
  python3 online-calibration-recalibrator.py
  python3 online-calibration-recalibrator.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

LOG_PATH = _hermes_root / "cache" / "calibration-log.jsonl"
SIGNAL_PATH = _hermes_root / "cache" / "calibration-recal-signal.json"
WINDOW = 100
GAP = 0.1


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _clip01(x: float) -> float:
    if x != x:  # NaN
        return 0.0
    return max(0.0, min(1.0, float(x)))


def _as_bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes"):
            return True
        if s in ("false", "0", "no"):
            return False
    return None


def load_entries(log_path: Path) -> list[tuple[float, bool]]:
    """Return (predicted_confidence, correct) pairs; skip malformed lines."""
    if not log_path.exists():
        return []
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[tuple[float, bool]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if "predicted_confidence" not in row:
            continue
        label = row["correct"] if "correct" in row else row.get("actual_outcome")
        if label is None:
            continue
        try:
            conf = float(row["predicted_confidence"])
        except (TypeError, ValueError):
            continue
        correct = _as_bool(label)
        if correct is None:
            continue
        out.append((_clip01(conf), correct))
    return out


def compute_window(entries: list[tuple[float, bool]], window: int = WINDOW) -> dict:
    sample = entries[-window:] if window > 0 else entries
    n = len(sample)
    if n == 0:
        return {
            "n_samples": 0,
            "window_accuracy": None,
            "window_confidence": None,
            "scale_factor": None,
            "recalibrate": None,
            "error": "empty_window",
        }
    acc = sum(1.0 if c else 0.0 for _, c in sample) / n
    conf = sum(p for p, _ in sample) / n
    acc = _clip01(acc)
    conf = _clip01(conf)
    recalibrate = acc < (conf - GAP)
    if recalibrate and conf > 0.0:
        scale = acc / conf
    else:
        scale = 1.0
    if scale != scale or scale < 0.0:
        scale = 0.0
    return {
        "n_samples": n,
        "window_accuracy": acc,
        "window_confidence": conf,
        "scale_factor": scale,
        "recalibrate": recalibrate,
    }


def emit_signal(stats: dict, dest: Path) -> dict:
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "scale_factor": stats["scale_factor"],
        "window_accuracy": stats["window_accuracy"],
        "window_confidence": stats["window_confidence"],
        "n_samples": stats["n_samples"],
    }
    if stats.get("error"):
        payload["error"] = stats["error"]
        payload["recalibrate"] = None
    _atomic_write_json(dest, payload)
    return payload


def run(log_path: Path = LOG_PATH, signal_path: Path = SIGNAL_PATH) -> dict:
    entries = load_entries(log_path)
    stats = compute_window(entries)
    return emit_signal(stats, signal_path)


def self_test() -> dict:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        log = td_path / "calibration-log.jsonl"
        sig = td_path / "calibration-recal-signal.json"
        # 100 overconfident predictions: conf=0.95, correct=False → acc=0.0
        lines = [
            json.dumps({"predicted_confidence": 0.95, "correct": False})
            for _ in range(100)
        ]
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        payload = run(log, sig)
        if payload["scale_factor"] >= 1.0:
            failures.append(f"expected scale_factor<1, got {payload['scale_factor']}")
        if not sig.exists():
            failures.append("signal file not written")
        else:
            data = json.loads(sig.read_text(encoding="utf-8"))
            if data["scale_factor"] >= 1.0:
                failures.append(f"file scale_factor={data['scale_factor']}")
            if data["n_samples"] != 100:
                failures.append(f"n_samples={data['n_samples']}")
            if data["window_accuracy"] != 0.0:
                failures.append(f"accuracy={data['window_accuracy']}")
        # missing log
        missing = run(td_path / "nope.jsonl", td_path / "sig2.json")
        if missing.get("n_samples") != 0 or missing.get("error") != "empty_window":
            failures.append(f"missing-log: {missing}")
        # malformed JSON skipped
        bad = td_path / "bad.jsonl"
        bad.write_text("{not json\n" + json.dumps({"predicted_confidence": 0.9, "correct": True}) + "\n", encoding="utf-8")
        stats = compute_window(load_entries(bad))
        if stats["n_samples"] != 1:
            failures.append(f"malformed skip: {stats}")
        # well-calibrated → scale 1.0
        good = td_path / "good.jsonl"
        good.write_text(
            "\n".join(json.dumps({"predicted_confidence": 0.8, "correct": True}) for _ in range(50))
            + "\n",
            encoding="utf-8",
        )
        g = compute_window(load_entries(good))
        if g["scale_factor"] != 1.0 or g["recalibrate"]:
            failures.append(f"well-calibrated: {g}")
        # formula check: 20/100 correct, conf=0.9 → acc=0.2 < 0.8 → scale=0.2/0.9
        mixed = [(0.9, False)] * 80 + [(0.9, True)] * 20
        m = compute_window(mixed)
        expected = 0.2 / 0.9
        if abs(m["scale_factor"] - expected) > 1e-9:
            failures.append(f"scale formula {m['scale_factor']} != {expected}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="ORCA conformal recalibration")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        payload = run()
        print(json.dumps(payload))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
