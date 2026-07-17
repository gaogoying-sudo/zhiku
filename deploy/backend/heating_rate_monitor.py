# -*- coding: utf-8 -*-
"""Pure calculation primitives for the daily heating-rate monitor.

The module intentionally has no database or FastAPI dependency.  Daily jobs,
API handlers, and regression fixtures all call the same versioned functions so
the browser never becomes a second source of truth for safety classification.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


ALGORITHM_VERSION = "c1_ols_50_150_v1"
FIT_START_C = 50.0
FIT_END_C = 150.0
MIN_R_SQUARED = 0.95
MIN_FIT_POINTS = 3
POWER_TOLERANCE_KW = 1.0
POWER_STABLE_SECONDS = 6.0
MAX_HIGH_PRECISION_INTERVAL_SECONDS = 0.75
CONTINUITY_GAP_MULTIPLIER = 1.5

RAW_C1_LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2})_(\d{2}:\d{2}:\d{2})(?:[.,](\d{1,6}))?\]\s+"
    r"(-?\d+(?:\.\d+)?)_(-?\d+(?:\.\d+)?)_(-?\d+(?:\.\d+)?)"
)


STATUS_VALID = "valid"
STATUS_NO_DATA = "no_data"
STATUS_INVALID = "invalid"


@dataclass(frozen=True)
class SamplePoint:
    time_seconds: float
    value: float
    sample_index: Optional[int] = None
    source_file: Optional[str] = None
    line_no: Optional[int] = None
    timestamp: Optional[str] = None
    raw_value: Any = None
    interpolated: bool = False
    interpolation_line_nos: Tuple[int, ...] = ()


def parse_c1_raw_temperature_log(text: str) -> Dict[str, Any]:
    """Preserve every C1 row and expose an auditable high-precision timeline.

    Only source timestamps with a fractional component are accepted as a formal
    high-precision timeline. Repeated rows carrying second-only labels are kept
    as evidence, but row position or per-second row counts must never be turned
    into synthetic 300/500ms timestamps. A producer-side sequence and physical
    interval can instead be supplied directly to :func:`calculate_heating_rate`.
    """

    parsed: List[Dict[str, Any]] = []
    for line_no, raw_line in enumerate(str(text or "").splitlines(), start=1):
        match = RAW_C1_LINE_RE.search(raw_line.strip())
        if not match:
            continue
        try:
            whole_second = datetime.strptime(
                f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            continue
        fraction_text = match.group(3) or ""
        fraction_seconds = (
            float(f"0.{fraction_text.ljust(6, '0')}") if fraction_text else None
        )
        parsed.append({
            "line_no": line_no,
            "whole_second": whole_second,
            "fraction_seconds": fraction_seconds,
            "infrared_temp_c": float(match.group(5)),
            "raw_value": "_".join(match.group(index) for index in (4, 5, 6)),
        })

    if not parsed:
        return {
            "samples": [],
            "sample_interval_seconds": None,
            "precision_status": "temperature_samples_missing",
            "precision_source": None,
        }

    parsed.sort(key=lambda row: (row["whole_second"], row["fraction_seconds"] or 0.0, row["line_no"]))
    fractional_count = sum(row["fraction_seconds"] is not None for row in parsed)
    if fractional_count:
        if fractional_count != len(parsed):
            return {
                "samples": [],
                "sample_interval_seconds": None,
                "precision_status": "mixed_timestamp_precision",
                "precision_source": "fractional_timestamp",
                "raw_sample_count": len(parsed),
            }
        origin = parsed[0]["whole_second"].timestamp() + float(parsed[0]["fraction_seconds"])
        samples = []
        for index, row in enumerate(parsed):
            absolute = row["whole_second"].timestamp() + float(row["fraction_seconds"])
            samples.append({
                "sample_index": index,
                "time_seconds": absolute - origin,
                "absolute_time_seconds": absolute,
                "timestamp": datetime.fromtimestamp(absolute).isoformat(sep=" ", timespec="microseconds"),
                "infrared_temp_c": row["infrared_temp_c"],
                "line_no": row["line_no"],
                "raw_value": row["raw_value"],
            })
        gaps = [samples[index]["time_seconds"] - samples[index - 1]["time_seconds"] for index in range(1, len(samples))]
        positive = [gap for gap in gaps if gap > 0]
        interval = statistics.median(positive) if positive else None
        status = "valid" if interval and interval <= MAX_HIGH_PRECISION_INTERVAL_SECONDS else "sample_precision_insufficient"
        return {
            "samples": samples,
            "sample_interval_seconds": interval,
            "precision_status": status,
            "precision_source": "fractional_timestamp",
            "raw_sample_count": len(parsed),
        }

    by_second: Dict[datetime, int] = {}
    for row in parsed:
        by_second[row["whole_second"]] = by_second.get(row["whole_second"], 0) + 1
    return {
        "samples": [],
        "sample_interval_seconds": None,
        "precision_status": "sample_precision_insufficient",
        "precision_source": "second_only_timestamp",
        "raw_sample_count": len(parsed),
        "cadence_counts": [by_second[key] for key in sorted(by_second)],
    }


def _finite_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _first_number(row: Mapping[str, Any], keys: Iterable[str]) -> Optional[float]:
    for key in keys:
        value = _finite_float(row.get(key))
        if value is not None:
            return value
    return None


def normalize_samples(
    rows: Iterable[Mapping[str, Any]],
    *,
    value_keys: Sequence[str],
    sample_interval_seconds: Optional[float] = None,
) -> List[SamplePoint]:
    """Normalize numeric or sequence-indexed samples without losing precision."""

    normalized: List[SamplePoint] = []
    for row in rows:
        value = _first_number(row, value_keys)
        if value is None:
            continue
        time_seconds = _first_number(
            row,
            ("time_seconds", "relative_seconds", "offset_seconds_exact", "timestamp_seconds"),
        )
        sample_index_raw = row.get("sample_index", row.get("sequence"))
        sample_index = None
        if sample_index_raw not in (None, ""):
            try:
                sample_index = int(sample_index_raw)
            except (TypeError, ValueError):
                sample_index = None
        if time_seconds is None and sample_interval_seconds is not None and sample_index is not None:
            # A producer-side sequence plus a known physical sample interval is
            # auditable.  Array position is not: dropped rows would otherwise
            # be silently converted into a perfectly continuous timeline.
            time_seconds = float(sample_index) * float(sample_interval_seconds)
        if time_seconds is None:
            continue
        line_no = None
        if row.get("line_no") not in (None, ""):
            try:
                line_no = int(row.get("line_no"))
            except (TypeError, ValueError):
                line_no = None
        normalized.append(SamplePoint(
            float(time_seconds),
            float(value),
            sample_index,
            str(row.get("source_file") or "") or None,
            line_no,
            str(row.get("timestamp") or "") or None,
            row.get("raw_value"),
        ))

    normalized.sort(key=lambda point: (point.time_seconds, point.sample_index or 0))
    return normalized


def interpolate_crossing(left: SamplePoint, right: SamplePoint, target: float) -> SamplePoint:
    if right.time_seconds <= left.time_seconds or right.value == left.value:
        raise ValueError("crossing points must have increasing time and distinct values")
    ratio = (target - left.value) / (right.value - left.value)
    if ratio < 0 or ratio > 1:
        raise ValueError("target is not between crossing points")
    return SamplePoint(
        time_seconds=left.time_seconds + ratio * (right.time_seconds - left.time_seconds),
        value=float(target),
        source_file=left.source_file if left.source_file == right.source_file else None,
        interpolated=True,
        interpolation_line_nos=tuple(
            line_no for line_no in (left.line_no, right.line_no) if line_no is not None
        ),
    )


def extract_complete_heating_window(
    points: Sequence[SamplePoint],
    *,
    start_c: float = FIT_START_C,
    end_c: float = FIT_END_C,
) -> Tuple[Optional[List[SamplePoint]], Optional[str]]:
    """Return the first complete upward start-to-end window with exact bounds."""

    if len(points) < 2:
        return None, "temperature_samples_missing"

    start_index = None
    start_point = None
    for index in range(1, len(points)):
        left, right = points[index - 1], points[index]
        if left.value <= start_c <= right.value and right.value > left.value:
            start_index = index
            start_point = (
                SamplePoint(
                    left.time_seconds, start_c, left.sample_index, left.source_file,
                    left.line_no, left.timestamp, left.raw_value,
                )
                if left.value == start_c
                else interpolate_crossing(left, right, start_c)
            )
            break
    if start_index is None or start_point is None:
        return None, "temperature_start_not_crossed"

    end_index = None
    end_point = None
    for index in range(start_index, len(points)):
        left, right = points[index - 1], points[index]
        if right.time_seconds <= start_point.time_seconds:
            continue
        if left.value <= end_c <= right.value and right.value > left.value:
            end_index = index
            end_point = (
                SamplePoint(
                    right.time_seconds, end_c, right.sample_index, right.source_file,
                    right.line_no, right.timestamp, right.raw_value,
                )
                if right.value == end_c
                else interpolate_crossing(left, right, end_c)
            )
            break
    if end_index is None or end_point is None:
        return None, "temperature_end_not_crossed"

    middle = [
        point
        for point in points[start_index:end_index]
        if start_point.time_seconds < point.time_seconds < end_point.time_seconds
    ]
    window = [start_point, *middle, end_point]
    if len(window) < MIN_FIT_POINTS:
        return None, "temperature_points_insufficient"
    return window, None


def validate_continuity(
    points: Sequence[SamplePoint],
    *,
    expected_interval_seconds: Optional[float],
) -> Tuple[bool, Optional[str], Optional[float], Optional[float]]:
    if len(points) < MIN_FIT_POINTS:
        return False, "temperature_points_insufficient", None, None
    gaps = [
        points[index].time_seconds - points[index - 1].time_seconds
        for index in range(1, len(points))
    ]
    if any(gap <= 0 for gap in gaps):
        return False, "temperature_timestamps_not_increasing", None, None

    interval = _finite_float(expected_interval_seconds)
    if interval is None:
        interval = statistics.median(gaps)
    if interval <= 0 or interval > MAX_HIGH_PRECISION_INTERVAL_SECONDS:
        return False, "sample_precision_insufficient", interval, max(gaps)
    max_gap = max(gaps)
    if max_gap > interval * CONTINUITY_GAP_MULTIPLIER + 1e-9:
        return False, "temperature_timeline_discontinuous", interval, max_gap

    # High-precision logs can carry both exact timestamps and a producer-side
    # sample sequence.  A regular-looking timestamp series must not conceal a
    # dropped source sample; interpolated 50/150C boundary points intentionally
    # have no sequence and are ignored here.
    sequence = [point.sample_index for point in points if point.sample_index is not None]
    if any(sequence[index] != sequence[index - 1] + 1 for index in range(1, len(sequence))):
        return False, "temperature_sequence_discontinuous", interval, max_gap
    return True, None, interval, max_gap


def ordinary_least_squares(points: Sequence[SamplePoint]) -> Dict[str, float]:
    if len(points) < 2:
        raise ValueError("at least two points are required")
    times = [point.time_seconds for point in points]
    values = [point.value for point in points]
    mean_time = statistics.mean(times)
    mean_value = statistics.mean(values)
    variance_time = sum((value - mean_time) ** 2 for value in times)
    if variance_time <= 0:
        raise ValueError("sample times have no variance")
    slope = sum(
        (time_value - mean_time) * (temp_value - mean_value)
        for time_value, temp_value in zip(times, values)
    ) / variance_time
    intercept = mean_value - slope * mean_time
    residual = sum(
        (temp_value - (slope * time_value + intercept)) ** 2
        for time_value, temp_value in zip(times, values)
    )
    total = sum((temp_value - mean_value) ** 2 for temp_value in values)
    r_squared = 1.0 if total <= 1e-12 and residual <= 1e-12 else (1.0 - residual / total if total > 0 else 0.0)
    return {
        "slope_c_per_second": slope,
        "intercept_c": intercept,
        "r_squared": max(0.0, min(1.0, r_squared)),
    }


def validate_power_window(
    rows: Iterable[Mapping[str, Any]],
    *,
    fit_start_seconds: float,
    fit_end_seconds: float,
    rated_power_kw: float,
    tolerance_kw: float = POWER_TOLERANCE_KW,
    stable_seconds: float = POWER_STABLE_SECONDS,
) -> Dict[str, Any]:
    points = normalize_samples(
        rows,
        value_keys=("actual_power_kw", "power_kw", "actual_kw"),
    )
    in_window = [
        point for point in points
        if fit_start_seconds <= point.time_seconds <= fit_end_seconds
    ]
    if len(in_window) < 2:
        return {"valid": False, "failure_reason": "actual_power_samples_missing"}
    if in_window[0].time_seconds > fit_start_seconds + 1.0 or in_window[-1].time_seconds < fit_end_seconds - 1.0:
        return {"valid": False, "failure_reason": "actual_power_coverage_incomplete"}

    gaps = [
        in_window[index].time_seconds - in_window[index - 1].time_seconds
        for index in range(1, len(in_window))
    ]
    positive_gaps = [gap for gap in gaps if gap > 0]
    expected_gap = statistics.median(positive_gaps) if positive_gaps else None
    if expected_gap is None or expected_gap > 2.0:
        return {"valid": False, "failure_reason": "actual_power_timeline_discontinuous"}

    lower = float(rated_power_kw) - float(tolerance_kw)
    upper = float(rated_power_kw) + float(tolerance_kw)
    if any(not (lower <= point.value <= upper) for point in in_window):
        return {
            "valid": False,
            "failure_reason": "actual_power_out_of_range",
            "min_actual_power_kw": min(point.value for point in in_window),
            "max_actual_power_kw": max(point.value for point in in_window),
        }
    if any(gap > expected_gap * 1.5 + 1e-9 for gap in positive_gaps):
        return {"valid": False, "failure_reason": "actual_power_timeline_discontinuous"}

    stable_duration = in_window[-1].time_seconds - in_window[0].time_seconds
    if stable_duration + 1e-9 < stable_seconds:
        return {
            "valid": False,
            "failure_reason": "actual_power_stable_window_too_short",
            "stable_duration_seconds": stable_duration,
        }
    return {
        "valid": True,
        "failure_reason": None,
        "stable_duration_seconds": stable_duration,
        "min_actual_power_kw": min(point.value for point in in_window),
        "max_actual_power_kw": max(point.value for point in in_window),
        "avg_actual_power_kw": statistics.mean(point.value for point in in_window),
        "sample_count": len(in_window),
    }


def calculate_heating_rate(
    temperature_rows: Iterable[Mapping[str, Any]],
    power_rows: Iterable[Mapping[str, Any]],
    *,
    rated_power_kw: float,
    sample_interval_seconds: Optional[float],
    min_r_squared: float = MIN_R_SQUARED,
) -> Dict[str, Any]:
    """Calculate one auditable C1 50-150C heating-rate measurement."""

    power_rows = list(power_rows)
    base: Dict[str, Any] = {
        "algorithm_version": ALGORITHM_VERSION,
        "calculation_status": STATUS_INVALID,
        "failure_reason": None,
        "rated_power_kw": float(rated_power_kw),
        "fit_start_c": FIT_START_C,
        "fit_end_c": FIT_END_C,
        "min_r_squared": float(min_r_squared),
    }
    temperature_points = normalize_samples(
        temperature_rows,
        value_keys=("infrared_temp_c", "infrared_temp", "c1_temp_c", "temp"),
        sample_interval_seconds=sample_interval_seconds,
    )
    if not temperature_points:
        return {**base, "calculation_status": STATUS_NO_DATA, "failure_reason": "temperature_samples_missing"}

    window, failure = extract_complete_heating_window(temperature_points)
    if failure or not window:
        return {**base, "failure_reason": failure}

    continuous, continuity_failure, actual_interval, max_gap = validate_continuity(
        window,
        expected_interval_seconds=sample_interval_seconds,
    )
    if not continuous:
        return {
            **base,
            "failure_reason": continuity_failure,
            "sample_interval_seconds": actual_interval,
            "max_sample_gap_seconds": max_gap,
        }

    fit_start_seconds = window[0].time_seconds
    fit_end_seconds = window[-1].time_seconds
    power = validate_power_window(
        power_rows,
        fit_start_seconds=fit_start_seconds,
        fit_end_seconds=fit_end_seconds,
        rated_power_kw=float(rated_power_kw),
    )
    power_points = [
        {
            "time_seconds": point.time_seconds,
            "actual_power_kw": point.value,
            "sample_index": point.sample_index,
            "source_file": point.source_file,
            "line_no": point.line_no,
            "timestamp": point.timestamp,
            "raw_value": point.raw_value,
        }
        for point in normalize_samples(
            power_rows,
            value_keys=("actual_power_kw", "power_kw", "actual_kw"),
        )
        if fit_start_seconds <= point.time_seconds <= fit_end_seconds
    ]
    if not power.get("valid"):
        return {
            **base,
            "failure_reason": power.get("failure_reason"),
            "fit_start_seconds": fit_start_seconds,
            "fit_end_seconds": fit_end_seconds,
            "fit_duration_seconds": fit_end_seconds - fit_start_seconds,
            "sample_interval_seconds": actual_interval,
            "power_quality": power,
            "power_points": power_points,
        }

    regression = ordinary_least_squares(window)
    result = {
        **base,
        "calculation_status": STATUS_VALID if regression["r_squared"] >= min_r_squared else STATUS_INVALID,
        "failure_reason": None if regression["r_squared"] >= min_r_squared else "r_squared_below_threshold",
        "t_raw_c_per_second": regression["slope_c_per_second"],
        "intercept_c": regression["intercept_c"],
        "r_squared": regression["r_squared"],
        "fit_point_count": len(window),
        "fit_start_seconds": fit_start_seconds,
        "fit_end_seconds": fit_end_seconds,
        "fit_duration_seconds": fit_end_seconds - fit_start_seconds,
        "observed_start_c": window[0].value,
        "observed_end_c": window[-1].value,
        "sample_interval_seconds": actual_interval,
        "max_sample_gap_seconds": max_gap,
        "power_quality": power,
        "fit_points": [
            {
                "time_seconds": point.time_seconds,
                "infrared_temp_c": point.value,
                "fitted_temp_c": regression["slope_c_per_second"] * point.time_seconds + regression["intercept_c"],
                "sample_index": point.sample_index,
                "source_file": point.source_file,
                "line_no": point.line_no,
                "timestamp": point.timestamp,
                "raw_value": point.raw_value,
                "interpolated": point.interpolated,
                "interpolation_line_nos": list(point.interpolation_line_nos),
            }
            for point in window
        ],
        "power_points": power_points,
    }
    return result


def classify_heating_rate(
    rate_c_per_second: Optional[float],
    *,
    hardware_status: str,
    threshold_version: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    if hardware_status == "not_applicable":
        return {"risk_status": "hardware_not_applicable", "threshold_version": None}
    if hardware_status != "applicable":
        return {"risk_status": "hardware_pending_validation", "threshold_version": None}
    rate = _finite_float(rate_c_per_second)
    if rate is None:
        return {"risk_status": "no_valid_measurement", "threshold_version": None}
    if not threshold_version or threshold_version.get("status") != "active":
        return {"risk_status": "threshold_pending", "threshold_version": None}
    a_threshold = _finite_float(threshold_version.get("a_threshold_c_per_second"))
    b_threshold = _finite_float(threshold_version.get("b_threshold_c_per_second"))
    if a_threshold is None or b_threshold is None or b_threshold >= a_threshold:
        return {"risk_status": "threshold_invalid", "threshold_version": threshold_version.get("version")}
    if rate < b_threshold:
        status = "b_candidate"
    elif rate < a_threshold:
        status = "a_candidate"
    else:
        status = "normal"
    return {
        "risk_status": status,
        "threshold_version": threshold_version.get("version"),
        "a_threshold_c_per_second": a_threshold,
        "b_threshold_c_per_second": b_threshold,
    }


def rolling_five_day_summary(
    rows: Iterable[Mapping[str, Any]],
    *,
    threshold_version: Optional[Mapping[str, Any]],
    min_valid_days: int = 3,
) -> Dict[str, Any]:
    ordered = sorted(rows, key=lambda row: str(row.get("stat_date") or ""), reverse=True)
    valid = [
        row for row in ordered
        if row.get("calculation_status") == STATUS_VALID and _finite_float(row.get("t_raw_c_per_second")) is not None
    ][:5]
    rates = [float(row["t_raw_c_per_second"]) for row in valid]
    result: Dict[str, Any] = {
        "window_days": len(valid),
        "scanned_days": len(ordered),
        "valid_days": len(valid),
        "a_candidate_days": sum(1 for row in valid if row.get("risk_status") == "a_candidate"),
        "b_candidate_days": sum(1 for row in valid if row.get("risk_status") == "b_candidate"),
        "daily_rates": rates,
    }
    if len(valid) < min_valid_days:
        return {**result, "rolling_status": "insufficient_evidence", "median_t_raw_c_per_second": None}
    median = statistics.median(rates)
    classification = classify_heating_rate(
        median,
        hardware_status="applicable",
        threshold_version=threshold_version,
    )
    return {
        **result,
        "rolling_status": classification["risk_status"],
        "median_t_raw_c_per_second": median,
        "threshold_version": classification.get("threshold_version"),
    }


def select_first_qualified_job(
    jobs: Iterable[Mapping[str, Any]],
    evaluator: Callable[[Mapping[str, Any]], Mapping[str, Any]],
) -> Dict[str, Any]:
    ordered_jobs = sorted(jobs, key=lambda row: str(row.get("cook_start_time") or ""))
    skipped: List[Dict[str, Any]] = []
    for index, job in enumerate(ordered_jobs):
        result = dict(evaluator(job))
        if result.get("calculation_status") == STATUS_VALID:
            return {
                "selected_job": dict(job),
                "measurement": result,
                "skipped_jobs": skipped,
                "other_jobs": [dict(item) for item in ordered_jobs[index + 1:]],
            }
        skipped.append({
            "job_id": job.get("id") or job.get("cook_job_id"),
            "cook_start_time": job.get("cook_start_time"),
            "recipe_name": job.get("recipe_name"),
            "failure_reason": result.get("failure_reason") or "not_qualified",
        })
    return {"selected_job": None, "measurement": None, "skipped_jobs": skipped, "other_jobs": []}
