# -*- coding: utf-8 -*-
from __future__ import annotations

import tempfile
import unittest
import json
from unittest import mock
from contextlib import contextmanager
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path

from fastapi import HTTPException

from deploy.backend.heating_rate_monitor_service import (
    ALGORITHM_VERSION,
    SHANGHAI,
    HeatingRateMonitorService,
    HeatingRateRunRequest,
    HeatingRateSourceClient,
    RawPackageEvidence,
    _emit_monitor_event,
    build_router,
    determine_hardware_status,
    infer_rated_power_kw,
    render_export_csv,
)


def raw_timestamp(value):
    return value.strftime("%Y-%m-%d_%H:%M:%S.%f")[:-3]


def make_raw_package(root: Path, start: datetime, *, rate: float = 5.0, power_kw: float = 15.0):
    temperature = []
    power = []
    for index in range(51):
        offset = index * 0.5
        timestamp = start + timedelta(seconds=offset)
        c1 = 45.0 + rate * offset
        temperature.append(f"[{raw_timestamp(timestamp)}] 0_{c1:.3f}_0")
        power_w = int(power_kw * 1000)
        power.append(f"[{raw_timestamp(timestamp)}] 功率: {power_w}_{power_w} 温度:_0_0_0")
    (root / "temperature.log").write_text("\n".join(temperature), encoding="utf-8")
    (root / "android.log").write_text("\n".join(power), encoding="utf-8")


class HardwarePolicyTest(unittest.TestCase):
    def test_only_explicitly_verified_combination_is_applicable(self):
        row = {"spec": "15kW 铁锅 新版本机芯 SA50R4DFK-50MS"}
        self.assertEqual(infer_rated_power_kw(row), 15.0)
        self.assertEqual(determine_hardware_status(row)[0], "applicable")

        pending = determine_hardware_status({"spec": "15kW 铁锅"})
        self.assertEqual(pending[0], "pending_validation")
        self.assertIn("SA50R4DFK-50MS", pending[1])
        self.assertEqual(determine_hardware_status({"spec": "15kW 复合锅"})[0], "not_applicable")


class RawEvidenceTest(unittest.TestCase):
    def test_fractional_c1_and_actual_power_produce_a_versioned_fit(self):
        start = datetime(2026, 7, 16, 8, 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_raw_package(root, start)
            evidence = RawPackageEvidence.from_directory({"id": 88, "file_name": "daily.zip"}, root)
            result = evidence.evaluate_job(
                {"cook_start_time": start, "cook_end_time": start + timedelta(seconds=25)},
                15.0,
            )

        self.assertEqual(result["calculation_status"], "valid")
        self.assertEqual(result["algorithm_version"], ALGORITHM_VERSION)
        self.assertAlmostEqual(result["t_raw_c_per_second"], 5.0, places=6)
        self.assertGreaterEqual(result["r_squared"], 0.95)
        self.assertEqual(result["source_file_id"], 88)
        self.assertEqual(result["sample_info"]["precision_source"], "fractional_timestamp")
        raw_fit_points = [point for point in result["fit_points"] if not point.get("interpolated")]
        self.assertTrue(raw_fit_points)
        self.assertEqual(raw_fit_points[0]["source_file"], "temperature.log")
        self.assertIsInstance(raw_fit_points[0]["line_no"], int)
        self.assertIn("timestamp", raw_fit_points[0])
        self.assertIn("sample_index", raw_fit_points[0])
        self.assertTrue(result["power_points"])
        self.assertEqual(result["power_points"][0]["source_file"], "android.log")
        self.assertIsInstance(result["power_points"][0]["line_no"], int)
        self.assertIn("timestamp", result["power_points"][0])

    def test_irrelevant_files_do_not_consume_the_target_log_budget(self):
        start = datetime(2026, 7, 16, 8, 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(240):
                (root / f"000-unrelated-{index:03d}.txt").write_text("x", encoding="utf-8")
            make_raw_package(root, start)
            evidence = RawPackageEvidence.from_directory({"id": 89}, root)
            result = evidence.evaluate_job(
                {"cook_start_time": start, "cook_end_time": start + timedelta(seconds=25)},
                15.0,
            )

        self.assertEqual(result["calculation_status"], "valid")

    def test_file_read_failures_do_not_expose_absolute_cache_paths(self):
        start = datetime(2026, 7, 16, 8, 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_raw_package(root, start)
            original = Path.read_text

            def denied(path, *args, **kwargs):
                if path.name == "temperature.log":
                    raise PermissionError(13, "denied", str(path.resolve()))
                return original(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", denied):
                evidence = RawPackageEvidence.from_directory({"id": 90}, root)

        serialized = json.dumps(evidence.file_evidence, ensure_ascii=False)
        self.assertNotIn(str(root), serialized)
        self.assertIn("read_failed", serialized)


class FakeSourceCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, args):
        self.sql = " ".join(sql.split())
        self.args = args
        self.connection.statements.append((self.sql, args))

    def fetchall(self):
        return self.connection.plan.pop(0) if self.connection.plan else []

    def fetchone(self):
        rows = self.connection.plan.pop(0) if self.connection.plan else []
        if isinstance(rows, dict):
            return rows
        return rows[0] if rows else None


class FakeSourceConnection:
    def __init__(self, plan):
        self.plan = list(plan)
        self.statements = []
        self.closed = False

    def cursor(self):
        return FakeSourceCursor(self)

    def close(self):
        self.closed = True


class SourceRosterTest(unittest.TestCase):
    def test_authoritative_roster_keeps_failed_and_successful_records(self):
        rows = [
            {
                "source_cook_job_id": 1, "owner": 9, "source_mac_time": datetime(2026, 7, 16, 8, 1),
                "sn": "SN001", "recipe_id": 10, "recipe_name": "first",
                "duration_seconds": 60, "create_time": datetime(2026, 7, 16, 8, 1),
                "whether": 1, "manual": 1, "device_name": "store-a",
                "spec": "15kW 铁锅 新版本机芯 SA50R4DFK-50MS", "robot_type": "",
                "hardware_version": "新版本机芯", "latest_update_package": "",
                "company_id": 9, "customer_name": "customer-a", "region": "无锡",
            },
            {
                "source_cook_job_id": 2, "owner": 9, "source_mac_time": datetime(2026, 7, 16, 9, 2),
                "sn": "SN001", "recipe_id": 11, "recipe_name": "second",
                "duration_seconds": 120, "create_time": datetime(2026, 7, 16, 9, 2),
                "whether": 2, "manual": 1, "device_name": "store-a",
                "spec": "15kW 铁锅 新版本机芯 SA50R4DFK-50MS", "robot_type": "",
                "hardware_version": "新版本机芯", "latest_update_package": "",
                "company_id": 9, "customer_name": "customer-a", "region": "无锡",
            },
        ]
        connections = []
        plans = {
            "btyc_statics": [[[{
                "stat_date": datetime(2026, 7, 16), "sn": "SN001", "production_count": 2,
                "store_name": "store-a", "customer_name": "customer-a",
            }]]],
            "btyc": [
                [[{"owner": 9}]],
                [rows],
                [[]],
            ],
        }

        def factory(database):
            connection = FakeSourceConnection(plans[database].pop(0))
            connections.append(connection)
            return connection

        roster = HeatingRateSourceClient(factory).fetch_roster(date(2026, 7, 16), date(2026, 7, 16))

        self.assertEqual(len(roster), 1)
        self.assertEqual(roster[0]["production_count"], 2)
        self.assertEqual([job["whether"] for job in roster[0]["jobs"]], [1, 2])
        self.assertEqual(roster[0]["rated_power_kw"], 15.0)
        self.assertEqual(roster[0]["hardware_status"], "applicable")
        self.assertTrue(all(connection.closed for connection in connections))
        statements = [sql for connection in connections for sql, _ in connection.statements]
        self.assertTrue(all(sql.startswith("SELECT") for sql in statements))
        self.assertTrue(any("FORCE INDEX(idx_owner_mac_time)" in sql for sql in statements))
        self.assertTrue(any("l.mac_time >= %s AND l.mac_time < %s" in sql for sql in statements))

    def test_daily_summary_keeps_a_production_machine_without_a_current_owner_or_job(self):
        plans = {
            "btyc_statics": [[[{
                "stat_date": datetime(2026, 7, 16), "sn": "SN-HISTORY",
                "production_count": 3, "store_name": "historical-store",
                "customer_name": "historical-customer",
            }]]],
            "btyc": [
                [[]],
                [[]],
                [[]],
            ],
        }

        def factory(database):
            return FakeSourceConnection(plans[database].pop(0))

        roster = HeatingRateSourceClient(factory).fetch_roster(
            date(2026, 7, 16), date(2026, 7, 16)
        )

        self.assertEqual(len(roster), 1)
        self.assertEqual(roster[0]["sn"], "SN-HISTORY")
        self.assertEqual(roster[0]["production_count"], 3)
        self.assertEqual(roster[0]["jobs"], [])
        self.assertEqual(roster[0]["store_name"], "historical-store")

    def test_mac_time_defines_the_stat_day_when_create_time_arrives_after_midnight(self):
        row = {
            "source_cook_job_id": 3, "owner": 9,
            "source_mac_time": datetime(2026, 7, 16, 23, 59),
            "sn": "SN-LATE", "recipe_id": 12, "recipe_name": "late",
            "duration_seconds": 60, "create_time": datetime(2026, 7, 17, 0, 1),
            "end_time": datetime(2026, 7, 17, 0, 1), "whether": 2, "manual": 1,
            "device_name": "store", "spec": "15kW", "robot_type": "",
            "hardware_version": "", "latest_update_package": "", "company_id": 9,
            "customer_name": "customer", "region": "无锡",
        }
        plans = {
            "btyc_statics": [[[{
                "stat_date": datetime(2026, 7, 16), "sn": "SN-LATE",
                "production_count": 1, "store_name": "store", "customer_name": "customer",
            }]]],
            "btyc": [
                [[{"owner": 9}]],
                [[row]],
                [[]],
            ],
        }

        def factory(database):
            return FakeSourceConnection(plans[database].pop(0))

        roster = HeatingRateSourceClient(factory).fetch_roster(
            date(2026, 7, 16), date(2026, 7, 16)
        )

        self.assertEqual(len(roster), 1)
        self.assertEqual(roster[0]["stat_date"], date(2026, 7, 16))
        self.assertEqual(roster[0]["jobs"][0]["source_cook_job_id"], 3)


class ClassificationStore:
    def active_threshold(self, power):
        return {
            "version": "report_15kw_v1", "status": "active",
            "a_threshold_c_per_second": 4.77, "b_threshold_c_per_second": 3.83,
        }

    def history(self, sn, through_date):
        return []


class DailySelectionTest(unittest.TestCase):
    def test_log_command_power_infers_rating_when_device_metadata_is_missing(self):
        start = datetime(2026, 7, 16, 9, 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_raw_package(root, start, power_kw=12.0)
            service = HeatingRateMonitorService(
                ClassificationStore(),
                source=None,
                prepare_package=lambda package: root,
            )
            fact = service._calculate_item(
                "run-1",
                {
                    "stat_date": date(2026, 7, 16),
                    "sn": "SN-POWER-FROM-LOG",
                    "rated_power_kw": None,
                    "hardware_status": "pending_validation",
                    "production_count": 1,
                    "jobs": [{
                        "id": 1,
                        "source_cook_job_id": 1,
                        "recipe_name": "power inferred",
                        "whether": 2,
                        "cook_start_time": start,
                        "cook_end_time": start + timedelta(seconds=25),
                    }],
                },
                [{
                    "id": 88,
                    "sn": "SN-POWER-FROM-LOG",
                    "file_name": "daily.zip",
                    "url": "https://example.invalid/x",
                    "create_time": start,
                }],
                {},
            )

        self.assertEqual(fact["calculation_status"], "valid")
        self.assertEqual(fact["rated_power_kw"], 12.0)
        self.assertEqual(fact["lineage"]["rated_power_source"], "log_command_power_max")
        self.assertAlmostEqual(fact["t_raw_c_per_second"], 5.0, places=6)

    def test_first_failed_job_is_retained_before_second_valid_job(self):
        start = datetime(2026, 7, 16, 9, 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_raw_package(root, start)
            service = HeatingRateMonitorService(
                ClassificationStore(),
                source=None,
                prepare_package=lambda package: root,
            )
            item = {
                "stat_date": date(2026, 7, 16), "sn": "SN001", "customer_name": "c",
                "store_name": "s", "region": "r", "rated_power_kw": 15.0,
                "hardware_status": "applicable", "hardware_reason": "verified",
                "production_count": 2,
                "jobs": [
                    {"id": 1, "source_cook_job_id": 1, "recipe_name": "bad", "whether": 1,
                     "cook_start_time": start - timedelta(hours=1), "cook_end_time": start - timedelta(hours=1) + timedelta(seconds=25)},
                    {"id": 2, "source_cook_job_id": 2, "recipe_name": "good", "whether": 2,
                     "cook_start_time": start, "cook_end_time": start + timedelta(seconds=25)},
                ],
            }
            package = {"id": 88, "sn": "SN001", "file_name": "daily.zip", "url": "https://example.invalid/x", "create_time": start}
            fact = service._calculate_item("run-1", item, [package], {})
            classification = service._classify_fact(42, fact)

        self.assertEqual(fact["calculation_status"], "valid")
        self.assertEqual(fact["cook_job_id"], 2)
        self.assertEqual(fact["skipped_jobs"][0]["failure_reason"], "cook_not_successful")
        self.assertEqual(classification["risk_status"], "normal")
        self.assertEqual(classification["rolling_risk_status"], "insufficient_evidence")


class DurableWorkerTest(unittest.TestCase):
    def test_one_invalid_roster_row_is_failed_without_stopping_valid_machine(self):
        valid = {
            "stat_date": "2026-07-16", "sn": "SN-GOOD", "customer_name": "c",
            "store_name": "s", "region": "r", "rated_power_kw": 15.0,
            "hardware_status": "pending_validation", "hardware_reason": "missing sensor",
            "production_count": 1, "jobs": [],
        }

        class Store:
            def __init__(self):
                self.pending_reads = 0
                self.facts = []
                self.finished = []

            @contextmanager
            def advisory_lock(self, timeout_seconds=0):
                yield True

            def claim_run(self, run_id):
                return True

            def get_run(self, run_id):
                return {
                    "run_id": run_id, "start_date": "2026-07-16", "end_date": "2026-07-16",
                    "trigger_type": "manual", "status": "running",
                }

            def initialize_run_items(self, run_id, roster):
                self.items = []
                for item in roster:
                    row = dict(item)
                    if not row.get("sn"):
                        row["sn"] = "invalid-roster-test"
                        row["roster_validation_error"] = "invalid_source_row,invalid_sn"
                    self.items.append(row)
                return len(self.items)

            def pending_run_items(self, run_id, stat_date, limit=5000):
                self.pending_reads += 1
                return list(self.items) if self.pending_reads == 1 else []

            def mark_item_running(self, run_id, stat_date, sn):
                return None

            def upsert_daily_fact(self, fact):
                self.facts.append(dict(fact))
                return len(self.facts)

            def upsert_classification(self, fact_id, classification):
                return None

            def active_threshold(self, power):
                return None

            def history(self, sn, through_date):
                return []

            def finish_item(self, run_id, stat_date, sn, **kwargs):
                self.finished.append((sn, kwargs))

            def finalize_run(self, run_id):
                failed = sum(bool(kwargs.get("failed")) for _, kwargs in self.finished)
                return {
                    "run_id": run_id, "status": "completed_with_failures",
                    "total_count": len(self.finished),
                    "completed_count": len(self.finished) - failed,
                    "failed_count": failed,
                }

        class Source:
            def fetch_roster(self, start_date, end_date):
                return [object(), valid]

            def fetch_packages(self, sns, start_date, end_date):
                return {}

        store = Store()
        result = HeatingRateMonitorService(
            store, Source(), prepare_package=lambda package: None
        ).process_run("run-1")

        self.assertEqual(result["status"], "completed_with_failures")
        self.assertEqual(result["total_count"], 2)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(
            {fact["sn"]: fact["failure_reason"] for fact in store.facts},
            {
                "invalid-roster-test": "invalid_roster_item",
                "SN-GOOD": "no_qualified_job",
            },
        )
        self.assertEqual(
            {sn: kwargs.get("error_stage") for sn, kwargs in store.finished},
            {"invalid-roster-test": "roster_validation", "SN-GOOD": None},
        )

    def test_recovery_consumes_a_persisted_pending_item_missing_from_the_current_roster(self):
        old_snapshot = {
            "stat_date": "2026-07-16", "sn": "SN-OLD", "customer_name": "c",
            "store_name": "s", "region": "r", "rated_power_kw": 15.0,
            "hardware_status": "pending_validation", "hardware_reason": "missing sensor",
            "production_count": 1, "jobs": [],
        }

        class Store:
            def __init__(self):
                self.finished = []
                self.pending_reads = 0

            @contextmanager
            def advisory_lock(self, timeout_seconds=0):
                yield True

            def claim_run(self, run_id):
                return True

            def get_run(self, run_id):
                return {
                    "run_id": run_id, "start_date": "2026-07-16", "end_date": "2026-07-16",
                    "trigger_type": "recovery", "status": "running",
                }

            def initialize_run_items(self, run_id, roster):
                self.current_roster = list(roster)
                return 1

            def pending_run_items(self, run_id, stat_date, limit=5000):
                self.pending_reads += 1
                return [old_snapshot] if self.pending_reads == 1 else []

            def mark_item_running(self, run_id, stat_date, sn):
                return None

            def upsert_daily_fact(self, fact):
                self.fact = fact
                return 41

            def active_threshold(self, power):
                return None

            def history(self, sn, through_date):
                return []

            def upsert_classification(self, fact_id, classification):
                self.classification = classification

            def finish_item(self, run_id, stat_date, sn, **kwargs):
                self.finished.append((str(stat_date), sn, kwargs))

            def finalize_run(self, run_id):
                return {"run_id": run_id, "status": "completed", "total_count": 1, "completed_count": 1}

        class Source:
            def fetch_roster(self, start_date, end_date):
                return []

            def fetch_packages(self, sns, start_date, end_date):
                self.requested_sns = list(sns)
                return {}

        store = Store()
        source = Source()
        service = HeatingRateMonitorService(store, source, prepare_package=lambda package: None)

        result = service.process_run("run-1")

        self.assertEqual(result["status"], "completed")
        self.assertEqual(source.requested_sns, ["SN-OLD"])
        self.assertEqual(store.finished[0][1], "SN-OLD")
        self.assertEqual(store.fact["calculation_status"], "no_qualified_job")


class ApiStore:
    def __init__(self):
        self.filters = None

    def overview(self, filters):
        self.filters = filters
        return {"summary": {}, "run": None, "algorithm_version": ALGORITHM_VERSION}

    def daily(self, filters, limit, offset):
        self.filters = filters
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "summary": {}}

    def export_rows(self, filters, max_rows):
        self.filters = filters
        return [{"sn": "=formula", "stat_date": "2026-07-16"}]

    def create_run(self, start, end, created_by, trigger_type):
        return {"run_id": "run-1", "status": "queued", "start_date": start, "end_date": end}

    def get_run(self, run_id):
        return {"run_id": run_id, "status": "queued"}

    def trend(self, sn):
        return {"sn": sn, "items": [], "summary": {}}

    def detail(self, sn, day):
        return {"fact": {"sn": sn, "stat_date": day}, "fit_points": [], "power_points": [], "skipped_jobs": [], "other_jobs": [], "source": {}}


class ApiContractTest(unittest.TestCase):
    def test_auth_filters_admin_and_csv_audit_contracts(self):
        store = ApiStore()
        service = type("Service", (), {"store": store, "kick_run": lambda self, run_id: None})()
        audits = []

        def auth(authorization=None, token=None):
            if authorization not in {"Bearer user", "Bearer admin"}:
                raise HTTPException(status_code=401, detail="Unauthorized")
            return authorization.split()[-1]

        def admin(authorization=None, token=None):
            username = auth(authorization, token)
            if username != "admin":
                raise HTTPException(status_code=403, detail="Admin only")
            return username

        router = build_router(service, require_auth=auth, require_admin=admin, audit_event=lambda *a, **k: audits.append((a, k)))
        endpoints = {route.path: route.endpoint for route in router.routes}
        daily = endpoints["/api/heating-rate-monitor/daily"]
        common = dict(
            start_date="", end_date="", sn="", customer="", store="", region="",
            rated_power_kw=15.0, hardware_status="", calculation_status="", risk_status="",
            min_r_squared=None, min_valid_days=None, consecutive_abnormal=True,
            limit=25, offset=50,
        )
        with self.assertRaises(HTTPException) as unauthorized:
            daily(**common, authorization=None)
        self.assertEqual(unauthorized.exception.status_code, 401)
        response = daily(**common, authorization="Bearer user")
        self.assertEqual(response["limit"], 25)
        self.assertEqual(store.filters["power_kw"], 15.0)
        self.assertEqual(store.filters["consecutive_abnormal"], 1)
        create_run = endpoints["/api/heating-rate-monitor/runs"]
        payload = HeatingRateRunRequest(start_date="2026-07-16", end_date="2026-07-16")
        with self.assertRaises(HTTPException) as forbidden:
            create_run(payload=payload, request=object(), authorization="Bearer user")
        self.assertEqual(forbidden.exception.status_code, 403)
        created = create_run(payload=payload, request=object(), authorization="Bearer admin")
        self.assertEqual(created["status"], "queued")

        poll_run = endpoints["/api/heating-rate-monitor/runs/{run_id}"]
        with self.assertRaises(HTTPException) as poll_forbidden:
            poll_run(run_id="run-1", authorization="Bearer user")
        self.assertEqual(poll_forbidden.exception.status_code, 403)
        self.assertEqual(poll_run(run_id="run-1", authorization="Bearer admin")["run_id"], "run-1")

        export = endpoints["/api/heating-rate-monitor/export.csv"]
        export_response = export(
            request=object(), start_date="", end_date="", sn="", customer="", store="", region="",
            rated_power_kw=None, hardware_status="", calculation_status="", risk_status="",
            min_r_squared=None, min_valid_days=None, consecutive_abnormal=False,
            authorization="Bearer user",
        )
        self.assertEqual(export_response.media_type, "text/csv; charset=utf-8")
        self.assertEqual(len(audits), 2)

    def test_csv_renderer_protects_formula_cells(self):
        content = render_export_csv([{"sn": "@cmd", "stat_date": "2026-07-16"}]).decode("utf-8-sig")
        self.assertIn("'@cmd", content)

    def test_csv_renderer_protects_formulas_after_whitespace_and_control_prefixes(self):
        content = render_export_csv([
            {"sn": "\t=cmd", "customer_name": "  +SUM(1,1)", "store_name": "\r@cmd"},
        ]).decode("utf-8-sig")
        self.assertIn("'\t=cmd", content)
        self.assertIn("'  +SUM(1,1)", content)
        self.assertIn("'\r@cmd", content)

    def test_worker_events_are_structured_and_run_correlated(self):
        stream = StringIO()
        with redirect_stdout(stream):
            _emit_monitor_event(
                "heating_rate_run_completed",
                run_id="run-1",
                status="completed",
                total_count=3,
            )
        payload = json.loads(stream.getvalue())
        self.assertEqual(payload["event"], "heating_rate_run_completed")
        self.assertEqual(payload["run_id"], "run-1")
        self.assertEqual(payload["total_count"], 3)
        self.assertIn("timestamp", payload)


if __name__ == "__main__":
    unittest.main()
