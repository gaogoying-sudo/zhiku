# -*- coding: utf-8 -*-
"""Daily production roster, raw-evidence worker, scheduler, and HTTP API.

The module keeps the safety calculation out of ``main.py``.  It reads the
company database through bounded SELECT-only keyset pages, writes only the local
analytics MySQL, and never turns second-only temperature labels into a formal
high-precision timeline.
"""

from __future__ import annotations

import csv
import json
import math
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

try:  # package import in tests; flat import in the deployed backend image
    from .heating_rate_monitor import (
        ALGORITHM_VERSION,
        STATUS_VALID,
        calculate_heating_rate,
        classify_heating_rate,
        parse_c1_raw_temperature_log,
        rolling_five_day_summary,
        select_first_qualified_job,
    )
    from .heating_rate_monitor_store import (
        MAX_EXPORT_ROWS,
        HeatingRateMonitorStore,
        StoreConflict,
        StoreError,
        StoreNotFound,
        StoreValidationError,
        validate_date_range,
    )
except ImportError:  # pragma: no cover - deployment imports main.py as a flat module
    from heating_rate_monitor import (
        ALGORITHM_VERSION,
        STATUS_VALID,
        calculate_heating_rate,
        classify_heating_rate,
        parse_c1_raw_temperature_log,
        rolling_five_day_summary,
        select_first_qualified_job,
    )
    from heating_rate_monitor_store import (
        MAX_EXPORT_ROWS,
        HeatingRateMonitorStore,
        StoreConflict,
        StoreError,
        StoreNotFound,
        StoreValidationError,
        validate_date_range,
    )


SHANGHAI = ZoneInfo("Asia/Shanghai")
SOURCE_PAGE_SIZE = 2000
SOURCE_OWNER_PAGE_SIZE = 2000
SOURCE_OWNER_CHUNK = 64
SOURCE_SN_CHUNK = 200
MAX_PACKAGES_PER_DEVICE_DAY = 4
MAX_RAW_FILE_BYTES = 32 * 1024 * 1024
MAX_RAW_KIND_BYTES = 16 * 1024 * 1024
MAX_RAW_PACKAGE_BYTES = 24 * 1024 * 1024
MAX_RAW_FILES_PER_PACKAGE = 240
PACKAGE_ID_REWIND = 10_000
PACKAGE_LATE_ARRIVAL_DAYS = 7
SCHEDULE_HOUR = 6
SCHEDULE_LOOKBACK_DAYS = 3
WORKER_STALE_MINUTES = 30
MAX_SOURCE_RETRIES = 3
SCHEDULER_POLL_SECONDS = 60
_UNSET = object()

POWER_LINE_RE = re.compile(r"功率:\s*(-?\d+(?:\.\d+)?)_(-?\d+(?:\.\d+)?)")
FULL_TIMESTAMP_RE = re.compile(
    r"\[(\d{4})-(\d{2})-(\d{2})[ _](\d{2}):(\d{2}):(\d{2})(?:[.,](\d{1,6}))?\]"
)
SHORT_TIMESTAMP_RE = re.compile(
    r"\[(\d{2})[.-](\d{2})[.-](\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:[.,](\d{1,6}))?\]"
)


def _emit_monitor_event(event: str, *, level: str = "info", run_id: Optional[str] = None, **fields: Any) -> None:
    """Emit bounded structured events; run_id is the worker correlation id."""

    payload: Dict[str, Any] = {
        "timestamp": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "level": level,
        "event": str(event)[:96],
    }
    if run_id:
        payload["run_id"] = str(run_id)[:64]
    for key, value in fields.items():
        if value is not None and isinstance(value, (str, int, float, bool)):
            payload[str(key)[:64]] = str(value)[:160] if isinstance(value, str) else value
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


class SourceDataError(RuntimeError):
    pass


class RawEvidenceBudgetError(SourceDataError):
    """The package exists, but parsing it would exceed a declared safety budget."""

    pass


class HeatingRateRunRequest(BaseModel):
    start_date: str
    end_date: str


def _as_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    return None


def _positive_duration(value: Any) -> int:
    try:
        duration = int(float(value or 0))
    except (TypeError, ValueError):
        return 0
    return duration if 0 < duration <= 24 * 3600 else 0


def _first_text(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def infer_rated_power_kw(row: Mapping[str, Any]) -> Optional[float]:
    """Use explicit device metadata only; never infer rating from measured power."""

    combined = " ".join(
        str(row.get(key) or "")
        for key in ("rated_power", "rated_power_kw", "spec", "robot_type", "hardware_version", "device_name")
    ).lower()
    if re.search(r"(?:^|\D)15\s*k?w(?:\D|$)|15000\s*w", combined):
        return 15.0
    if re.search(r"(?:^|\D)12\s*k?w(?:\D|$)|12000\s*w", combined):
        return 12.0
    return None


def determine_hardware_status(row: Mapping[str, Any]) -> Tuple[str, str]:
    """Apply thresholds only when all three user-approved hardware facts exist."""

    combined = " ".join(
        str(row.get(key) or "")
        for key in (
            "hardware_version", "robot_type", "spec", "device_name", "sensor_model",
            "pot_type", "latest_update_package",
        )
    )
    lowered = combined.lower()
    if "复合锅" in combined:
        return "not_applicable", "设备元数据明确为复合锅；当前阈值仅验证铁锅"
    if "旧版" in combined and ("12kw" in lowered or "12 kw" in lowered or "12k" in lowered):
        return "not_applicable", "设备元数据明确为旧版12kW机芯"
    if "传感器" in combined and "sa50r4dfk-50ms" not in lowered:
        return "not_applicable", "设备元数据记录为其他传感器型号"

    has_new_core = "新版本机芯" in combined or "新机芯" in combined
    has_iron_pot = "铁锅" in combined
    has_sensor = "sa50r4dfk-50ms" in lowered
    if has_new_core and has_iron_pot and has_sensor:
        return "applicable", "新版本机芯 + 铁锅 + 无锡世傲SA50R4DFK-50MS"

    missing = []
    if not has_new_core:
        missing.append("新版本机芯")
    if not has_iron_pot:
        missing.append("铁锅")
    if not has_sensor:
        missing.append("SA50R4DFK-50MS传感器")
    return "pending_validation", "缺少可审计硬件证据：" + "、".join(missing)


def parse_raw_timestamp(line: str) -> Optional[datetime]:
    match = FULL_TIMESTAMP_RE.search(line)
    if match:
        year, month, day, hour, minute, second, fraction = match.groups()
    else:
        match = SHORT_TIMESTAMP_RE.search(line)
        if not match:
            return None
        short_year, month, day, hour, minute, second, fraction = match.groups()
        year = "20" + short_year
    try:
        microsecond = int((fraction or "0").ljust(6, "0"))
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second), microsecond
        )
    except (TypeError, ValueError):
        return None


def parse_raw_power_points(text: str) -> List[Dict[str, Any]]:
    points: Dict[Tuple[float, float, float], Dict[str, Any]] = {}
    for line_no, line in enumerate(str(text or "").splitlines(), start=1):
        match = POWER_LINE_RE.search(line)
        if not match:
            continue
        timestamp = parse_raw_timestamp(line)
        if timestamp is None:
            continue
        command_w = float(match.group(1))
        actual_w = float(match.group(2))
        absolute = timestamp.timestamp()
        key = (absolute, command_w, actual_w)
        points[key] = {
            "absolute_time_seconds": absolute,
            "timestamp": timestamp.isoformat(sep=" ", timespec="microseconds"),
            "command_power_kw": command_w / 1000.0,
            "actual_power_kw": actual_w / 1000.0,
            "line_no": line_no,
        }
    return sorted(points.values(), key=lambda row: (row["absolute_time_seconds"], row["line_no"]))


def infer_rated_power_from_log(
    power_rows: Sequence[Mapping[str, Any]],
) -> Tuple[Optional[float], Optional[str]]:
    """Infer 12/15kW from the maximum power recorded in one cook window."""

    for key, source in (
        ("command_power_kw", "log_command_power_max"),
        ("actual_power_kw", "log_actual_power_max"),
    ):
        values = []
        for row in power_rows:
            try:
                value = float(row.get(key))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                values.append(value)
        if not values:
            continue
        maximum = max(values)
        if 14.0 <= maximum <= 16.0:
            return 15.0, source
        if 11.0 <= maximum <= 13.0:
            return 12.0, source
    return None, None


def _read_bounded_text(path: Path) -> Tuple[Optional[str], Optional[str]]:
    try:
        size = path.stat().st_size
    except OSError:
        return None, "stat_failed"
    if size > MAX_RAW_FILE_BYTES:
        return None, f"file_too_large:{size}"
    try:
        return path.read_text(encoding="utf-8", errors="replace"), None
    except OSError:
        return None, "read_failed"


class RawPackageEvidence:
    def __init__(
        self,
        package: Mapping[str, Any],
        temperature_streams: List[Dict[str, Any]],
        power_points: List[Dict[str, Any]],
        file_evidence: List[Dict[str, Any]],
    ) -> None:
        self.package = dict(package)
        self.temperature_streams = temperature_streams
        self.power_points = power_points
        self.file_evidence = file_evidence

    @classmethod
    def from_directory(cls, package: Mapping[str, Any], directory: Any) -> "RawPackageEvidence":
        root = Path(directory).resolve()
        if not root.exists() or not root.is_dir():
            raise SourceDataError("unzipped log directory is missing")
        temperature_streams: List[Dict[str, Any]] = []
        power_points: List[Dict[str, Any]] = []
        file_evidence: List[Dict[str, Any]] = []
        bytes_by_kind = {"temperature": 0, "android_power": 0}
        total_target_bytes = 0
        files = []
        for path in root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            base = path.name.lower()
            if not ((base.startswith("temperature") or base.startswith("android")) and base.endswith(".log")):
                continue
            files.append(path)
            if len(files) > MAX_RAW_FILES_PER_PACKAGE:
                raise RawEvidenceBudgetError("raw_file_budget_exceeded")
        for path in sorted(files):
            try:
                resolved = path.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            base = path.name.lower()
            kind = "temperature" if base.startswith("temperature") else "android_power"
            try:
                file_size = path.stat().st_size
            except OSError as exc:
                file_evidence.append({"source_file": str(path.relative_to(root)), "kind": kind, "status": f"stat_failed:{exc}"})
                continue
            if file_size > MAX_RAW_FILE_BYTES:
                raise RawEvidenceBudgetError("raw_file_size_budget_exceeded")
            if bytes_by_kind[kind] + file_size > MAX_RAW_KIND_BYTES:
                raise RawEvidenceBudgetError("raw_kind_budget_exceeded")
            if total_target_bytes + file_size > MAX_RAW_PACKAGE_BYTES:
                raise RawEvidenceBudgetError("raw_package_budget_exceeded")
            bytes_by_kind[kind] += file_size
            total_target_bytes += file_size
            text, error = _read_bounded_text(path)
            relative = str(path.relative_to(root))
            if error or text is None:
                file_evidence.append({"source_file": relative, "status": error})
                continue
            if base.startswith("temperature"):
                parsed = parse_c1_raw_temperature_log(text)
                temperature_streams.append({"source_file": relative, "parsed": parsed})
                file_evidence.append({
                    "source_file": relative,
                    "kind": "temperature",
                    "status": parsed.get("precision_status"),
                    "raw_sample_count": int(parsed.get("raw_sample_count") or 0),
                    "precision_source": parsed.get("precision_source"),
                })
            else:
                parsed_power = parse_raw_power_points(text)
                power_points.extend({**row, "source_file": relative} for row in parsed_power)
                file_evidence.append({
                    "source_file": relative,
                    "kind": "android_power",
                    "status": "parsed" if parsed_power else "power_samples_missing",
                    "sample_count": len(parsed_power),
                })
        power_points.sort(key=lambda row: (row["absolute_time_seconds"], row.get("line_no") or 0))
        return cls(package, temperature_streams, power_points, file_evidence)

    def evaluate_job(self, job: Mapping[str, Any], rated_power_kw: Optional[float]) -> Dict[str, Any]:
        cook_start = _as_datetime(job.get("cook_start_time"))
        cook_end = _as_datetime(job.get("cook_end_time"))
        if cook_start is None or cook_end is None or cook_end <= cook_start:
            return {"calculation_status": "invalid", "failure_reason": "cook_window_invalid"}
        start_abs = cook_start.timestamp()
        end_abs = cook_end.timestamp()
        power_rows = [
            {
                "time_seconds": row["absolute_time_seconds"] - start_abs,
                "actual_power_kw": row["actual_power_kw"],
                "command_power_kw": row["command_power_kw"],
                "source_file": row.get("source_file"),
                "line_no": row.get("line_no"),
                "timestamp": row.get("timestamp"),
                "raw_value": {
                    "command_power_kw": row.get("command_power_kw"),
                    "actual_power_kw": row.get("actual_power_kw"),
                },
            }
            for row in self.power_points
            if start_abs - 2.0 <= row["absolute_time_seconds"] <= end_abs + 2.0
        ]
        effective_power = float(rated_power_kw) if rated_power_kw in (12.0, 15.0) else None
        power_source = "device_metadata" if effective_power is not None else None
        if effective_power is None:
            effective_power, power_source = infer_rated_power_from_log(power_rows)
        if effective_power is None:
            return {
                "calculation_status": "invalid",
                "failure_reason": "rated_power_unknown",
                "source_file_id": self.package.get("id"),
                "power_points": power_rows,
            }

        failures: List[str] = []
        for stream in self.temperature_streams:
            parsed = stream.get("parsed") or {}
            if parsed.get("precision_status") != "valid":
                failures.append(parsed.get("precision_status") or "sample_precision_insufficient")
                continue
            temperature_rows = [
                {
                    "sample_index": row.get("sample_index"),
                    "time_seconds": float(row["absolute_time_seconds"]) - start_abs,
                    "infrared_temp_c": row.get("infrared_temp_c"),
                    "line_no": row.get("line_no"),
                    "source_file": stream.get("source_file"),
                    "timestamp": row.get("timestamp"),
                    "raw_value": row.get("raw_value"),
                }
                for row in (parsed.get("samples") or [])
                if start_abs - 2.0 <= float(row.get("absolute_time_seconds") or -1) <= end_abs + 2.0
            ]
            if not temperature_rows:
                failures.append("temperature_samples_missing")
                continue
            result = calculate_heating_rate(
                temperature_rows,
                power_rows,
                rated_power_kw=effective_power,
                sample_interval_seconds=parsed.get("sample_interval_seconds"),
            )
            result["rated_power_kw"] = effective_power
            result["rated_power_source"] = power_source
            result["source_file_id"] = self.package.get("id")
            result["raw_temperature_file"] = stream.get("source_file")
            result["sample_info"] = {
                "precision_status": parsed.get("precision_status"),
                "precision_source": parsed.get("precision_source"),
                "raw_sample_count": parsed.get("raw_sample_count"),
                "raw_temperature_file": stream.get("source_file"),
            }
            # The calculation consumes actual power only, while the detail view
            # keeps the paired command trace as supporting evidence.
            result["power_points"] = power_rows
            if result.get("calculation_status") == STATUS_VALID:
                return result
            failures.append(result.get("failure_reason") or "not_qualified")

        if not self.temperature_streams:
            failure = "temperature_samples_missing"
        elif "sample_precision_insufficient" in failures:
            failure = "sample_precision_insufficient"
        else:
            failure = failures[-1] if failures else "temperature_samples_missing"
        return {
            "calculation_status": "invalid",
            "failure_reason": failure,
            "source_file_id": self.package.get("id"),
            "rated_power_kw": effective_power,
            "rated_power_source": power_source,
            "sample_info": {"file_evidence": self.file_evidence},
            "power_points": power_rows,
        }


class HeatingRateSourceClient:
    """Bounded read-only access to the authoritative company production data."""

    def __init__(self, connection_factory: Callable[[str], Any]) -> None:
        self._connection_factory = connection_factory

    def _fetch_owner_ids(self) -> List[int]:
        """Enumerate every historical owner key from the indexed production ledger.

        The current device table and company dimension can both omit historical
        or orphaned owners.  A loose index scan over ``idx_owner_mac_time`` is
        independent of those mutable dimensions and includes every non-NULL
        owner that can appear in the production rows.
        """

        owners: List[int] = [0]
        last_owner = 0
        try:
            conn = self._connection_factory("btyc")
            try:
                while True:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "SELECT owner FROM sop_machinelog FORCE INDEX(idx_owner_mac_time) "
                            "WHERE owner IS NOT NULL AND owner > %s "
                            "GROUP BY owner ORDER BY owner LIMIT %s",
                            (last_owner, SOURCE_OWNER_PAGE_SIZE),
                        )
                        rows = [dict(row) for row in (cursor.fetchall() or [])]
                    if not rows:
                        break
                    page = [int(row["owner"]) for row in rows if int(row.get("owner") or 0) > last_owner]
                    if not page:
                        raise SourceDataError("owner pagination did not advance")
                    owners.extend(page)
                    last_owner = page[-1]
                    if len(rows) < SOURCE_OWNER_PAGE_SIZE:
                        break
            finally:
                conn.close()
        except SourceDataError:
            raise
        except Exception as exc:
            raise SourceDataError(f"production owner query failed: {exc}") from exc
        return sorted(set(owners))

    def _fetch_daily_roster_rows(
        self,
        start_dt: datetime,
        end_exclusive: datetime,
    ) -> List[Dict[str, Any]]:
        """Read the bounded daily summary that defines the production-machine universe."""

        conn = self._connection_factory("btyc_statics")
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT /*+ MAX_EXECUTION_TIME(15000) */ "
                    "`烹饪日期` AS stat_date,`设备编号` AS sn,"
                    "`运行次数` AS production_count,`门店名称` AS store_name,"
                    "`企业名称` AS customer_name,`门店ID` AS owner,corporation_id "
                    "FROM robot_cook_day WHERE `烹饪日期` >= %s AND `烹饪日期` < %s "
                    "AND `设备编号` IS NOT NULL AND `设备编号` != '' "
                    "ORDER BY `烹饪日期`,`设备编号`",
                    (start_dt, end_exclusive),
                )
                return [dict(row) for row in (cursor.fetchall() or [])]
        finally:
            conn.close()

    def _fetch_roster_rows_for_owners(
        self,
        owner_ids: Sequence[int],
        start_dt: datetime,
        end_exclusive: datetime,
    ) -> Iterable[Dict[str, Any]]:
        if not owner_ids:
            return
        placeholders = ",".join(["%s"] * len(owner_ids))
        last_owner: Optional[int] = None
        last_mac_time: Any = None
        last_id = 0
        conn = self._connection_factory("btyc")
        try:
            while True:
                continuation_sql = ""
                continuation_args: Tuple[Any, ...] = ()
                if last_owner is not None:
                    continuation_sql = (
                        "AND (l.owner > %s OR (l.owner=%s AND "
                        "(l.mac_time > %s OR (l.mac_time=%s AND l.id>%s)))) "
                    )
                    continuation_args = (
                        last_owner, last_owner, last_mac_time, last_mac_time, last_id,
                    )
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT l.id AS source_cook_job_id,l.owner,l.mac_time AS source_mac_time,"
                        "l.sn,l.recipe_id,l.recipe_name,l.time AS duration_seconds,l.create_time,"
                        "l.end_time,l.whether,l.manual,r.name AS device_name,r.spec,r.robot_type,"
                        "r.hardware_version,r.latest_update_package,r.company_id,"
                        "COALESCE(c.common_name,c.company_name,'') AS customer_name,"
                        "COALESCE(c.geo_cityname,c.geo_pname,c.area_code,'') AS region "
                        "FROM sop_machinelog l FORCE INDEX(idx_owner_mac_time) "
                        "LEFT JOIN sop_robot r ON r.machinecode=l.sn "
                        "LEFT JOIN ums_company c ON c.id=l.owner "
                        f"WHERE l.owner IN ({placeholders}) AND l.mac_time >= %s AND l.mac_time < %s "
                        f"{continuation_sql}"
                        "AND l.sn IS NOT NULL AND l.sn != '' "
                        "ORDER BY l.owner,l.mac_time,l.id LIMIT %s",
                        (*owner_ids, start_dt, end_exclusive, *continuation_args, SOURCE_PAGE_SIZE),
                    )
                    page = [dict(row) for row in (cursor.fetchall() or [])]
                if not page:
                    break
                for row in page:
                    yield row
                last = page[-1]
                next_owner = int(last.get("owner") or 0)
                next_mac_time = last.get("source_mac_time")
                next_id = int(last.get("source_cook_job_id") or 0)
                if (
                    last_owner is not None
                    and (next_owner, str(next_mac_time), next_id)
                    <= (last_owner, str(last_mac_time), last_id)
                ):
                    raise SourceDataError("production roster pagination did not advance")
                last_owner, last_mac_time, last_id = next_owner, next_mac_time, next_id
                if len(page) < SOURCE_PAGE_SIZE:
                    break
        finally:
            conn.close()

    def _fetch_roster_rows_without_owner(
        self,
        start_dt: datetime,
        end_exclusive: datetime,
    ) -> Iterable[Dict[str, Any]]:
        """Cover source facts whose owner is NULL; NULL cannot be represented by IN (...)."""

        last_mac_time: Any = None
        last_id = 0
        conn = self._connection_factory("btyc")
        try:
            while True:
                continuation_sql = ""
                continuation_args: Tuple[Any, ...] = ()
                if last_mac_time is not None:
                    continuation_sql = (
                        "AND (l.mac_time > %s OR (l.mac_time=%s AND l.id>%s)) "
                    )
                    continuation_args = (last_mac_time, last_mac_time, last_id)
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT l.id AS source_cook_job_id,l.owner,l.mac_time AS source_mac_time,"
                        "l.sn,l.recipe_id,l.recipe_name,l.time AS duration_seconds,l.create_time,"
                        "l.end_time,l.whether,l.manual,r.name AS device_name,r.spec,r.robot_type,"
                        "r.hardware_version,r.latest_update_package,r.company_id,"
                        "COALESCE(c.common_name,c.company_name,'') AS customer_name,"
                        "COALESCE(c.geo_cityname,c.geo_pname,c.area_code,'') AS region "
                        "FROM sop_machinelog l FORCE INDEX(idx_owner_mac_time) "
                        "LEFT JOIN sop_robot r ON r.machinecode=l.sn "
                        "LEFT JOIN ums_company c ON c.id=l.owner "
                        "WHERE l.owner IS NULL AND l.mac_time >= %s AND l.mac_time < %s "
                        f"{continuation_sql}"
                        "AND l.sn IS NOT NULL AND l.sn != '' "
                        "ORDER BY l.mac_time,l.id LIMIT %s",
                        (start_dt, end_exclusive, *continuation_args, SOURCE_PAGE_SIZE),
                    )
                    page = [dict(row) for row in (cursor.fetchall() or [])]
                if not page:
                    break
                for row in page:
                    yield row
                last = page[-1]
                next_mac_time = last.get("source_mac_time")
                next_id = int(last.get("source_cook_job_id") or 0)
                if last_mac_time is not None and (str(next_mac_time), next_id) <= (str(last_mac_time), last_id):
                    raise SourceDataError("ownerless roster pagination did not advance")
                last_mac_time, last_id = next_mac_time, next_id
                if len(page) < SOURCE_PAGE_SIZE:
                    break
        finally:
            conn.close()

    def fetch_roster(self, start_date: date, end_date: date) -> List[Dict[str, Any]]:
        start_dt = datetime.combine(start_date, datetime.min.time())
        end_exclusive = datetime.combine(end_date + timedelta(days=1), datetime.min.time())
        grouped: Dict[Tuple[date, str], Dict[str, Any]] = {}

        def merge_job_row(row: Mapping[str, Any]) -> None:
            record_end = _as_datetime(row.get("create_time"))
            source_mac_time = _as_datetime(row.get("source_mac_time"))
            sn = str(row.get("sn") or "").strip()
            if record_end is None or source_mac_time is None or not sn:
                return
            stat_day = source_mac_time.date()
            if stat_day < start_date or stat_day > end_date:
                return
            duration = _positive_duration(row.get("duration_seconds"))
            cook_start = record_end - timedelta(seconds=duration) if duration else _as_datetime(row.get("end_time"))
            cook_start = cook_start or record_end
            item = grouped.setdefault((stat_day, sn), {
                "stat_date": stat_day,
                "sn": sn,
                "customer_name": row.get("customer_name"),
                "store_name": row.get("device_name"),
                "region": row.get("region"),
                "production_count": 0,
                "observed_job_count": 0,
                "jobs": [],
                "device_metadata": {},
            })
            item["observed_job_count"] = int(item.get("observed_job_count") or 0) + 1
            if not item.get("customer_name") and row.get("customer_name"):
                item["customer_name"] = row.get("customer_name")
            if not item.get("store_name") and row.get("device_name"):
                item["store_name"] = row.get("device_name")
            if not item.get("region") and row.get("region"):
                item["region"] = row.get("region")
            metadata = item.setdefault("device_metadata", {})
            for field in (
                "device_name", "spec", "robot_type", "hardware_version",
                "latest_update_package", "company_id",
            ):
                if row.get(field) not in (None, ""):
                    metadata[field] = row.get(field)
            item["jobs"].append({
                "id": row.get("source_cook_job_id"),
                "source_cook_job_id": row.get("source_cook_job_id"),
                "recipe_id": row.get("recipe_id"),
                "recipe_name": row.get("recipe_name"),
                "cook_start_time": cook_start,
                "cook_end_time": record_end,
                "duration_seconds": duration,
                "whether": row.get("whether"),
                "manual": row.get("manual"),
            })

        try:
            for row in self._fetch_daily_roster_rows(start_dt, end_exclusive):
                stat_value = _as_datetime(row.get("stat_date"))
                sn = str(row.get("sn") or "").strip()
                if stat_value is None or not sn:
                    continue
                stat_day = stat_value.date()
                if stat_day < start_date or stat_day > end_date:
                    continue
                key = (stat_day, sn)
                item = grouped.setdefault(key, {
                    "stat_date": stat_day,
                    "sn": sn,
                    "customer_name": row.get("customer_name"),
                    "store_name": row.get("store_name"),
                    "region": None,
                    "production_count": 0,
                    "observed_job_count": 0,
                    "jobs": [],
                    "device_metadata": {},
                })
                item["production_count"] += max(0, int(row.get("production_count") or 0))
            owner_ids = self._fetch_owner_ids()
            for offset in range(0, len(owner_ids), SOURCE_OWNER_CHUNK):
                for row in self._fetch_roster_rows_for_owners(
                    owner_ids[offset:offset + SOURCE_OWNER_CHUNK],
                    start_dt,
                    end_exclusive,
                ):
                    merge_job_row(row)
            for row in self._fetch_roster_rows_without_owner(start_dt, end_exclusive):
                merge_job_row(row)
        except Exception as exc:
            if isinstance(exc, SourceDataError):
                raise
            raise SourceDataError(f"production roster query failed: {exc}") from exc

        result = []
        for item in grouped.values():
            metadata = item["device_metadata"]
            item["production_count"] = max(
                int(item.get("production_count") or 0),
                int(item.pop("observed_job_count", 0) or 0),
            )
            item["rated_power_kw"] = infer_rated_power_kw(metadata)
            item["hardware_status"], item["hardware_reason"] = determine_hardware_status(metadata)
            item["jobs"].sort(key=lambda row: (row.get("cook_start_time") or datetime.min, row.get("id") or 0))
            result.append(item)
        return sorted(result, key=lambda row: (row["stat_date"], row["sn"]))

    @staticmethod
    def _seek_package_id(conn: Any, target: datetime, minimum_id: int, maximum_id: int) -> int:
        """Find a primary-key boundary for a timestamp without scanning machine_ftp.

        ``machine_ftp`` has no SN/time index in production.  IDs are insertion
        ordered, so bounded primary-key seeks establish a conservative window;
        callers rewind the lower boundary and extend the upper time by a late
        arrival guard before filtering exact timestamps in Python.
        """

        low, high = int(minimum_id), int(maximum_id)
        candidate = high + 1
        while low <= high:
            middle = (low + high) // 2
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id,create_time FROM machine_ftp FORCE INDEX(PRIMARY) "
                    "WHERE id >= %s ORDER BY id LIMIT 1",
                    (middle,),
                )
                row = cursor.fetchone()
            if not row:
                high = middle - 1
                continue
            row = dict(row)
            row_id = int(row.get("id") or middle)
            created = _as_datetime(row.get("create_time"))
            if created is not None and created >= target:
                candidate = min(candidate, row_id)
                high = middle - 1
            else:
                low = max(middle + 1, row_id + 1)
        return min(candidate, maximum_id + 1)

    def fetch_packages(
        self,
        sns: Sequence[str],
        start_date: date,
        end_date: date,
    ) -> Dict[str, List[Dict[str, Any]]]:
        by_sn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        unique_sns = sorted({str(sn).strip() for sn in sns if str(sn).strip()})
        if not unique_sns:
            return {}
        wanted_sns = set(unique_sns)
        range_start = datetime.combine(start_date - timedelta(days=1), datetime.min.time())
        range_end = datetime.combine(end_date + timedelta(days=2), datetime.min.time())
        try:
            conn = self._connection_factory("btyc")
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT MIN(id) AS min_id,MAX(id) AS max_id FROM machine_ftp")
                    limits = dict(cursor.fetchone() or {})
                minimum_id = int(limits.get("min_id") or 0)
                maximum_id = int(limits.get("max_id") or 0)
                if maximum_id <= 0:
                    return {}
                lower = self._seek_package_id(conn, range_start, minimum_id, maximum_id)
                upper_target = range_end + timedelta(days=PACKAGE_LATE_ARRIVAL_DAYS)
                upper = self._seek_package_id(conn, upper_target, minimum_id, maximum_id)
                lower = max(minimum_id, lower - PACKAGE_ID_REWIND)
                upper = maximum_id if upper > maximum_id else min(maximum_id, upper + PACKAGE_ID_REWIND)
                last_id = lower - 1
                while last_id < upper:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "SELECT id,sn,file_name,file_length,pic AS url,type,create_time,"
                            "update_time,cos_deleted FROM machine_ftp FORCE INDEX(PRIMARY) "
                            "WHERE id > %s AND id <= %s ORDER BY id LIMIT %s",
                            (last_id, upper, SOURCE_PAGE_SIZE),
                        )
                        rows = [dict(row) for row in (cursor.fetchall() or [])]
                    if not rows:
                        break
                    last_id = max(int(row.get("id") or 0) for row in rows)
                    for row in rows:
                        sn = str(row.get("sn") or "").strip()
                        created = _as_datetime(row.get("create_time"))
                        if sn in wanted_sns and created is not None and range_start <= created < range_end:
                            by_sn[sn].append(row)
                    if len(rows) < SOURCE_PAGE_SIZE:
                        break
            finally:
                conn.close()
        except Exception as exc:
            raise SourceDataError(f"log package query failed: {exc}") from exc
        for rows in by_sn.values():
            rows.sort(key=lambda row: (_as_datetime(row.get("create_time")) or datetime.min, int(row.get("id") or 0)))
        return dict(by_sn)


class HeatingRateMonitorService:
    def __init__(
        self,
        store: HeatingRateMonitorStore,
        source: HeatingRateSourceClient,
        prepare_package: Callable[[Mapping[str, Any]], Any],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(SHANGHAI),
    ) -> None:
        self.store = store
        self.source = source
        self.prepare_package = prepare_package
        self.clock = clock
        self._threads: Dict[str, threading.Thread] = {}
        self._threads_lock = threading.Lock()
        self._scheduler_started = False
        self._scheduler_lock = threading.Lock()
        self._stop = threading.Event()
        self.ready = False
        self.last_start_error: Optional[str] = None

    def start(self) -> None:
        """Install schema, recover stale work, and start the 06:00 scheduler."""

        try:
            self.store.ensure_schema()
            stale_before = self.clock().replace(tzinfo=None) - timedelta(minutes=WORKER_STALE_MINUTES)
            recovered = self.store.recover_stale_runs(stale_before)
            self.ready = True
            self.last_start_error = None
            _emit_monitor_event("heating_rate_monitor_ready", recovered_runs=len(recovered))
        except Exception as exc:
            self.ready = False
            self.last_start_error = str(exc)[:500]
            _emit_monitor_event(
                "heating_rate_monitor_startup_failed",
                level="error",
                error_stage="schema_or_recovery",
                error_type=type(exc).__name__,
            )
            return

        for run in self.store.list_runnable_runs():
            self.kick_run(run["run_id"])
        if os.getenv("HEATING_RATE_MONITOR_ENABLED", "1") != "1":
            return
        with self._scheduler_lock:
            if self._scheduler_started:
                return
            thread = threading.Thread(
                target=self._scheduler_loop,
                name="zhiku-heating-rate-scheduler",
                daemon=True,
            )
            thread.start()
            self._scheduler_started = True

    def stop(self) -> None:
        self._stop.set()

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.schedule_if_due()
                for run in self.store.list_runnable_runs():
                    self.kick_run(run["run_id"])
            except Exception as exc:
                _emit_monitor_event(
                    "heating_rate_scheduler_cycle_failed",
                    level="error",
                    error_stage="scheduler_cycle",
                    error_type=type(exc).__name__,
                )
            self._stop.wait(SCHEDULER_POLL_SECONDS)

    def schedule_if_due(self) -> Optional[Dict[str, Any]]:
        now = self.clock().astimezone(SHANGHAI)
        if now.hour < SCHEDULE_HOUR:
            return None
        target = now.date() - timedelta(days=1)
        start = target - timedelta(days=SCHEDULE_LOOKBACK_DAYS - 1)
        schedule_key = f"daily-{target.isoformat()}"
        try:
            run = self.store.create_run(
                start,
                target,
                created_by="scheduler",
                trigger_type="scheduled",
                schedule_key=schedule_key,
            )
        except StoreConflict:
            return None
        _emit_monitor_event(
            "heating_rate_run_scheduled",
            run_id=run.get("run_id"),
            start_date=start.isoformat(),
            end_date=target.isoformat(),
            trigger_type="scheduled",
        )
        self.kick_run(run["run_id"])
        return run

    def kick_run(self, run_id: str) -> None:
        clean_id = str(run_id)
        with self._threads_lock:
            current = self._threads.get(clean_id)
            if current and current.is_alive():
                return
            thread = threading.Thread(
                target=self._run_guarded,
                args=(clean_id,),
                name=f"zhiku-heating-rate-{clean_id[:8]}",
                daemon=True,
            )
            self._threads[clean_id] = thread
            thread.start()

    def _run_guarded(self, run_id: str) -> None:
        try:
            self.process_run(run_id)
        except Exception as exc:
            try:
                self.store.fail_run(
                    run_id,
                    "worker",
                    "任务执行失败，请由管理员依据 run_id 查看服务日志。",
                )
            except Exception as secondary:
                _emit_monitor_event(
                    "heating_rate_run_fail_state_persistence_failed",
                    level="error",
                    run_id=run_id,
                    error_stage="fail_state_persistence",
                    error_type=type(secondary).__name__,
                )
            _emit_monitor_event(
                "heating_rate_run_failed",
                level="error",
                run_id=run_id,
                error_stage="worker",
                error_type=type(exc).__name__,
            )
        finally:
            with self._threads_lock:
                self._threads.pop(run_id, None)

    def process_run(self, run_id: str) -> Dict[str, Any]:
        with self.store.advisory_lock(timeout_seconds=0) as acquired:
            if not acquired:
                _emit_monitor_event("heating_rate_run_lock_busy", level="warn", run_id=run_id)
                return self.store.get_run(run_id)
            if not self.store.claim_run(run_id):
                return self.store.get_run(run_id)
            run = self.store.get_run(run_id)
            start_date, end_date = validate_date_range(run["start_date"], run["end_date"])
            _emit_monitor_event(
                "heating_rate_run_started",
                run_id=run_id,
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                trigger_type=run.get("trigger_type"),
            )
            try:
                threshold_loader = getattr(self.store, "active_thresholds", None)
                threshold_cache = threshold_loader() if callable(threshold_loader) else None
                stat_day = start_date
                while stat_day <= end_date:
                    source_roster = self.source.fetch_roster(stat_day, stat_day)
                    roster: List[Dict[str, Any]] = []
                    for source_item in source_roster:
                        if isinstance(source_item, Mapping):
                            item = dict(source_item)
                        else:
                            item = {
                                "sn": None,
                                "jobs": [],
                                "roster_validation_error": "invalid_source_row",
                            }
                        # The query window, not a mutable source field, defines
                        # the durable natural day for every roster item.
                        item["stat_date"] = stat_day
                        roster.append(item)
                    self.store.initialize_run_items(run_id, roster)
                    pending_sn_loader = getattr(self.store, "pending_run_item_sns", None)
                    if callable(pending_sn_loader):
                        pending_sns = pending_sn_loader(run_id, stat_day)
                        day_packages: Optional[Dict[str, List[Dict[str, Any]]]] = self.source.fetch_packages(
                            pending_sns, stat_day, stat_day
                        )
                    else:
                        day_packages = None
                    while True:
                        day_items = self.store.pending_run_items(
                            run_id,
                            stat_day,
                            limit=SOURCE_SN_CHUNK,
                        )
                        if not day_items:
                            break
                        packages = day_packages
                        if packages is None:
                            packages = self.source.fetch_packages(
                                [row["sn"] for row in day_items],
                                stat_day,
                                stat_day,
                            )
                        history_loader = getattr(self.store, "histories_for_sns", None)
                        history_cache = (
                            history_loader([row["sn"] for row in day_items], stat_day)
                            if callable(history_loader)
                            else None
                        )
                        for item in day_items:
                            item_day = item["stat_date"]
                            sn = item["sn"]
                            self.store.mark_item_running(run_id, item_day, sn)
                            try:
                                # Parsed evidence can expand far beyond ZIP size;
                                # its cache lifetime is exactly one machine-day.
                                fact = self._calculate_item(
                                    run_id,
                                    item,
                                    packages.get(sn) or [],
                                    {},
                                )
                                fact_id = self.store.upsert_daily_fact(fact)
                                classify_kwargs: Dict[str, Any] = {}
                                if threshold_cache is not None:
                                    power = fact.get("rated_power_kw")
                                    classify_kwargs["threshold"] = (
                                        threshold_cache.get(float(power)) if power is not None else None
                                    )
                                if history_cache is not None:
                                    classify_kwargs["history"] = history_cache.get(str(sn), [])
                                classification = self._classify_fact(
                                    fact_id, fact, **classify_kwargs
                                )
                                self.store.upsert_classification(fact_id, classification)
                                if fact.get("failure_reason") == "invalid_roster_item":
                                    self.store.finish_item(
                                        run_id,
                                        item_day,
                                        sn,
                                        failed=True,
                                        error_stage="roster_validation",
                                        error_message="源名单条目校验失败",
                                    )
                                else:
                                    self.store.finish_item(run_id, item_day, sn)
                            except Exception as exc:
                                failure_fact = self._base_fact(run_id, item)
                                failure_fact.update({
                                    "calculation_status": "source_failed",
                                    "failure_reason": "item_processing_failed",
                                    "lineage": {
                                        "error_type": type(exc).__name__,
                                        "stage": "item_processing",
                                    },
                                })
                                try:
                                    fact_id = self.store.upsert_daily_fact(failure_fact)
                                    self.store.upsert_classification(
                                        fact_id,
                                        {
                                            "classification_key": f"{ALGORITHM_VERSION}:item-processing-failed",
                                            "risk_status": "no_valid_measurement",
                                            "rolling_risk_status": "insufficient_evidence",
                                        },
                                    )
                                finally:
                                    self.store.finish_item(
                                        run_id,
                                        item_day,
                                        sn,
                                        failed=True,
                                        error_stage="item_processing",
                                        error_message="单台温升证据处理失败",
                                    )
                    stat_day += timedelta(days=1)
            except SourceDataError as exc:
                public_message = "公司源数据读取失败；系统将在有限次数内自动重试。"
                retrying = self.store.defer_run_retry(
                    run_id,
                    "source_roster",
                    public_message,
                    max_retries=MAX_SOURCE_RETRIES,
                )
                if retrying:
                    _emit_monitor_event(
                        "heating_rate_run_retry_scheduled",
                        level="warn",
                        run_id=run_id,
                        error_stage="source_roster",
                        error_type=type(exc).__name__,
                    )
                else:
                    self.store.fail_run(
                        run_id,
                        "source_roster",
                        "公司源数据读取连续失败，已达到自动重试上限。",
                        status="source_failed",
                    )
                    _emit_monitor_event(
                        "heating_rate_run_source_failed",
                        level="error",
                        run_id=run_id,
                        error_stage="source_roster",
                        error_type=type(exc).__name__,
                    )
                return self.store.get_run(run_id)
            result = self.store.finalize_run(run_id)
            _emit_monitor_event(
                "heating_rate_run_completed",
                run_id=run_id,
                status=result.get("status"),
                total_count=int(result.get("total_count") or 0),
                completed_count=int(result.get("completed_count") or 0),
                failed_count=int(result.get("failed_count") or 0),
            )
            return result

    @staticmethod
    def _base_fact(run_id: str, item: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "stat_date": item.get("stat_date"),
            "sn": item.get("sn"),
            "algorithm_version": ALGORITHM_VERSION,
            "roster_status": "produced",
            "calculation_status": "not_run",
            "failure_reason": None,
            "customer_name": item.get("customer_name"),
            "store_name": item.get("store_name"),
            "region": item.get("region"),
            "rated_power_kw": item.get("rated_power_kw"),
            "hardware_status": item.get("hardware_status") or "unknown",
            "hardware_reason": item.get("hardware_reason"),
            "production_count": int(item.get("production_count") or 0),
            "run_id": run_id,
            "power_quality": {},
            "sample_info": {},
            "fit_points": [],
            "power_points": [],
            "skipped_jobs": [],
            "other_jobs": [],
            "source": {},
            "lineage": {
                "roster_source": "btyc_statics.robot_cook_day",
                "job_source": "btyc.sop_machinelog",
                "timezone": "Asia/Shanghai",
                "algorithm_version": ALGORITHM_VERSION,
            },
        }

    @staticmethod
    def _candidate_packages(job: Mapping[str, Any], packages: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
        job_time = _as_datetime(job.get("cook_end_time")) or datetime.min
        candidates = [row for row in packages if not bool(row.get("cos_deleted")) and row.get("url")]
        candidates.sort(
            key=lambda row: (
                abs(((_as_datetime(row.get("create_time")) or datetime.min) - job_time).total_seconds()),
                -int(row.get("id") or 0),
            )
        )
        return candidates[:MAX_PACKAGES_PER_DEVICE_DAY]

    def _package_evidence(
        self,
        package: Mapping[str, Any],
        cache: Dict[int, Any],
    ) -> RawPackageEvidence:
        package_id = int(package.get("id") or 0)
        cached = cache.get(package_id)
        if isinstance(cached, Exception):
            raise cached
        if isinstance(cached, RawPackageEvidence):
            return cached
        try:
            # Retain at most one parsed package per machine-day.  A package can
            # contain many raw points; a run-wide cache would exhaust the 1 GB
            # API container long before a company-wide batch finished.
            cache.clear()
            directory = self.prepare_package(package)
            evidence = RawPackageEvidence.from_directory(package, directory)
            cache[package_id] = evidence
            return evidence
        except RawEvidenceBudgetError as exc:
            cache[package_id] = exc
            raise
        except Exception as exc:
            detail = str(exc)
            if "raw_zip_budget_exceeded" in detail:
                wrapped = RawEvidenceBudgetError("raw_zip_budget_exceeded")
            else:
                wrapped = SourceDataError(f"package {package_id} preparation failed: {detail}")
            cache[package_id] = wrapped
            raise wrapped

    def _evaluate_job(
        self,
        job: Mapping[str, Any],
        rated_power_kw: Optional[float],
        packages: Sequence[Mapping[str, Any]],
        evidence_cache: Dict[int, Any],
    ) -> Dict[str, Any]:
        if int(job.get("whether") if job.get("whether") is not None else -1) != 2:
            return {"calculation_status": "invalid", "failure_reason": "cook_not_successful"}
        candidates = self._candidate_packages(job, packages)
        if not candidates:
            return {"calculation_status": "log_delayed", "failure_reason": "log_delayed"}
        failures: List[Dict[str, Any]] = []
        for package in candidates:
            try:
                evidence = self._package_evidence(package, evidence_cache)
                result = evidence.evaluate_job(job, rated_power_kw)
            except RawEvidenceBudgetError as exc:
                failures.append({
                    "calculation_status": "invalid",
                    "failure_reason": str(exc),
                })
                continue
            except Exception as exc:
                failures.append({"failure_reason": "log_delayed", "detail": str(exc)[:500]})
                continue
            result["source_file_id"] = package.get("id")
            result["source"] = {
                "source_file_id": package.get("id"),
                "file_name": package.get("file_name"),
                "package_create_time": package.get("create_time"),
                "raw_temperature_file": result.get("raw_temperature_file"),
                "file_evidence": evidence.file_evidence,
            }
            if result.get("calculation_status") == STATUS_VALID:
                return result
            failures.append(result)
        if failures:
            non_delay = [row for row in failures if row.get("failure_reason") != "log_delayed"]
            return dict(non_delay[-1] if non_delay else failures[-1])
        return {"calculation_status": "log_delayed", "failure_reason": "log_delayed"}

    def _calculate_item(
        self,
        run_id: str,
        item: Mapping[str, Any],
        packages: Sequence[Mapping[str, Any]],
        evidence_cache: Dict[int, Any],
    ) -> Dict[str, Any]:
        base = self._base_fact(run_id, item)
        roster_validation_error = str(item.get("roster_validation_error") or "").strip()
        if roster_validation_error:
            base.update({
                "calculation_status": "source_failed",
                "failure_reason": "invalid_roster_item",
                "lineage": {
                    **base["lineage"],
                    "stage": "roster_validation",
                    "reason_codes": sorted(set(roster_validation_error.split(","))),
                },
            })
            return base
        jobs = list(item.get("jobs") or [])
        evaluated: Dict[Any, Dict[str, Any]] = {}

        def evaluator(job: Mapping[str, Any]) -> Mapping[str, Any]:
            result = self._evaluate_job(job, item.get("rated_power_kw"), packages, evidence_cache)
            evaluated[job.get("id")] = dict(result)
            return result

        selection = select_first_qualified_job(jobs, evaluator)
        selected = selection.get("selected_job")
        measurement = selection.get("measurement")
        if not selected or not measurement:
            inferred = [
                row for row in evaluated.values()
                if row.get("rated_power_kw") in (12.0, 15.0)
            ]
            inferred_powers = {float(row["rated_power_kw"]) for row in inferred}
            if len(inferred_powers) == 1:
                base["rated_power_kw"] = inferred_powers.pop()
                power_sources = {
                    str(row.get("rated_power_source"))
                    for row in inferred if row.get("rated_power_source")
                }
                if len(power_sources) == 1:
                    base["lineage"]["rated_power_source"] = power_sources.pop()
            reasons = [row.get("failure_reason") for row in selection.get("skipped_jobs") or []]
            delayed_only = bool(reasons) and all(reason in {"log_delayed", "cook_not_successful"} for reason in reasons)
            status = "log_delayed" if delayed_only and "log_delayed" in reasons else "no_qualified_job"
            base.update({
                "calculation_status": status,
                "failure_reason": "log_delayed" if status == "log_delayed" else (reasons[-1] if reasons else "no_qualified_job"),
                "skipped_jobs": selection.get("skipped_jobs") or [],
                "other_jobs": selection.get("other_jobs") or [],
                "lineage": {
                    **base["lineage"],
                    "source_job_count": len(jobs),
                    "candidate_package_count": len(packages),
                },
            })
            return base

        cook_start = _as_datetime(selected.get("cook_start_time"))
        fit_start_seconds = float(measurement.get("fit_start_seconds") or 0)
        fit_end_seconds = float(measurement.get("fit_end_seconds") or 0)
        source = measurement.get("source") or {}
        base.update({
            "calculation_status": "valid",
            "failure_reason": None,
            "rated_power_kw": measurement.get("rated_power_kw") or item.get("rated_power_kw"),
            "source_file_id": measurement.get("source_file_id"),
            "cook_job_id": selected.get("source_cook_job_id") or selected.get("id"),
            "selected_job_name": selected.get("recipe_name"),
            "t_raw_c_per_second": measurement.get("t_raw_c_per_second"),
            "r_squared": measurement.get("r_squared"),
            "fit_point_count": measurement.get("fit_point_count"),
            "fit_start_c": measurement.get("observed_start_c"),
            "fit_end_c": measurement.get("observed_end_c"),
            "fit_start_time": cook_start + timedelta(seconds=fit_start_seconds) if cook_start else None,
            "fit_end_time": cook_start + timedelta(seconds=fit_end_seconds) if cook_start else None,
            "fit_duration_seconds": measurement.get("fit_duration_seconds"),
            "sample_interval_seconds": measurement.get("sample_interval_seconds"),
            "max_sample_gap_seconds": measurement.get("max_sample_gap_seconds"),
            "power_quality": measurement.get("power_quality") or {},
            "sample_info": measurement.get("sample_info") or {},
            "fit_points": measurement.get("fit_points") or [],
            "power_points": measurement.get("power_points") or [],
            "skipped_jobs": selection.get("skipped_jobs") or [],
            "other_jobs": selection.get("other_jobs") or [],
            "source": source,
            "lineage": {
                **base["lineage"],
                "source_job_count": len(jobs),
                "selected_source_job_id": selected.get("source_cook_job_id") or selected.get("id"),
                "selected_source_file_id": measurement.get("source_file_id"),
                "raw_temperature_file": measurement.get("raw_temperature_file"),
                "rated_power_source": measurement.get("rated_power_source") or "device_metadata",
            },
        })
        return base

    def _classify_fact(
        self,
        fact_id: int,
        fact: Mapping[str, Any],
        *,
        threshold: Any = _UNSET,
        history: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if threshold is _UNSET:
            threshold = self.store.active_threshold(fact.get("rated_power_kw"))
        daily = classify_heating_rate(
            fact.get("t_raw_c_per_second") if fact.get("calculation_status") == "valid" else None,
            hardware_status=str(fact.get("hardware_status") or "unknown"),
            threshold_version=threshold,
        )
        if history is None:
            history = self.store.history(fact.get("sn"), fact.get("stat_date"))
        current_day = str(fact.get("stat_date"))
        rows = [row for row in history if str(row.get("stat_date")) != current_day]
        rows.append({
            "stat_date": current_day,
            "calculation_status": fact.get("calculation_status"),
            "t_raw_c_per_second": fact.get("t_raw_c_per_second"),
            "risk_status": daily.get("risk_status"),
        })
        rolling = rolling_five_day_summary(rows, threshold_version=threshold)
        valid_days = int(rolling.get("valid_days") or 0)
        if valid_days >= 3 and fact.get("hardware_status") == "not_applicable":
            rolling["rolling_status"] = "hardware_not_applicable"
        elif valid_days >= 3 and fact.get("hardware_status") != "applicable":
            rolling["rolling_status"] = "hardware_pending_validation"

        ordered = sorted(rows, key=lambda row: str(row.get("stat_date") or ""), reverse=True)
        consecutive = 0
        for row in ordered:
            if row.get("risk_status") in {"a_candidate", "b_candidate"}:
                consecutive += 1
            else:
                break
        threshold_key = (threshold or {}).get("version") or "no-active-threshold"
        return {
            "classification_key": f"{ALGORITHM_VERSION}:{threshold_key}:{fact.get('hardware_status')}",
            "threshold_version": daily.get("threshold_version"),
            "risk_status": daily.get("risk_status") or "no_valid_measurement",
            "rolling_risk_status": rolling.get("rolling_status") or "insufficient_evidence",
            "median_t_raw_c_per_second": rolling.get("median_t_raw_c_per_second"),
            "valid_days_5": valid_days,
            "a_candidate_days_5": int(rolling.get("a_candidate_days") or 0),
            "b_candidate_days_5": int(rolling.get("b_candidate_days") or 0),
            "consecutive_abnormal_days": consecutive,
        }


def _filter_payload(**values: Any) -> Dict[str, Any]:
    payload = {key: value for key, value in values.items() if value not in (None, "", False)}
    if "rated_power_kw" in payload:
        payload["power_kw"] = payload.pop("rated_power_kw")
    if payload.get("consecutive_abnormal") is True:
        payload["consecutive_abnormal"] = 1
    return payload


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, StoreValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, StoreNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, StoreConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, StoreError):
        return HTTPException(status_code=500, detail="每日温升监控存储操作失败")
    return HTTPException(status_code=500, detail="每日温升监控服务失败")


def _csv_safe(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    text = str(value)
    if text.lstrip()[:1] in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def render_export_csv(rows: Sequence[Mapping[str, Any]]) -> bytes:
    fields = (
        ("日期", "stat_date"), ("SN", "sn"), ("客户", "customer_name"),
        ("门店", "store_name"), ("地区", "region"), ("额定功率kW", "rated_power_kw"),
        ("硬件适用性", "hardware_status"), ("硬件说明", "hardware_reason"),
        ("生产次数", "production_count"), ("名单状态", "roster_status"),
        ("计算状态", "calculation_status"), ("失败原因", "failure_reason"),
        ("T_raw_C_per_s", "t_raw_c_per_second"), ("R_squared", "r_squared"),
        ("拟合点数", "fit_point_count"), ("拟合时长s", "fit_duration_seconds"),
        ("采样间隔s", "sample_interval_seconds"), ("单日风险", "risk_status"),
        ("近5日中位数", "median_t_raw_c_per_second"), ("近5日有效数", "valid_days"),
        ("近5日A候选数", "a_candidate_days"), ("近5日B候选数", "b_candidate_days"),
        ("连续异常日", "consecutive_abnormal_days"), ("阈值版本", "threshold_version"),
        ("算法版本", "algorithm_version"), ("source_file_id", "source_file_id"),
        ("cook_job_id", "cook_job_id"), ("批次ID", "run_id"), ("更新时间", "updated_at"),
    )
    stream = StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow([label for label, _ in fields])
    for row in rows:
        writer.writerow([_csv_safe(row.get(key)) for _, key in fields])
    return ("\ufeff" + stream.getvalue()).encode("utf-8")


def build_router(
    service: HeatingRateMonitorService,
    *,
    require_auth: Callable[..., str],
    require_admin: Callable[..., str],
    audit_event: Callable[..., None],
) -> APIRouter:
    router = APIRouter(prefix="/api/heating-rate-monitor", tags=["heating-rate-monitor"])

    def common_filters(
        start_date: str,
        end_date: str,
        sn: str,
        customer: str,
        store: str,
        region: str,
        rated_power_kw: Optional[float],
        hardware_status: str,
        calculation_status: str,
        risk_status: str,
        min_r_squared: Optional[float],
        min_valid_days: Optional[int],
        consecutive_abnormal: bool,
    ) -> Dict[str, Any]:
        return _filter_payload(
            start_date=start_date,
            end_date=end_date,
            sn=sn,
            customer=customer,
            store=store,
            region=region,
            rated_power_kw=rated_power_kw,
            hardware_status=hardware_status,
            calculation_status=calculation_status,
            risk_status=risk_status,
            min_r_squared=min_r_squared,
            min_valid_days=min_valid_days,
            consecutive_abnormal=consecutive_abnormal,
        )

    @router.get("/overview")
    def overview(
        start_date: str = Query(""), end_date: str = Query(""), sn: str = Query(""),
        customer: str = Query(""), store: str = Query(""), region: str = Query(""),
        rated_power_kw: Optional[float] = Query(None), hardware_status: str = Query(""),
        calculation_status: str = Query(""), risk_status: str = Query(""),
        min_r_squared: Optional[float] = Query(None), min_valid_days: Optional[int] = Query(None),
        consecutive_abnormal: bool = Query(False), authorization: str = Header(None),
    ) -> Dict[str, Any]:
        require_auth(authorization=authorization)
        filters = common_filters(
            start_date, end_date, sn, customer, store, region, rated_power_kw,
            hardware_status, calculation_status, risk_status, min_r_squared,
            min_valid_days, consecutive_abnormal,
        )
        try:
            return service.store.overview(filters)
        except Exception as exc:
            raise _http_error(exc)

    @router.get("/daily")
    def daily(
        start_date: str = Query(""), end_date: str = Query(""), sn: str = Query(""),
        customer: str = Query(""), store: str = Query(""), region: str = Query(""),
        rated_power_kw: Optional[float] = Query(None), hardware_status: str = Query(""),
        calculation_status: str = Query(""), risk_status: str = Query(""),
        min_r_squared: Optional[float] = Query(None), min_valid_days: Optional[int] = Query(None),
        consecutive_abnormal: bool = Query(False), limit: int = Query(100), offset: int = Query(0),
        authorization: str = Header(None),
    ) -> Dict[str, Any]:
        require_auth(authorization=authorization)
        filters = common_filters(
            start_date, end_date, sn, customer, store, region, rated_power_kw,
            hardware_status, calculation_status, risk_status, min_r_squared,
            min_valid_days, consecutive_abnormal,
        )
        try:
            return service.store.daily(filters, limit=limit, offset=offset)
        except Exception as exc:
            raise _http_error(exc)

    @router.get("/export.csv")
    def export_csv(
        request: Request,
        start_date: str = Query(""), end_date: str = Query(""), sn: str = Query(""),
        customer: str = Query(""), store: str = Query(""), region: str = Query(""),
        rated_power_kw: Optional[float] = Query(None), hardware_status: str = Query(""),
        calculation_status: str = Query(""), risk_status: str = Query(""),
        min_r_squared: Optional[float] = Query(None), min_valid_days: Optional[int] = Query(None),
        consecutive_abnormal: bool = Query(False), authorization: str = Header(None),
    ) -> StreamingResponse:
        username = require_auth(authorization=authorization)
        filters = common_filters(
            start_date, end_date, sn, customer, store, region, rated_power_kw,
            hardware_status, calculation_status, risk_status, min_r_squared,
            min_valid_days, consecutive_abnormal,
        )
        try:
            rows = service.store.export_rows(filters, max_rows=MAX_EXPORT_ROWS)
        except Exception as exc:
            raise _http_error(exc)
        audit_event(
            username,
            "heating_rate_monitor_export",
            request,
            detail={"filters": filters, "row_count": len(rows), "algorithm_version": ALGORITHM_VERSION},
        )
        payload = render_export_csv(rows)
        return StreamingResponse(
            iter([payload]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=heating_rate_monitor.csv"},
        )

    @router.post("/runs", status_code=202)
    def create_run(
        payload: HeatingRateRunRequest,
        request: Request,
        authorization: str = Header(None),
    ) -> Dict[str, Any]:
        username = require_admin(authorization=authorization)
        try:
            run = service.store.create_run(
                payload.start_date,
                payload.end_date,
                created_by=username,
                trigger_type="manual",
            )
        except Exception as exc:
            raise _http_error(exc)
        audit_event(
            username,
            "heating_rate_monitor_run_create",
            request,
            detail={
                "run_id": run.get("run_id"),
                "start_date": payload.start_date,
                "end_date": payload.end_date,
                "algorithm_version": ALGORITHM_VERSION,
            },
        )
        service.kick_run(run["run_id"])
        return run

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, authorization: str = Header(None)) -> Dict[str, Any]:
        require_admin(authorization=authorization)
        try:
            return service.store.get_run(run_id)
        except Exception as exc:
            raise _http_error(exc)

    @router.get("/{sn}/trend")
    def trend(sn: str, authorization: str = Header(None)) -> Dict[str, Any]:
        require_auth(authorization=authorization)
        try:
            return service.store.trend(sn)
        except Exception as exc:
            raise _http_error(exc)

    @router.get("/{sn}/{day}/detail")
    def detail(sn: str, day: str, authorization: str = Header(None)) -> Dict[str, Any]:
        require_auth(authorization=authorization)
        try:
            return service.store.detail(sn, day)
        except Exception as exc:
            raise _http_error(exc)

    return router


def register_heating_rate_monitor(
    app: Any,
    *,
    local_connection_factory: Callable[[], Any],
    source_connection_factory: Callable[[str], Any],
    prepare_package: Callable[[Mapping[str, Any]], Any],
    require_auth: Callable[..., str],
    require_admin: Callable[..., str],
    audit_event: Callable[..., None],
) -> HeatingRateMonitorService:
    store = HeatingRateMonitorStore(local_connection_factory)
    source = HeatingRateSourceClient(source_connection_factory)
    service = HeatingRateMonitorService(store, source, prepare_package)
    app.include_router(
        build_router(
            service,
            require_auth=require_auth,
            require_admin=require_admin,
            audit_event=audit_event,
        )
    )
    app.add_event_handler("startup", service.start)
    app.add_event_handler("shutdown", service.stop)
    app.state.heating_rate_monitor_service = service
    return service
