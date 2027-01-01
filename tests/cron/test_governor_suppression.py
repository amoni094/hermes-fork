"""Fail-open laptop cron governor skip check."""
from __future__ import annotations

import json
import time

from cron.governor_suppression import MAX_AGE_SECONDS, suppression_reason


def _write(path, payload, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        import os
        os.utime(path, (mtime, mtime))


def test_missing_file_fail_open(tmp_path):
    assert suppression_reason("job-a", home=tmp_path) is None


def test_fresh_suppressed_returns_reason(tmp_path):
    _write(
        tmp_path / "cache" / "governor-suppressed.json",
        {"ts": "2027-01-01T00:00:00+00:00", "suppressed": ["job-a"], "reasons": {"job-a": "on_battery"}},
    )
    assert suppression_reason("job-a", home=tmp_path) == "on_battery"


def test_fresh_suppressed_default_reason(tmp_path):
    _write(tmp_path / "cache" / "governor-suppressed.json", {"suppressed": ["job-a"]})
    assert suppression_reason("job-a", home=tmp_path) == "governor_suppressed"


def test_unlisted_job_not_skipped(tmp_path):
    _write(tmp_path / "cache" / "governor-suppressed.json", {"suppressed": ["job-a"]})
    assert suppression_reason("job-b", home=tmp_path) is None


def test_stale_file_fail_open(tmp_path):
    path = tmp_path / "cache" / "governor-suppressed.json"
    _write(path, {"suppressed": ["job-a"], "reasons": {"job-a": "on_battery"}})
    stale = time.time() - MAX_AGE_SECONDS - 5
    _write(path, {"suppressed": ["job-a"], "reasons": {"job-a": "on_battery"}}, mtime=stale)
    assert suppression_reason("job-a", home=tmp_path) is None


def test_malformed_json_fail_open(tmp_path):
    path = tmp_path / "cache" / "governor-suppressed.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert suppression_reason("job-a", home=tmp_path) is None


def test_empty_job_id_fail_open(tmp_path):
    _write(tmp_path / "cache" / "governor-suppressed.json", {"suppressed": [""]})
    assert suppression_reason("", home=tmp_path) is None


def test_reasons_dict_without_list(tmp_path):
    _write(tmp_path / "cache" / "governor-suppressed.json", {"reasons": {"job-a": "load"}})
    assert suppression_reason("job-a", home=tmp_path) == "load"
