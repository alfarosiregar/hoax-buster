"""Kalibrasi confidence dari hasil evaluasi berlabel."""

import json
import os
import time

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibration.json")
# Bucket di bawah jumlah ini terlalu bising untuk menggeser confidence
MIN_SAMPLES = 30
_cache = {"mtime": 0.0, "data": {}}


def _load() -> dict:
    try:
        mtime = os.path.getmtime(_PATH)
    except OSError:
        return {}
    if mtime != _cache["mtime"]:
        try:
            with open(_PATH, encoding="utf-8") as handle:
                _cache["data"] = json.load(handle).get("buckets", {})
        except (OSError, json.JSONDecodeError):
            _cache["data"] = {}
        _cache["mtime"] = mtime
    return _cache["data"]


def calibrate(confidence: int) -> int:
    """Campur confidence model dengan akurasi historis pada bucket yang sama."""
    buckets = _load()
    if not buckets:
        return confidence
    bucket = str(min(int(confidence // 10) * 10, 90))
    observed = buckets.get(bucket)
    if not observed or observed.get("samples", 0) < MIN_SAMPLES:
        return confidence
    accuracy = max(0.0, min(1.0, float(observed.get("accuracy", 0)))) * 100
    return int(round(0.5 * confidence + 0.5 * accuracy))


def write_calibration(rows: list) -> dict:
    """Bangun calibration.json dari baris evaluasi (expected vs predicted)."""
    buckets = {}
    for row in rows:
        if row.get("predicted") == "unverified" or row.get("verified") is False:
            continue
        # Pakai confidence mentah agar hasil kalibrasi lama tidak dikalibrasi ulang
        confidence = int(row.get("confidence_raw", row.get("confidence", 0)) or 0)
        bucket = str(min(confidence // 10 * 10, 90))
        entry = buckets.setdefault(bucket, {"samples": 0, "correct": 0})
        entry["samples"] += 1
        if row.get("predicted") == row.get("expected"):
            entry["correct"] += 1

    for entry in buckets.values():
        entry["accuracy"] = round(entry["correct"] / max(entry["samples"], 1), 3)

    # Hanya bucket dengan sampel cukup yang boleh memengaruhi keluaran
    buckets = {bucket: entry for bucket, entry in buckets.items() if entry["samples"] >= MIN_SAMPLES}

    payload = {"generated_at": int(time.time()), "min_samples": MIN_SAMPLES, "buckets": buckets}
    with open(_PATH, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    return payload
