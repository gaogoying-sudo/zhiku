# -*- coding: utf-8 -*-
"""MySQL persistence and query contract for the daily heating-rate monitor.

The store is deliberately dependency-injected: callers provide a local MySQL
connection factory, while tests use scripted fake connections.  It contains no
FastAPI globals and never opens the production source database.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple


ALGORITHM_VERSION = "c1_ols_50_150_v1"
RUN_LOCK_NAME = "zhiku:heating-rate-monitor:v1"
RUN_CREATION_LOCK_NAME = "zhiku:heating-rate-monitor:create:v1"
MAX_PAGE_SIZE = 500
MAX_EXPORT_ROWS = 100_000
MAX_MANUAL_RUN_DAYS = 31
RUN_ITEM_BATCH_SIZE = 500

TABLE_NAMES = (
    "heating_rate_threshold_versions",
    "heating_rate_monitor_runs",
    "heating_rate_monitor_run_items",
    "heating_rate_daily_facts",
    "heating_rate_daily_classifications",
)

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS heating_rate_threshold_versions (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        version VARCHAR(96) NOT NULL,
        algorithm_version VARCHAR(96) NOT NULL,
        rated_power_kw DECIMAL(6,2) NOT NULL,
        hardware_scope VARCHAR(160) NOT NULL DEFAULT 'verified_new_iron_sa50',
        status VARCHAR(16) NOT NULL,
        a_threshold_c_per_second DECIMAL(10,5) NULL,
        b_threshold_c_per_second DECIMAL(10,5) NULL,
        source_ref VARCHAR(500) NOT NULL,
        notes TEXT NULL,
        effective_at DATETIME NULL,
        retired_at DATETIME NULL,
        created_by VARCHAR(64) NOT NULL DEFAULT 'system',
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uniq_heating_threshold_version(version),
        INDEX idx_heating_threshold_active(rated_power_kw, hardware_scope, status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS heating_rate_monitor_runs (
        run_id CHAR(36) PRIMARY KEY,
        schedule_key VARCHAR(64) NULL,
        trigger_type VARCHAR(24) NOT NULL,
        start_date DATE NOT NULL,
        end_date DATE NOT NULL,
        algorithm_version VARCHAR(96) NOT NULL,
        status VARCHAR(24) NOT NULL DEFAULT 'queued',
        current_stage VARCHAR(64) NULL,
        total_count INT NOT NULL DEFAULT 0,
        completed_count INT NOT NULL DEFAULT 0,
        failed_count INT NOT NULL DEFAULT 0,
        progress_percent DECIMAL(6,2) NOT NULL DEFAULT 0,
        retry_count INT NOT NULL DEFAULT 0,
        retry_status VARCHAR(24) NOT NULL DEFAULT 'not_needed',
        error_stage VARCHAR(64) NULL,
        error_message TEXT NULL,
        created_by VARCHAR(64) NOT NULL,
        requested_at DATETIME NOT NULL,
        started_at DATETIME NULL,
        finished_at DATETIME NULL,
        heartbeat_at DATETIME NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uniq_heating_schedule(schedule_key),
        INDEX idx_heating_run_status(status, updated_at),
        INDEX idx_heating_run_range(start_date, end_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS heating_rate_monitor_run_items (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        run_id CHAR(36) NOT NULL,
        stat_date DATE NOT NULL,
        sn VARCHAR(64) NOT NULL,
        roster_json LONGTEXT NULL,
        status VARCHAR(24) NOT NULL DEFAULT 'queued',
        current_stage VARCHAR(64) NULL,
        attempt_count INT NOT NULL DEFAULT 0,
        error_stage VARCHAR(64) NULL,
        error_message TEXT NULL,
        started_at DATETIME NULL,
        finished_at DATETIME NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uniq_heating_run_item(run_id, stat_date, sn),
        INDEX idx_heating_item_queue(run_id, status, stat_date, sn),
        INDEX idx_heating_item_device(sn, stat_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS heating_rate_daily_facts (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        stat_date DATE NOT NULL,
        sn VARCHAR(64) NOT NULL,
        algorithm_version VARCHAR(96) NOT NULL,
        roster_status VARCHAR(24) NOT NULL,
        calculation_status VARCHAR(32) NOT NULL,
        failure_reason VARCHAR(96) NULL,
        customer_name VARCHAR(255) NULL,
        store_name VARCHAR(255) NULL,
        region VARCHAR(255) NULL,
        rated_power_kw DECIMAL(6,2) NULL,
        hardware_status VARCHAR(48) NOT NULL DEFAULT 'unknown',
        hardware_reason VARCHAR(255) NULL,
        production_count INT NOT NULL DEFAULT 0,
        source_file_id BIGINT NULL,
        cook_job_id BIGINT NULL,
        selected_job_name VARCHAR(255) NULL,
        t_raw_c_per_second DECIMAL(12,6) NULL,
        r_squared DECIMAL(10,7) NULL,
        fit_point_count INT NULL,
        fit_start_c DECIMAL(8,3) NULL,
        fit_end_c DECIMAL(8,3) NULL,
        fit_start_time DATETIME(6) NULL,
        fit_end_time DATETIME(6) NULL,
        fit_duration_seconds DECIMAL(12,4) NULL,
        sample_interval_seconds DECIMAL(10,6) NULL,
        max_sample_gap_seconds DECIMAL(10,6) NULL,
        power_quality_json LONGTEXT NULL,
        sample_info_json LONGTEXT NULL,
        fit_points_json LONGTEXT NULL,
        power_points_json LONGTEXT NULL,
        skipped_jobs_json LONGTEXT NULL,
        other_jobs_json LONGTEXT NULL,
        source_json LONGTEXT NULL,
        lineage_json LONGTEXT NULL,
        run_id CHAR(36) NOT NULL,
        calculated_at DATETIME NULL,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uniq_heating_daily_fact(stat_date, sn, algorithm_version),
        INDEX idx_heating_fact_day_status(stat_date, calculation_status),
        INDEX idx_heating_fact_device(sn, stat_date),
        INDEX idx_heating_fact_dimensions(stat_date, rated_power_kw, hardware_status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS heating_rate_daily_classifications (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        fact_id BIGINT NOT NULL,
        classification_key VARCHAR(160) NOT NULL,
        threshold_version VARCHAR(96) NULL,
        risk_status VARCHAR(48) NOT NULL,
        rolling_risk_status VARCHAR(48) NULL,
        median_t_raw_c_per_second DECIMAL(12,6) NULL,
        valid_days_5 INT NOT NULL DEFAULT 0,
        a_candidate_days_5 INT NOT NULL DEFAULT 0,
        b_candidate_days_5 INT NOT NULL DEFAULT 0,
        consecutive_abnormal_days INT NOT NULL DEFAULT 0,
        is_current TINYINT NOT NULL DEFAULT 1,
        classified_at DATETIME NOT NULL,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uniq_heating_fact_classification(fact_id, classification_key),
        INDEX idx_heating_class_current(fact_id, is_current),
        INDEX idx_heating_class_risk(risk_status, rolling_risk_status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)

SCHEMA_MIGRATIONS = (
    "ALTER TABLE heating_rate_monitor_run_items ADD COLUMN roster_json LONGTEXT NULL AFTER sn",
    "ALTER TABLE heating_rate_daily_facts ADD COLUMN source_file_id BIGINT NULL AFTER production_count",
    "ALTER TABLE heating_rate_daily_facts ADD COLUMN cook_job_id BIGINT NULL AFTER source_file_id",
    "UPDATE heating_rate_daily_facts SET source_file_id=COALESCE(source_file_id, selected_source_file_id)",
    "UPDATE heating_rate_daily_facts SET cook_job_id=COALESCE(cook_job_id, selected_cook_job_id)",
)

THRESHOLD_SEEDS = (
    {
        "version": "report_15kw_v1",
        "power": 15.0,
        "status": "active",
        "a": 4.77,
        "b": 3.83,
        "source": "起火风险监控策略整合分析报告：15kW 报告建议值",
        "notes": "正常>=4.77；3.83<=A候选<4.77；B候选<3.83℃/s",
    },
    {
        "version": "report_12kw_body_draft_v1",
        "power": 12.0,
        "status": "draft",
        "a": 3.73,
        "b": 2.96,
        "source": "起火风险监控策略整合分析报告正文：12kW 3.73/2.96",
        "notes": "与图表冲突；仅留档，禁止用于正式分类",
    },
    {
        "version": "report_12kw_chart_draft_v1",
        "power": 12.0,
        "status": "draft",
        "a": 3.71,
        "b": 3.02,
        "source": "起火风险监控策略整合分析报告图表：12kW 3.71/3.02",
        "notes": "与正文冲突；仅留档，禁止用于正式分类",
    },
)


class StoreError(RuntimeError):
    """Base error suitable for translation at the HTTP boundary."""


class StoreValidationError(StoreError):
    pass


class StoreNotFound(StoreError):
    pass


class StoreConflict(StoreError):
    pass


def _parse_day(value: Any, field: str) -> Optional[date]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError as exc:
        raise StoreValidationError(f"{field} must use YYYY-MM-DD") from exc


def validate_date_range(start_value: Any, end_value: Any, *, max_days: int = 366) -> Tuple[date, date]:
    start = _parse_day(start_value, "start_date")
    end = _parse_day(end_value, "end_date")
    if start is None or end is None:
        raise StoreValidationError("start_date and end_date are required")
    if end < start:
        raise StoreValidationError("end_date must not be earlier than start_date")
    if (end - start).days + 1 > max_days:
        raise StoreValidationError(f"date range may not exceed {max_days} days")
    return start, end


def _bounded_text(value: Any, field: str, max_length: int) -> str:
    text = str(value or "").strip()
    if len(text) > max_length:
        raise StoreValidationError(f"{field} is too long")
    return text


def _invalid_roster_sn(raw: Mapping[str, Any], stat_day: date) -> str:
    """Return a stable, non-sensitive key for an unusable source SN.

    A malformed source row must remain visible in the durable run instead of
    aborting every other machine in the company-wide batch.  The raw value is
    retained only inside the private roster snapshot; public fact keys use a
    deterministic digest that is valid for the schema and safe for queries.
    """

    identity = json.dumps(
        [
            stat_day.isoformat(),
            str(raw.get("sn") or ""),
            str(raw.get("customer_name") or ""),
            str(raw.get("store_name") or ""),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"invalid-roster-{digest}"


def _finite_number(value: Any, field: str) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise StoreValidationError(f"{field} must be numeric") from exc
    if not math.isfinite(result):
        raise StoreValidationError(f"{field} must be finite")
    return result


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _json_value(value: Any, fallback: Any) -> Any:
    if value in (None, ""):
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


def _mysql_error_code(exc: Exception) -> Optional[int]:
    args = getattr(exc, "args", ())
    if not args:
        return None
    try:
        return int(args[0])
    except (TypeError, ValueError):
        return None


def install_schema(cursor: Any, now: Optional[datetime] = None) -> None:
    """Install five idempotent tables and seed three evidence-labelled thresholds."""

    timestamp = now or datetime.now().replace(microsecond=0)
    for statement in SCHEMA_STATEMENTS:
        cursor.execute(statement)
    # Deployments that saw an earlier shadow draft used selected_* column names.
    # Migrations are additive and deliberately tolerate both a fresh schema and
    # the absence of those legacy columns.
    for statement in SCHEMA_MIGRATIONS:
        try:
            cursor.execute(statement)
        except Exception as exc:
            # 1060: additive column already exists. 1054: the optional legacy
            # selected_* source column is absent on a fresh installation.
            # Permission, syntax, connection, and all other failures remain
            # visible so startup cannot silently claim a healthy schema.
            if _mysql_error_code(exc) not in {1054, 1060}:
                raise
    seed_sql = """
        INSERT IGNORE INTO heating_rate_threshold_versions(
            version, algorithm_version, rated_power_kw, hardware_scope, status,
            a_threshold_c_per_second, b_threshold_c_per_second, source_ref, notes,
            effective_at, created_by, created_at, updated_at
        ) VALUES (%s, %s, %s, 'verified_new_iron_sa50', %s, %s, %s, %s, %s, %s, 'system', %s, %s)
    """
    for seed in THRESHOLD_SEEDS:
        effective_at = timestamp if seed["status"] == "active" else None
        cursor.execute(
            seed_sql,
            (
                seed["version"], ALGORITHM_VERSION, seed["power"], seed["status"],
                seed["a"], seed["b"], seed["source"], seed["notes"],
                effective_at, timestamp, timestamp,
            ),
        )


ALLOWED_SORTS = {
    "stat_date": "f.stat_date",
    "sn": "f.sn",
    "t_raw": "f.t_raw_c_per_second",
    "r_squared": "f.r_squared",
    "updated_at": "f.updated_at",
    "valid_days": "c.valid_days_5",
    "consecutive_abnormal": "c.consecutive_abnormal_days",
}
ALLOWED_HARDWARE = {"applicable", "not_applicable", "pending_validation", "unknown"}
ALLOWED_CALCULATION = {
    "valid", "log_delayed", "no_log", "no_qualified_job", "invalid",
    "source_failed", "not_run",
}
ALLOWED_RISK = {
    "normal", "a_candidate", "b_candidate", "threshold_pending",
    "hardware_not_applicable", "hardware_pending_validation",
    "no_valid_measurement", "insufficient_evidence",
}


@dataclass(frozen=True)
class DailyQuery:
    where_sql: str
    args: Tuple[Any, ...]
    order_sql: str
    limit: int
    offset: int


def build_daily_query(filters: Mapping[str, Any], *, limit: Any = 100, offset: Any = 0) -> DailyQuery:
    """Build a parameterized whitelist query; only fixed identifiers enter SQL."""

    try:
        page_limit = int(limit)
        page_offset = int(offset)
    except (TypeError, ValueError) as exc:
        raise StoreValidationError("limit and offset must be integers") from exc
    if not 1 <= page_limit <= MAX_PAGE_SIZE:
        raise StoreValidationError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
    if not 0 <= page_offset <= 1_000_000:
        raise StoreValidationError("offset is out of range")

    clauses: List[str] = []
    args: List[Any] = []
    start = _parse_day(filters.get("start_date"), "start_date")
    end = _parse_day(filters.get("end_date"), "end_date")
    if start and end and end < start:
        raise StoreValidationError("end_date must not be earlier than start_date")
    if start:
        clauses.append("f.stat_date >= %s")
        args.append(start)
    if end:
        clauses.append("f.stat_date <= %s")
        args.append(end)

    for key, column, max_length in (
        ("sn", "f.sn", 64),
        ("customer", "f.customer_name", 120),
        ("store", "f.store_name", 120),
        ("region", "f.region", 120),
    ):
        text = _bounded_text(filters.get(key), key, max_length)
        if text:
            clauses.append(f"{column} LIKE %s")
            args.append(f"%{text}%")

    power = _finite_number(filters.get("power_kw"), "power_kw")
    if power is not None:
        if power not in (12.0, 15.0):
            raise StoreValidationError("power_kw must be 12 or 15")
        clauses.append("f.rated_power_kw = %s")
        args.append(power)

    for key, column, allowed in (
        ("hardware_status", "f.hardware_status", ALLOWED_HARDWARE),
        ("calculation_status", "f.calculation_status", ALLOWED_CALCULATION),
        ("risk_status", "c.risk_status", ALLOWED_RISK),
    ):
        value = _bounded_text(filters.get(key), key, 64)
        if value:
            if value not in allowed:
                raise StoreValidationError(f"unsupported {key}")
            clauses.append(f"{column} = %s")
            args.append(value)

    min_r_squared = _finite_number(filters.get("min_r_squared"), "min_r_squared")
    if min_r_squared is not None:
        if not 0.0 <= min_r_squared <= 1.0:
            raise StoreValidationError("min_r_squared must be between 0 and 1")
        clauses.append("f.r_squared >= %s")
        args.append(min_r_squared)

    for key, column, maximum in (
        ("min_valid_days", "c.valid_days_5", 5),
        ("consecutive_abnormal", "c.consecutive_abnormal_days", 365),
    ):
        raw = filters.get(key)
        if raw not in (None, ""):
            try:
                number = int(raw)
            except (TypeError, ValueError) as exc:
                raise StoreValidationError(f"{key} must be an integer") from exc
            if not 0 <= number <= maximum:
                raise StoreValidationError(f"{key} is out of range")
            clauses.append(f"{column} >= %s")
            args.append(number)

    sort_by = _bounded_text(filters.get("sort_by") or "stat_date", "sort_by", 40)
    sort_column = ALLOWED_SORTS.get(sort_by)
    if not sort_column:
        raise StoreValidationError("unsupported sort_by")
    sort_dir = _bounded_text(filters.get("sort_dir") or "desc", "sort_dir", 4).lower()
    if sort_dir not in {"asc", "desc"}:
        raise StoreValidationError("sort_dir must be asc or desc")
    order_sql = f"{sort_column} {sort_dir.upper()}, f.sn ASC"
    return DailyQuery(
        where_sql=" AND ".join(clauses) if clauses else "1=1",
        args=tuple(args),
        order_sql=order_sql,
        limit=page_limit,
        offset=page_offset,
    )


DAILY_SELECT = """
    SELECT f.id, f.stat_date, f.sn, f.roster_status, f.calculation_status,
           f.failure_reason, f.customer_name, f.store_name, f.region,
           f.rated_power_kw, f.hardware_status, f.hardware_reason,
           f.production_count, f.source_file_id, f.cook_job_id,
           f.selected_job_name, f.selected_job_name AS recipe_name,
           f.algorithm_version, f.t_raw_c_per_second, f.r_squared,
           f.fit_point_count, f.fit_duration_seconds, f.sample_interval_seconds,
           f.run_id, f.updated_at, c.threshold_version, c.risk_status,
           c.rolling_risk_status, c.median_t_raw_c_per_second,
           c.valid_days_5, c.valid_days_5 AS valid_days,
           c.a_candidate_days_5, c.a_candidate_days_5 AS a_candidate_days,
           c.b_candidate_days_5, c.b_candidate_days_5 AS b_candidate_days,
           c.consecutive_abnormal_days
    FROM heating_rate_daily_facts f
    LEFT JOIN heating_rate_daily_classifications c
      ON c.fact_id = f.id AND c.is_current = 1
"""

SUMMARY_SELECT = """
    SELECT COUNT(DISTINCT CASE WHEN f.roster_status='produced' THEN f.sn END) AS production_machines,
           SUM(f.roster_status='produced') AS production_machine_days,
           SUM(f.calculation_status='valid') AS valid_count,
           SUM(c.risk_status='normal') AS normal_count,
           SUM(c.risk_status='a_candidate') AS a_candidate_count,
           SUM(c.risk_status='b_candidate') AS b_candidate_count,
           SUM(f.calculation_status IN ('no_log','no_qualified_job','invalid','source_failed','not_run')) AS no_valid_count,
           SUM(f.calculation_status='log_delayed') AS data_delayed_count,
           SUM(f.hardware_status='not_applicable') AS not_applicable_count,
           SUM(c.risk_status='threshold_pending') AS threshold_pending_count
    FROM heating_rate_daily_facts f
    LEFT JOIN heating_rate_daily_classifications c
      ON c.fact_id = f.id AND c.is_current = 1
"""


class HeatingRateMonitorStore:
    """Injectable DAO for facts, classifications, runs, and read models."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now().replace(microsecond=0),
        uuid_factory: Callable[[], uuid.UUID] = uuid.uuid4,
    ) -> None:
        self._connection_factory = connection_factory
        self._clock = clock
        self._uuid_factory = uuid_factory

    @contextmanager
    def _connection(self, *, commit: bool = False) -> Iterator[Any]:
        conn = self._connection_factory()
        try:
            yield conn
            if commit:
                conn.commit()
        except Exception:
            if commit and hasattr(conn, "rollback"):
                conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _fetch_all(cursor: Any) -> List[Dict[str, Any]]:
        return [dict(row) for row in (cursor.fetchall() or [])]

    @staticmethod
    def _fetch_one(cursor: Any) -> Optional[Dict[str, Any]]:
        row = cursor.fetchone()
        return dict(row) if row else None

    def ensure_schema(self) -> None:
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                install_schema(cursor, self._clock())

    def _summary(self, cursor: Any, where_sql: str, args: Sequence[Any]) -> Dict[str, Any]:
        cursor.execute(f"{SUMMARY_SELECT} WHERE {where_sql}", tuple(args))
        row = self._fetch_one(cursor) or {}
        summary = {
            "production_machines": int(row.get("production_machines") or 0),
            "production_machine_days": int(row.get("production_machine_days") or 0),
            "valid_count": int(row.get("valid_count") or 0),
            "normal_count": int(row.get("normal_count") or 0),
            "a_candidate_count": int(row.get("a_candidate_count") or 0),
            "b_candidate_count": int(row.get("b_candidate_count") or 0),
            "no_valid_count": int(row.get("no_valid_count") or 0),
            "data_delayed_count": int(row.get("data_delayed_count") or 0),
            "not_applicable_count": int(row.get("not_applicable_count") or 0),
            "threshold_pending_count": int(row.get("threshold_pending_count") or 0),
        }
        # A date-range filter contains one row per machine-day. Unique SN is
        # still useful as a headline, while coverage must use machine-days or
        # a multi-day query can incorrectly exceed 100 percent.
        denominator = summary["production_machine_days"]
        summary["valid_coverage_rate"] = round(summary["valid_count"] / denominator, 4) if denominator else 0.0
        return summary

    def daily(self, filters: Mapping[str, Any], *, limit: Any = 100, offset: Any = 0) -> Dict[str, Any]:
        query = build_daily_query(filters, limit=limit, offset=offset)
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) AS total FROM heating_rate_daily_facts f "
                    "LEFT JOIN heating_rate_daily_classifications c ON c.fact_id=f.id AND c.is_current=1 "
                    f"WHERE {query.where_sql}",
                    query.args,
                )
                total = int((self._fetch_one(cursor) or {}).get("total") or 0)
                cursor.execute(
                    f"{DAILY_SELECT} WHERE {query.where_sql} ORDER BY {query.order_sql} LIMIT %s OFFSET %s",
                    (*query.args, query.limit, query.offset),
                )
                items = [_plain(row) for row in self._fetch_all(cursor)]
                summary = self._summary(cursor, query.where_sql, query.args)
        return {"items": items, "total": total, "limit": query.limit, "offset": query.offset, "summary": summary}

    def overview(self, filters: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        clean_filters = dict(filters or {})
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT end_date AS latest_complete_date, updated_at FROM heating_rate_monitor_runs "
                    "WHERE status='completed' ORDER BY end_date DESC, finished_at DESC LIMIT 1"
                )
                completed = self._fetch_one(cursor) or {}
                cursor.execute(
                    "SELECT run_id, status, current_stage, progress_percent, error_stage, error_message, updated_at "
                    "FROM heating_rate_monitor_runs ORDER BY requested_at DESC LIMIT 1"
                )
                run = self._fetch_one(cursor) or {}
                latest_day = completed.get("latest_complete_date")
                has_filter = any(value not in (None, "", False) for value in clean_filters.values())
                if has_filter:
                    query = build_daily_query(clean_filters, limit=1, offset=0)
                    where_sql, summary_args = query.where_sql, query.args
                else:
                    where_sql = "f.stat_date = %s" if latest_day else "1=0"
                    summary_args = (latest_day,) if latest_day else ()
                summary = self._summary(cursor, where_sql, summary_args)
        last_updated = run.get("updated_at") or completed.get("updated_at")
        run_payload = ({
            "run_id": run.get("run_id"),
            "status": run.get("status"),
            "current_stage": run.get("current_stage"),
            "progress_percent": float(run.get("progress_percent") or 0),
            "error_stage": run.get("error_stage"),
            "error_message": run.get("error_message"),
        } if run else None)
        return {
            "latest_complete_date": _plain(latest_day),
            "last_updated_at": _plain(last_updated),
            "algorithm_version": ALGORITHM_VERSION,
            "run": run_payload,
            "summary": summary,
        }

    def trend(self, sn: Any) -> Dict[str, Any]:
        clean_sn = self._validate_sn(sn)
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"{DAILY_SELECT} WHERE f.sn=%s AND f.calculation_status='valid' "
                    "ORDER BY f.stat_date DESC LIMIT 5",
                    (clean_sn,),
                )
                newest_first = self._fetch_all(cursor)
        items = [_plain(row) for row in reversed(newest_first)]
        rates = [float(row["t_raw_c_per_second"]) for row in newest_first if row.get("t_raw_c_per_second") is not None]
        summary = {
            "valid_days": len(rates),
            "median_t_raw_c_per_second": statistics.median(rates) if len(rates) >= 3 else None,
            "rolling_status": (newest_first[0].get("rolling_risk_status") if newest_first else "insufficient_evidence"),
            "a_candidate_days": sum(row.get("risk_status") == "a_candidate" for row in newest_first),
            "b_candidate_days": sum(row.get("risk_status") == "b_candidate" for row in newest_first),
        }
        if len(rates) < 3:
            summary["rolling_status"] = "insufficient_evidence"
        return {"sn": clean_sn, "items": items, "summary": _plain(summary)}

    def detail(self, sn: Any, day: Any) -> Dict[str, Any]:
        clean_sn = self._validate_sn(sn)
        stat_day = _parse_day(day, "day")
        if stat_day is None:
            raise StoreValidationError("day is required")
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT f.*, c.threshold_version, c.risk_status, c.rolling_risk_status, "
                    "c.median_t_raw_c_per_second, c.valid_days_5, c.a_candidate_days_5, "
                    "c.b_candidate_days_5, c.consecutive_abnormal_days "
                    "FROM heating_rate_daily_facts f "
                    "LEFT JOIN heating_rate_daily_classifications c ON c.fact_id=f.id AND c.is_current=1 "
                    "WHERE f.sn=%s AND f.stat_date=%s AND f.algorithm_version=%s LIMIT 1",
                    (clean_sn, stat_day, ALGORITHM_VERSION),
                )
                row = self._fetch_one(cursor)
        if not row:
            raise StoreNotFound("heating-rate fact not found")
        fact = dict(row)
        payload = {
            "fact": _plain({key: value for key, value in fact.items() if not key.endswith("_json")}),
            "fit_points": _json_value(fact.get("fit_points_json"), []),
            "power_points": _json_value(fact.get("power_points_json"), []),
            "skipped_jobs": _json_value(fact.get("skipped_jobs_json"), []),
            "other_jobs": _json_value(fact.get("other_jobs_json"), []),
            "source": _json_value(fact.get("source_json"), {}),
            "sample_info": _json_value(fact.get("sample_info_json"), {}),
            "power_quality": _json_value(fact.get("power_quality_json"), {}),
            "lineage": _json_value(fact.get("lineage_json"), {}),
        }
        return _plain(payload)

    @staticmethod
    def _validate_sn(sn: Any) -> str:
        clean = _bounded_text(sn, "sn", 64)
        if (
            not clean
            or "/" in clean
            or "\\" in clean
            or any(ord(character) < 32 or ord(character) == 127 for character in clean)
        ):
            raise StoreValidationError("invalid sn")
        return clean

    def create_run(
        self,
        start_date: Any,
        end_date: Any,
        *,
        created_by: Any,
        trigger_type: str = "manual",
        schedule_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        start, end = validate_date_range(start_date, end_date, max_days=MAX_MANUAL_RUN_DAYS)
        creator = _bounded_text(created_by, "created_by", 64)
        if not creator:
            raise StoreValidationError("created_by is required")
        if trigger_type not in {"manual", "scheduled", "recovery"}:
            raise StoreValidationError("unsupported trigger_type")
        clean_schedule = _bounded_text(schedule_key, "schedule_key", 64) or None
        now = self._clock()
        run_id = str(self._uuid_factory())
        with self._connection() as conn:
            acquired = False
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT GET_LOCK(%s, %s) AS acquired", (RUN_CREATION_LOCK_NAME, 5))
                    acquired = bool(int((self._fetch_one(cursor) or {}).get("acquired") or 0))
                    if not acquired:
                        raise StoreConflict("another run is being created; retry shortly")
                    if clean_schedule:
                        cursor.execute(
                            "SELECT run_id FROM heating_rate_monitor_runs WHERE schedule_key=%s LIMIT 1",
                            (clean_schedule,),
                        )
                        existing = self._fetch_one(cursor)
                        if existing:
                            raise StoreConflict(f"schedule already exists: {existing['run_id']}")
                    cursor.execute(
                        "SELECT run_id FROM heating_rate_monitor_runs "
                        "WHERE status IN ('queued','running','retry_pending') "
                        "AND NOT (end_date < %s OR start_date > %s) LIMIT 1 FOR UPDATE",
                        (start, end),
                    )
                    conflict = self._fetch_one(cursor)
                    if conflict:
                        raise StoreConflict(f"active run already covers this range: {conflict['run_id']}")
                    cursor.execute(
                        "INSERT INTO heating_rate_monitor_runs(run_id,schedule_key,trigger_type,start_date,end_date,"
                        "algorithm_version,status,current_stage,created_by,requested_at,updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,'queued','queued',%s,%s,%s)",
                        (run_id, clean_schedule, trigger_type, start, end, ALGORITHM_VERSION, creator, now, now),
                    )
                # The inserted run must be committed before releasing the named
                # lock, otherwise a second creator can acquire it and observe a
                # stale snapshot with no conflicting row.
                conn.commit()
            except Exception:
                if hasattr(conn, "rollback"):
                    conn.rollback()
                raise
            finally:
                if acquired:
                    try:
                        with conn.cursor() as cursor:
                            cursor.execute("SELECT RELEASE_LOCK(%s) AS released", (RUN_CREATION_LOCK_NAME,))
                    except Exception:
                        # Closing the connection also releases MySQL named locks;
                        # never turn an already committed run into a false failure.
                        pass
        return self.get_run(run_id)

    def get_run(self, run_id: Any) -> Dict[str, Any]:
        clean_id = _bounded_text(run_id, "run_id", 36)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", clean_id):
            raise StoreValidationError("invalid run_id")
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT run_id, schedule_key, trigger_type, start_date, end_date, algorithm_version, "
                    "status, current_stage, total_count, completed_count, failed_count, progress_percent, "
                    "retry_count, retry_status, error_stage, error_message, created_by, requested_at, "
                    "started_at, finished_at, heartbeat_at, updated_at "
                    "FROM heating_rate_monitor_runs WHERE run_id=%s LIMIT 1",
                    (clean_id,),
                )
                row = self._fetch_one(cursor)
        if not row:
            raise StoreNotFound("heating-rate run not found")
        row["progress_percent"] = float(row.get("progress_percent") or 0)
        for key in ("total_count", "completed_count", "failed_count", "retry_count"):
            row[key] = int(row.get(key) or 0)
        return _plain(row)

    def claim_run(self, run_id: Any) -> bool:
        clean_id = _bounded_text(run_id, "run_id", 36)
        now = self._clock()
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE heating_rate_monitor_runs SET status='running', current_stage='roster', "
                    "started_at=COALESCE(started_at,%s), heartbeat_at=%s, updated_at=%s, "
                    "retry_status='not_needed', error_stage=NULL, error_message=NULL "
                    "WHERE run_id=%s AND status IN ('queued','retry_pending')",
                    (now, now, now, clean_id),
                )
                return int(cursor.rowcount or 0) == 1

    def initialize_run_items(self, run_id: Any, roster_items: Iterable[Mapping[str, Any]]) -> int:
        """Create the durable queue and non-destructive roster skeletons.

        Existing facts are intentionally not reset to ``not_run`` during a late
        data recomputation. Readers keep seeing the last completed fact until
        its replacement has been calculated and atomically upserted.
        """

        clean_id = self._validate_run_id(run_id)
        now = self._clock()
        deduped: Dict[Tuple[date, str], Dict[str, Any]] = {}
        for raw in roster_items:
            stat_day = _parse_day(raw.get("stat_date"), "stat_date")
            if stat_day is None:
                raise StoreValidationError("stat_date is required")
            item = dict(raw)
            validation_errors: List[str] = []
            try:
                sn = self._validate_sn(raw.get("sn"))
            except StoreValidationError:
                sn = _invalid_roster_sn(raw, stat_day)
                validation_errors.append("invalid_sn")
                item["source_sn"] = str(raw.get("sn") or "")[:256]

            try:
                production_count = int(raw.get("production_count") or 0)
                if production_count < 0 or production_count > 2_147_483_647:
                    raise ValueError("production_count out of range")
            except (TypeError, ValueError, OverflowError):
                production_count = 0
                validation_errors.append("invalid_production_count")

            rated_power_kw = raw.get("rated_power_kw")
            try:
                rated_power_kw = _finite_number(rated_power_kw, "rated_power_kw")
            except StoreValidationError:
                rated_power_kw = None
                validation_errors.append("invalid_rated_power_kw")

            item["stat_date"] = stat_day
            item["sn"] = sn
            item["production_count"] = production_count
            item["rated_power_kw"] = rated_power_kw
            if not isinstance(item.get("jobs"), list):
                item["jobs"] = []
                validation_errors.append("invalid_jobs")
            if validation_errors:
                item["roster_validation_error"] = ",".join(sorted(set(validation_errors)))
            deduped[(stat_day, sn)] = item

        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                ordered = sorted(deduped.items())
                for offset in range(0, len(ordered), RUN_ITEM_BATCH_SIZE):
                    batch = ordered[offset:offset + RUN_ITEM_BATCH_SIZE]
                    cursor.executemany(
                        "INSERT INTO heating_rate_monitor_run_items("
                        "run_id,stat_date,sn,roster_json,status,current_stage,updated_at) "
                        "VALUES (%s,%s,%s,%s,'queued','queued',%s) "
                        "ON DUPLICATE KEY UPDATE "
                        "roster_json=IF(status IN ('queued','retry_pending'),VALUES(roster_json),roster_json),"
                        "updated_at=IF(status IN ('queued','retry_pending'),VALUES(updated_at),updated_at)",
                        [(
                            clean_id, stat_day, sn,
                            json.dumps(
                                _plain(item), ensure_ascii=False, separators=(",", ":"), default=str
                            ),
                            now,
                        ) for (stat_day, sn), item in batch],
                    )
                    cursor.executemany(
                        "INSERT IGNORE INTO heating_rate_daily_facts("
                        "stat_date,sn,algorithm_version,roster_status,calculation_status,failure_reason,"
                        "customer_name,store_name,region,rated_power_kw,hardware_status,hardware_reason,"
                        "production_count,run_id,created_at,updated_at) "
                        "VALUES (%s,%s,%s,'produced','not_run',NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        [(
                            stat_day, sn, ALGORITHM_VERSION,
                            item.get("customer_name"), item.get("store_name"), item.get("region"),
                            item.get("rated_power_kw"), item.get("hardware_status") or "unknown",
                            item.get("hardware_reason"), int(item.get("production_count") or 0),
                            clean_id, now, now,
                        ) for (stat_day, sn), item in batch],
                    )
                cursor.execute(
                    "SELECT COUNT(*) AS total FROM heating_rate_monitor_run_items WHERE run_id=%s",
                    (clean_id,),
                )
                total = int((self._fetch_one(cursor) or {}).get("total") or 0)
                cursor.execute(
                    "UPDATE heating_rate_monitor_runs SET total_count=%s,current_stage='calculate',"
                    "heartbeat_at=%s,updated_at=%s WHERE run_id=%s",
                    (total, now, now, clean_id),
                )
        return total

    def pending_run_items(
        self,
        run_id: Any,
        stat_date: Any,
        *,
        limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        """Return durable queued snapshots; completed items are never replayed."""

        clean_id = self._validate_run_id(run_id)
        stat_day = _parse_day(stat_date, "stat_date")
        if stat_day is None:
            raise StoreValidationError("stat_date is required")
        safe_limit = max(1, min(int(limit), 10_000))
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT stat_date,sn,status,roster_json FROM heating_rate_monitor_run_items "
                    "WHERE run_id=%s AND stat_date=%s AND status IN ('queued','retry_pending') "
                    "ORDER BY sn LIMIT %s",
                    (clean_id, stat_day, safe_limit),
                )
                rows = self._fetch_all(cursor)
        items: List[Dict[str, Any]] = []
        for row in rows:
            snapshot = _json_value(row.get("roster_json"), {})
            item = dict(snapshot) if isinstance(snapshot, Mapping) else {}
            item.update({
                "stat_date": _plain(row.get("stat_date") or stat_day),
                "sn": str(row.get("sn") or ""),
                "run_item_status": str(row.get("status") or "queued"),
            })
            items.append(item)
        return items

    def pending_run_item_sns(self, run_id: Any, stat_date: Any) -> List[str]:
        """Return the complete pending machine set for one bounded natural day."""

        clean_id = self._validate_run_id(run_id)
        stat_day = _parse_day(stat_date, "stat_date")
        if stat_day is None:
            raise StoreValidationError("stat_date is required")
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT sn FROM heating_rate_monitor_run_items "
                    "WHERE run_id=%s AND stat_date=%s AND status IN ('queued','retry_pending') "
                    "ORDER BY sn",
                    (clean_id, stat_day),
                )
                rows = self._fetch_all(cursor)
        return [self._validate_sn(row.get("sn")) for row in rows]

    def mark_item_running(self, run_id: Any, stat_date: Any, sn: Any) -> None:
        clean_id = self._validate_run_id(run_id)
        stat_day = _parse_day(stat_date, "stat_date")
        clean_sn = self._validate_sn(sn)
        now = self._clock()
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE heating_rate_monitor_run_items SET status='running',current_stage='calculate',"
                    "attempt_count=attempt_count+1,started_at=COALESCE(started_at,%s),"
                    "error_stage=NULL,error_message=NULL,updated_at=%s "
                    "WHERE run_id=%s AND stat_date=%s AND sn=%s "
                    "AND status IN ('queued','retry_pending','running')",
                    (now, now, clean_id, stat_day, clean_sn),
                )
                cursor.execute(
                    "UPDATE heating_rate_monitor_runs SET status='running',current_stage='calculate',"
                    "heartbeat_at=%s,updated_at=%s WHERE run_id=%s",
                    (now, now, clean_id),
                )

    def finish_item(
        self,
        run_id: Any,
        stat_date: Any,
        sn: Any,
        *,
        failed: bool = False,
        error_stage: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        clean_id = self._validate_run_id(run_id)
        stat_day = _parse_day(stat_date, "stat_date")
        clean_sn = self._validate_sn(sn)
        now = self._clock()
        item_status = "failed" if failed else "completed"
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE heating_rate_monitor_run_items SET status=%s,current_stage=%s,"
                    "error_stage=%s,error_message=%s,finished_at=%s,updated_at=%s "
                    "WHERE run_id=%s AND stat_date=%s AND sn=%s "
                    "AND status IN ('queued','retry_pending','running')",
                    (
                        item_status, "failed" if failed else "completed",
                        _bounded_text(error_stage, "error_stage", 64) or None,
                        str(error_message or "")[:2000] or None,
                        now, now, clean_id, stat_day, clean_sn,
                    ),
                )
                changed = int(cursor.rowcount or 0) == 1
                if changed:
                    cursor.execute(
                        "UPDATE heating_rate_monitor_runs SET "
                        "progress_percent=CASE WHEN total_count>0 THEN "
                        "ROUND((completed_count+failed_count+1)*100.0/total_count,2) ELSE 100 END,"
                        "completed_count=completed_count+%s,failed_count=failed_count+%s,"
                        "heartbeat_at=%s,updated_at=%s WHERE run_id=%s AND status='running'",
                        (0 if failed else 1, 1 if failed else 0, now, now, clean_id),
                    )

    @staticmethod
    def _refresh_run_counts(cursor: Any, run_id: str, now: datetime) -> None:
        cursor.execute(
            "SELECT COUNT(*) AS total,"
            "SUM(status='completed') AS completed_count,"
            "SUM(status='failed') AS failed_count "
            "FROM heating_rate_monitor_run_items WHERE run_id=%s",
            (run_id,),
        )
        row = cursor.fetchone() or {}
        total = int(row.get("total") or 0)
        completed = int(row.get("completed_count") or 0)
        failed = int(row.get("failed_count") or 0)
        progress = round((completed + failed) * 100.0 / total, 2) if total else 100.0
        cursor.execute(
            "UPDATE heating_rate_monitor_runs SET total_count=%s,completed_count=%s,failed_count=%s,"
            "progress_percent=%s,heartbeat_at=%s,updated_at=%s WHERE run_id=%s",
            (total, completed, failed, progress, now, now, run_id),
        )

    def finalize_run(self, run_id: Any) -> Dict[str, Any]:
        clean_id = self._validate_run_id(run_id)
        now = self._clock()
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                self._refresh_run_counts(cursor, clean_id, now)
                cursor.execute(
                    "SELECT total_count,completed_count,failed_count FROM heating_rate_monitor_runs "
                    "WHERE run_id=%s FOR UPDATE",
                    (clean_id,),
                )
                row = self._fetch_one(cursor) or {}
                failed = int(row.get("failed_count") or 0)
                total = int(row.get("total_count") or 0)
                completed = int(row.get("completed_count") or 0)
                if completed + failed < total:
                    raise StoreConflict("run still has unfinished items")
                status = "partial_failed" if failed else "completed"
                cursor.execute(
                    "UPDATE heating_rate_monitor_runs SET status=%s,current_stage=%s,"
                    "progress_percent=100,retry_status='not_needed',finished_at=%s,heartbeat_at=%s,"
                    "updated_at=%s WHERE run_id=%s",
                    (status, status, now, now, now, clean_id),
                )
        return self.get_run(clean_id)

    def fail_run(self, run_id: Any, stage: Any, message: Any, *, status: str = "failed") -> None:
        clean_id = self._validate_run_id(run_id)
        if status not in {"failed", "source_failed"}:
            raise StoreValidationError("unsupported failed run status")
        now = self._clock()
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE heating_rate_monitor_runs SET status=%s,current_stage=%s,error_stage=%s,"
                    "error_message=%s,finished_at=%s,heartbeat_at=%s,updated_at=%s WHERE run_id=%s "
                    "AND status IN ('queued','running','retry_pending')",
                    (
                        status, status, _bounded_text(stage, "stage", 64) or "unknown",
                        str(message or "")[:2000], now, now, now, clean_id,
                    ),
                )

    def defer_run_retry(
        self,
        run_id: Any,
        stage: Any,
        message: Any,
        *,
        max_retries: int = 3,
    ) -> bool:
        """Move a transiently failed run back to the durable queue within a fixed budget."""

        clean_id = self._validate_run_id(run_id)
        safe_max = max(1, min(int(max_retries), 10))
        now = self._clock()
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT retry_count FROM heating_rate_monitor_runs WHERE run_id=%s FOR UPDATE",
                    (clean_id,),
                )
                row = self._fetch_one(cursor)
                if not row:
                    raise StoreNotFound("heating-rate run not found")
                retry_count = int(row.get("retry_count") or 0)
                if retry_count >= safe_max:
                    return False
                cursor.execute(
                    "UPDATE heating_rate_monitor_runs SET status='retry_pending',current_stage='retry_pending',"
                    "retry_count=retry_count+1,retry_status='pending',error_stage=%s,error_message=%s,"
                    "heartbeat_at=NULL,updated_at=%s WHERE run_id=%s AND status='running'",
                    (
                        _bounded_text(stage, "stage", 64) or "unknown",
                        str(message or "")[:2000], now, clean_id,
                    ),
                )
                return int(cursor.rowcount or 0) == 1

    def list_runnable_runs(self, limit: int = 10) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 100))
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT run_id,start_date,end_date,status,trigger_type FROM heating_rate_monitor_runs "
                    "WHERE status IN ('queued','retry_pending') ORDER BY requested_at LIMIT %s",
                    (safe_limit,),
                )
                return [_plain(row) for row in self._fetch_all(cursor)]

    def active_threshold(self, rated_power_kw: Any) -> Optional[Dict[str, Any]]:
        power = _finite_number(rated_power_kw, "rated_power_kw")
        if power is None:
            return None
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT version,algorithm_version,rated_power_kw,hardware_scope,status,"
                    "a_threshold_c_per_second,b_threshold_c_per_second,source_ref,effective_at "
                    "FROM heating_rate_threshold_versions WHERE rated_power_kw=%s "
                    "AND algorithm_version=%s AND status='active' "
                    "ORDER BY effective_at DESC,id DESC LIMIT 1",
                    (power, ALGORITHM_VERSION),
                )
                row = self._fetch_one(cursor)
        return _plain(row) if row else None

    def active_thresholds(self) -> Dict[float, Dict[str, Any]]:
        """Load the newest active threshold per rated power once per worker run."""

        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT version,algorithm_version,rated_power_kw,hardware_scope,status,"
                    "a_threshold_c_per_second,b_threshold_c_per_second,source_ref,effective_at "
                    "FROM heating_rate_threshold_versions WHERE algorithm_version=%s "
                    "AND status='active' ORDER BY rated_power_kw,effective_at DESC,id DESC",
                    (ALGORITHM_VERSION,),
                )
                rows = self._fetch_all(cursor)
        thresholds: Dict[float, Dict[str, Any]] = {}
        for row in rows:
            power = float(row.get("rated_power_kw"))
            thresholds.setdefault(power, _plain(row))
        return thresholds

    def upsert_daily_fact(self, fact: Mapping[str, Any]) -> int:
        stat_day = _parse_day(fact.get("stat_date"), "stat_date")
        sn = self._validate_sn(fact.get("sn"))
        run_id = self._validate_run_id(fact.get("run_id"))
        now = self._clock()
        json_fields = (
            "power_quality", "sample_info", "fit_points", "power_points",
            "skipped_jobs", "other_jobs", "source", "lineage",
        )
        json_values = {
            key: json.dumps(fact.get(key) if fact.get(key) is not None else ([] if key.endswith("points") or key.endswith("jobs") else {}), ensure_ascii=False, default=str)
            for key in json_fields
        }
        columns = (
            "stat_date", "sn", "algorithm_version", "roster_status", "calculation_status",
            "failure_reason", "customer_name", "store_name", "region", "rated_power_kw",
            "hardware_status", "hardware_reason", "production_count", "source_file_id",
            "cook_job_id", "selected_job_name", "t_raw_c_per_second", "r_squared",
            "fit_point_count", "fit_start_c", "fit_end_c", "fit_start_time", "fit_end_time",
            "fit_duration_seconds", "sample_interval_seconds", "max_sample_gap_seconds",
            "power_quality_json", "sample_info_json", "fit_points_json", "power_points_json",
            "skipped_jobs_json", "other_jobs_json", "source_json", "lineage_json", "run_id",
            "calculated_at", "created_at", "updated_at",
        )
        values = (
            stat_day, sn, fact.get("algorithm_version") or ALGORITHM_VERSION,
            fact.get("roster_status") or "produced", fact.get("calculation_status") or "invalid",
            fact.get("failure_reason"), fact.get("customer_name"), fact.get("store_name"),
            fact.get("region"), fact.get("rated_power_kw"), fact.get("hardware_status") or "unknown",
            fact.get("hardware_reason"), int(fact.get("production_count") or 0),
            fact.get("source_file_id"), fact.get("cook_job_id"), fact.get("selected_job_name"),
            fact.get("t_raw_c_per_second"), fact.get("r_squared"), fact.get("fit_point_count"),
            fact.get("fit_start_c"), fact.get("fit_end_c"), fact.get("fit_start_time"),
            fact.get("fit_end_time"), fact.get("fit_duration_seconds"),
            fact.get("sample_interval_seconds"), fact.get("max_sample_gap_seconds"),
            json_values["power_quality"], json_values["sample_info"], json_values["fit_points"],
            json_values["power_points"], json_values["skipped_jobs"], json_values["other_jobs"],
            json_values["source"], json_values["lineage"], run_id,
            fact.get("calculated_at") or now, now, now,
        )
        update_columns = [name for name in columns if name not in {"stat_date", "sn", "algorithm_version", "created_at"}]
        placeholders = ",".join(["%s"] * len(columns))
        updates = ",".join(f"{name}=VALUES({name})" for name in update_columns)
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO heating_rate_daily_facts({','.join(columns)}) VALUES ({placeholders}) "
                    f"ON DUPLICATE KEY UPDATE {updates}",
                    values,
                )
                cursor.execute(
                    "SELECT id FROM heating_rate_daily_facts WHERE stat_date=%s AND sn=%s "
                    "AND algorithm_version=%s LIMIT 1",
                    (stat_day, sn, fact.get("algorithm_version") or ALGORITHM_VERSION),
                )
                row = self._fetch_one(cursor)
        if not row:
            raise StoreError("daily fact upsert did not produce an id")
        return int(row["id"])

    def upsert_classification(self, fact_id: Any, classification: Mapping[str, Any]) -> None:
        try:
            clean_fact_id = int(fact_id)
        except (TypeError, ValueError) as exc:
            raise StoreValidationError("fact_id must be an integer") from exc
        key = _bounded_text(classification.get("classification_key"), "classification_key", 160)
        if not key:
            raise StoreValidationError("classification_key is required")
        risk = _bounded_text(classification.get("risk_status"), "risk_status", 48)
        if not risk:
            raise StoreValidationError("risk_status is required")
        now = self._clock()
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE heating_rate_daily_classifications SET is_current=0,updated_at=%s "
                    "WHERE fact_id=%s AND is_current=1",
                    (now, clean_fact_id),
                )
                cursor.execute(
                    "INSERT INTO heating_rate_daily_classifications("
                    "fact_id,classification_key,threshold_version,risk_status,rolling_risk_status,"
                    "median_t_raw_c_per_second,valid_days_5,a_candidate_days_5,b_candidate_days_5,"
                    "consecutive_abnormal_days,is_current,classified_at,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE threshold_version=VALUES(threshold_version),"
                    "risk_status=VALUES(risk_status),rolling_risk_status=VALUES(rolling_risk_status),"
                    "median_t_raw_c_per_second=VALUES(median_t_raw_c_per_second),"
                    "valid_days_5=VALUES(valid_days_5),a_candidate_days_5=VALUES(a_candidate_days_5),"
                    "b_candidate_days_5=VALUES(b_candidate_days_5),"
                    "consecutive_abnormal_days=VALUES(consecutive_abnormal_days),is_current=1,"
                    "classified_at=VALUES(classified_at),updated_at=VALUES(updated_at)",
                    (
                        clean_fact_id, key, classification.get("threshold_version"), risk,
                        classification.get("rolling_risk_status"),
                        classification.get("median_t_raw_c_per_second"),
                        int(classification.get("valid_days_5") or 0),
                        int(classification.get("a_candidate_days_5") or 0),
                        int(classification.get("b_candidate_days_5") or 0),
                        int(classification.get("consecutive_abnormal_days") or 0),
                        now, now, now,
                    ),
                )

    def history(self, sn: Any, through_date: Any, *, limit: int = 90) -> List[Dict[str, Any]]:
        clean_sn = self._validate_sn(sn)
        stat_day = _parse_day(through_date, "through_date")
        safe_limit = max(5, min(int(limit), 366))
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT f.stat_date,f.calculation_status,f.t_raw_c_per_second,c.risk_status "
                    "FROM heating_rate_daily_facts f LEFT JOIN heating_rate_daily_classifications c "
                    "ON c.fact_id=f.id AND c.is_current=1 WHERE f.sn=%s AND f.stat_date<=%s "
                    "AND f.algorithm_version=%s ORDER BY f.stat_date DESC LIMIT %s",
                    (clean_sn, stat_day, ALGORITHM_VERSION, safe_limit),
                )
                return [_plain(row) for row in self._fetch_all(cursor)]

    def histories_for_sns(
        self,
        sns: Sequence[Any],
        through_date: Any,
        *,
        limit: int = 90,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Prefetch bounded per-device histories with one MySQL 8 window query."""

        unique_sns = sorted({self._validate_sn(sn) for sn in sns})
        if not unique_sns:
            return {}
        stat_day = _parse_day(through_date, "through_date")
        if stat_day is None:
            raise StoreValidationError("through_date is required")
        safe_limit = max(5, min(int(limit), 366))
        placeholders = ",".join(["%s"] * len(unique_sns))
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT sn,stat_date,calculation_status,t_raw_c_per_second,risk_status FROM ("
                    "SELECT f.sn,f.stat_date,f.calculation_status,f.t_raw_c_per_second,c.risk_status,"
                    "ROW_NUMBER() OVER (PARTITION BY f.sn ORDER BY f.stat_date DESC) AS row_num "
                    "FROM heating_rate_daily_facts f LEFT JOIN heating_rate_daily_classifications c "
                    "ON c.fact_id=f.id AND c.is_current=1 "
                    f"WHERE f.sn IN ({placeholders}) AND f.stat_date<=%s AND f.algorithm_version=%s"
                    ") ranked WHERE row_num<=%s ORDER BY sn,stat_date DESC",
                    (*unique_sns, stat_day, ALGORITHM_VERSION, safe_limit),
                )
                rows = self._fetch_all(cursor)
        grouped: Dict[str, List[Dict[str, Any]]] = {sn: [] for sn in unique_sns}
        for row in rows:
            grouped.setdefault(str(row.get("sn") or ""), []).append(_plain(row))
        return grouped

    def export_rows(self, filters: Mapping[str, Any], *, max_rows: int = MAX_EXPORT_ROWS) -> List[Dict[str, Any]]:
        safe_max = max(1, min(int(max_rows), MAX_EXPORT_ROWS))
        query = build_daily_query(filters, limit=1, offset=0)
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) AS total FROM heating_rate_daily_facts f "
                    "LEFT JOIN heating_rate_daily_classifications c ON c.fact_id=f.id AND c.is_current=1 "
                    f"WHERE {query.where_sql}",
                    query.args,
                )
                total = int((self._fetch_one(cursor) or {}).get("total") or 0)
                if total > safe_max:
                    raise StoreValidationError(f"export exceeds {safe_max} rows; narrow the filters")
                cursor.execute(
                    f"{DAILY_SELECT} WHERE {query.where_sql} ORDER BY {query.order_sql} LIMIT %s",
                    (*query.args, safe_max),
                )
                return [_plain(row) for row in self._fetch_all(cursor)]

    @staticmethod
    def _validate_run_id(run_id: Any) -> str:
        clean_id = _bounded_text(run_id, "run_id", 36)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", clean_id):
            raise StoreValidationError("invalid run_id")
        return clean_id

    def recover_stale_runs(self, stale_before: datetime) -> List[str]:
        if not isinstance(stale_before, datetime):
            raise StoreValidationError("stale_before must be a datetime")
        now = self._clock()
        recovered: List[str] = []
        with self._connection(commit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT run_id FROM heating_rate_monitor_runs WHERE status='running' "
                    "AND heartbeat_at < %s ORDER BY heartbeat_at FOR UPDATE",
                    (stale_before,),
                )
                recovered = [str(row["run_id"]) for row in self._fetch_all(cursor)]
                for run_id in recovered:
                    cursor.execute(
                        "UPDATE heating_rate_monitor_run_items SET status='retry_pending', "
                        "current_stage='recovery', error_stage='worker_stale', "
                        "error_message='Recovered after stale worker heartbeat', updated_at=%s "
                        "WHERE run_id=%s AND status='running'",
                        (now, run_id),
                    )
                    cursor.execute(
                        "UPDATE heating_rate_monitor_runs SET status='retry_pending', current_stage='recovery', "
                        "retry_count=retry_count+1, retry_status='pending', error_stage='worker_stale', "
                        "error_message='Recovered after stale worker heartbeat', heartbeat_at=NULL, updated_at=%s "
                        "WHERE run_id=%s AND status='running'",
                        (now, run_id),
                    )
        return recovered

    @contextmanager
    def advisory_lock(self, *, timeout_seconds: int = 0) -> Iterator[bool]:
        if not 0 <= int(timeout_seconds) <= 30:
            raise StoreValidationError("lock timeout must be between 0 and 30 seconds")
        conn = self._connection_factory()
        acquired = False
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT GET_LOCK(%s, %s) AS acquired", (RUN_LOCK_NAME, int(timeout_seconds)))
                row = self._fetch_one(cursor) or {}
                acquired = int(row.get("acquired") or 0) == 1
                yield acquired
                if acquired:
                    cursor.execute("SELECT RELEASE_LOCK(%s) AS released", (RUN_LOCK_NAME,))
        finally:
            conn.close()
