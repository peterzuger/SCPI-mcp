#!/usr/bin/env python
"""Storage and analysis of captured waveforms."""

import csv
import itertools
import json
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
# peak to peak in resolution steps below which a trace is taken as noise
MIN_SIGNAL_STEPS = 8


class CaptureError(Exception):
    pass


def summarize(
    values: list[float], x_increment: float, y_increment: Optional[float] = None
) -> dict[str, Any]:
    """Basic statistics and a frequency estimate of a waveform.

    `y_increment` is the resolution of the values, if known.
    """
    n = len(values)
    if n == 0:
        return {"points": 0}
    lo, hi = min(values), max(values)
    mean = math.fsum(values) / n
    rms = math.sqrt(math.fsum(v * v for v in values) / n)
    ac_rms = math.sqrt(max(rms * rms - mean * mean, 0.0))
    summary = {
        "points": n,
        "duration": n * x_increment,
        "min": lo,
        "max": hi,
        "peak_to_peak": hi - lo,
        "mean": mean,
        "rms": rms,
        "ac_rms": ac_rms,
    }
    summary.update(_periodicity(values, x_increment, y_increment, lo, hi))
    return summary


def _periodicity(values, x_increment, y_increment, lo, hi) -> dict[str, Any]:
    """Estimate frequency and duty cycle from mid level crossings.

    A hysteresis of 10% of the peak to peak value keeps noise from being
    counted as crossings, and a level only counts if the next sample confirms
    it: peak detect data alternate between minimum and maximum for one sample
    at an edge. A trace of only a few resolution steps (e.g. the noise of an
    open input) has no frequency.
    """
    if hi - lo <= 0:
        return {}
    if y_increment and hi - lo < MIN_SIGNAL_STEPS * y_increment:
        return {
            "frequency": None,
            "note": "no signal, peak to peak is only "
            f"{round((hi - lo) / y_increment)} resolution steps",
        }
    mid = (hi + lo) / 2
    band = (hi - lo) * 0.1
    state = None
    rising, falling = [], []
    for i, v in enumerate(values):
        following = values[i + 1] if i + 1 < len(values) else v
        if v > mid + band and following > mid - band:
            if state is False:
                rising.append(i)
            state = True
        elif v < mid - band and following < mid + band:
            if state is True:
                falling.append(i)
            state = False
    edges = max(rising, falling, key=len)
    if len(edges) < 2:
        return {"frequency": None, "note": "less than one full period captured"}
    first, last = edges[0], edges[-1]
    crossings = [_crossing(values, i, mid) for i in (first, last)]
    period = (crossings[1] - crossings[0]) / (len(edges) - 1) * x_increment
    high = sum(1 for v in values[first:last] if v > mid)
    return {
        "frequency": 1 / period,
        "period": period,
        "duty_cycle": 100 * high / (last - first),
        "periods_measured": len(edges) - 1,
    }


def _crossing(values: list[float], i: int, mid: float) -> float:
    """Return the interpolated sample position where the edge ending at `i`
    crossed `mid`."""
    above = values[i] > mid
    j = i
    while j > 0 and (values[j - 1] > mid) == above:
        j -= 1
    if j == 0:
        return float(i)
    a, b = values[j - 1], values[j]
    return j - 1 + (mid - a) / (b - a) if b != a else float(j)


def decimate(
    times: list[float], values: list[float], max_points: int
) -> list[list[float]]:
    """Reduce to at most `max_points` [time, value] pairs keeping peaks.

    Each bucket contributes its minimum and maximum sample, so spikes and
    glitches survive the reduction.
    """
    n = len(values)
    if n <= max_points:
        return [[t, v] for t, v in zip(times, values)]
    buckets = max(max_points // 2, 1)
    size = n / buckets
    result = []
    for b in range(buckets):
        start, stop = int(b * size), int((b + 1) * size)
        if start >= stop:
            continue
        chunk = range(start, stop)
        i_min = min(chunk, key=values.__getitem__)
        i_max = max(chunk, key=values.__getitem__)
        for i in sorted({i_min, i_max}):
            result.append([times[i], values[i]])
    return result


class CaptureStore:
    """Captures stored as <id>.csv (time,value) and <id>.json (metadata)."""

    def __init__(self, directory: str | Path, keep: int = 100):
        self.directory = Path(directory)
        self.keep = keep
        self._lock = threading.Lock()
        self._counter = itertools.count()

    def _path(self, capture_id: str, suffix: str) -> Path:
        if not ID_PATTERN.match(capture_id):
            raise CaptureError(f"invalid capture id {capture_id!r}")
        return self.directory / f"{capture_id}{suffix}"

    def save(self, instrument: str, waveform) -> dict[str, Any]:
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            capture_id = f"{instrument}-{stamp}-{next(self._counter)}"
            y_increment = getattr(waveform, "y_increment", None)
            meta = {
                "id": capture_id,
                "instrument": instrument,
                "source": waveform.source,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "x_increment": waveform.x_increment,
                "x_origin": waveform.x_origin,
                "x_unit": waveform.x_unit,
                "y_unit": waveform.y_unit,
                "y_increment": y_increment,
                "summary": summarize(
                    waveform.values, waveform.x_increment, y_increment
                ),
            }
            with open(self._path(capture_id, ".csv"), "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([f"time_{waveform.x_unit}", f"value_{waveform.y_unit}"])
                for t, v in zip(waveform.times(), waveform.values):
                    writer.writerow([f"{t:.9g}", f"{v:.9g}"])
            self._path(capture_id, ".json").write_text(json.dumps(meta, indent=1))
            self._prune()
            return meta

    def _prune(self):
        metas = sorted(self.directory.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for path in metas[: max(len(metas) - self.keep, 0)]:
            path.unlink(missing_ok=True)
            path.with_suffix(".csv").unlink(missing_ok=True)

    def list(self) -> list[dict[str, Any]]:
        if not self.directory.exists():
            return []
        paths = sorted(
            self.directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
        return [json.loads(p.read_text()) for p in paths]

    def meta(self, capture_id: str) -> dict[str, Any]:
        path = self._path(capture_id, ".json")
        if not path.exists():
            raise CaptureError(f"unknown capture {capture_id!r}, see list_captures")
        return json.loads(path.read_text())

    def csv_path(self, capture_id: str) -> Path:
        self.meta(capture_id)
        return self._path(capture_id, ".csv")

    def load(self, capture_id: str) -> tuple[dict[str, Any], list[float], list[float]]:
        meta = self.meta(capture_id)
        times, values = [], []
        with open(self._path(capture_id, ".csv"), newline="") as f:
            reader = csv.reader(f)
            next(reader)
            for t, v in reader:
                times.append(float(t))
                values.append(float(v))
        return meta, times, values

    def window(
        self,
        capture_id: str,
        start: Optional[float] = None,
        stop: Optional[float] = None,
        max_points: int = 500,
    ) -> dict[str, Any]:
        meta, times, values = self.load(capture_id)
        keep = [
            i
            for i, t in enumerate(times)
            if (start is None or t >= start) and (stop is None or t <= stop)
        ]
        times = [times[i] for i in keep]
        values = [values[i] for i in keep]
        samples = decimate(times, values, max_points)
        return {
            "id": capture_id,
            "x_unit": meta["x_unit"],
            "y_unit": meta["y_unit"],
            "points_in_window": len(values),
            "decimated": len(samples) < len(values),
            "summary": summarize(
                values, meta["x_increment"], meta.get("y_increment")
            ),
            "samples": samples,
        }
