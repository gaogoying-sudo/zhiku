# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import unittest
import uuid
from datetime import date, datetime
from decimal import Decimal

from deploy.backend.heating_rate_monitor_store import (
    ALGORITHM_VERSION,
    MAX_PAGE_SIZE,
    RUN_LOCK_NAME,
    TABLE_NAMES,
    HeatingRateMonitorStore,
    StoreConflict,
    StoreValidationError,
    build_daily_query,
)


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, args=None):
        normalized = " ".join(str(sql).split())
        self.connection.statements.append((normalized, tuple(args or ())))
        response = self.connection.plan.pop(0) if self.connection.plan else {}
        if response.get("error"):
            raise response["error"]
        self.rows = list(response.get("rows") or [])
        self.rowcount = int(response.get("rowcount") or 0)
        return self.rowcount

    def executemany(self, sql, args_seq):
        args_list = list(args_seq)
        normalized = " ".join(str(sql).split())
        for args in args_list:
            self.connection.statements.append((normalized, tuple(args or ())))
        response = self.connection.plan.pop(0) if self.connection.plan else {}
        if response.get("error"):
            raise response["error"]
        self.rows = list(response.get("rows") or [])
        self.rowcount = int(response.get("rowcount") or len(args_list))
        return self.rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeConnection:
    def __init__(self, plan=None):
        self.plan = list(plan or [])
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class FakeConnectionFactory:
    def __init__(self, *plans):
        self.plans = list(plans)
        self.connections = []

    def __call__(self):
        plan = self.plans.pop(0) if self.plans else []
        connection = FakeConnection(plan)
        self.connections.append(connection)
        return connection


FIXED_NOW = datetime(2026, 7, 17, 12, 30, 0)
FIXED_UUID = uuid.UUID("11111111-2222-3333-4444-555555555555")


class SchemaAndThresholdTest(unittest.TestCase):
    def test_installs_exactly_five_tables_and_safe_threshold_seeds(self):
        factory = FakeConnectionFactory([])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        store.ensure_schema()

        connection = factory.connections[0]
        sql_text = "\n".join(sql for sql, _ in connection.statements)
        for table in TABLE_NAMES:
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", sql_text)
        self.assertEqual(sum("CREATE TABLE IF NOT EXISTS" in sql for sql, _ in connection.statements), 5)
        seed_calls = [(sql, args) for sql, args in connection.statements if "INSERT IGNORE INTO heating_rate_threshold_versions" in sql]
        self.assertEqual(len(seed_calls), 3)

        seeds = {args[0]: args for _, args in seed_calls}
        self.assertEqual(seeds["report_15kw_v1"][2:7], (15.0, "active", 4.77, 3.83, "起火风险监控策略整合分析报告：15kW 报告建议值"))
        self.assertEqual(seeds["report_12kw_body_draft_v1"][2:6], (12.0, "draft", 3.73, 2.96))
        self.assertEqual(seeds["report_12kw_chart_draft_v1"][2:6], (12.0, "draft", 3.71, 3.02))
        self.assertFalse(any(args[2] == 12.0 and args[3] == "active" for _, args in seed_calls))
        self.assertIn("UNIQUE KEY uniq_heating_daily_fact(stat_date, sn, algorithm_version)", sql_text)
        self.assertIn("UNIQUE KEY uniq_heating_run_item(run_id, stat_date, sn)", sql_text)
        self.assertIn("roster_json LONGTEXT", sql_text)
        self.assertEqual(connection.commits, 1)
        self.assertTrue(connection.closed)

    def test_schema_migration_does_not_hide_permission_failures(self):
        error = RuntimeError(1142, "ALTER command denied")
        factory = FakeConnectionFactory([{}, {}, {}, {}, {}, {"error": error}])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        with self.assertRaises(RuntimeError):
            store.ensure_schema()

        self.assertEqual(factory.connections[0].rollbacks, 1)


class QueryBuilderTest(unittest.TestCase):
    def test_values_are_parameterized_and_identifiers_are_whitelisted(self):
        malicious = "01%' OR 1=1 --"
        query = build_daily_query(
            {
                "start_date": "2026-07-01",
                "end_date": "2026-07-07",
                "sn": malicious,
                "power_kw": 15,
                "risk_status": "b_candidate",
                "sort_by": "r_squared",
                "sort_dir": "asc",
            },
            limit=50,
            offset=100,
        )

        self.assertNotIn(malicious, query.where_sql)
        self.assertIn(f"%{malicious}%", query.args)
        self.assertEqual(query.order_sql, "f.r_squared ASC, f.sn ASC")
        self.assertEqual((query.limit, query.offset), (50, 100))

    def test_rejects_untrusted_sort_dates_and_page_bounds(self):
        with self.assertRaises(StoreValidationError):
            build_daily_query({"sort_by": "stat_date; DROP TABLE x"})
        with self.assertRaises(StoreValidationError):
            build_daily_query({"start_date": "2026-07-08", "end_date": "2026-07-01"})
        with self.assertRaises(StoreValidationError):
            build_daily_query({}, limit=MAX_PAGE_SIZE + 1)
        with self.assertRaises(StoreValidationError):
            build_daily_query({"power_kw": 13})


class ReadModelTest(unittest.TestCase):
    def test_printable_source_sn_is_not_dropped_by_validation(self):
        factory = FakeConnectionFactory([{"rows": [{
            "id": 1, "sn": "SN.历史-01", "stat_date": date(2026, 7, 16),
            "algorithm_version": ALGORITHM_VERSION,
        }]}])
        store = HeatingRateMonitorStore(factory)

        detail = store.detail("SN.历史-01", "2026-07-16")

        self.assertEqual(detail["fact"]["sn"], "SN.历史-01")
        self.assertEqual(factory.connections[0].statements[0][1][0], "SN.历史-01")

    def test_daily_contract_has_true_total_pagination_and_summary(self):
        factory = FakeConnectionFactory([
            {"rows": [{"total": 2}]},
            {"rows": [
                {
                    "id": 1,
                    "stat_date": date(2026, 7, 16),
                    "sn": "0101",
                    "t_raw_c_per_second": Decimal("4.123456"),
                    "risk_status": "a_candidate",
                }
            ]},
            {"rows": [{
                "production_machines": 2,
                "production_machine_days": 2,
                "valid_count": 1,
                "normal_count": 0,
                "a_candidate_count": 1,
                "b_candidate_count": 0,
                "no_valid_count": 0,
                "data_delayed_count": 1,
                "not_applicable_count": 0,
                "threshold_pending_count": 0,
            }]},
        ])
        store = HeatingRateMonitorStore(factory)
        result = store.daily({"sn": "0101"}, limit=25, offset=50)

        self.assertEqual(set(result), {"items", "total", "limit", "offset", "summary"})
        self.assertEqual((result["total"], result["limit"], result["offset"]), (2, 25, 50))
        self.assertEqual(result["items"][0]["stat_date"], "2026-07-16")
        self.assertAlmostEqual(result["summary"]["valid_coverage_rate"], 0.5)
        statements = factory.connections[0].statements
        self.assertTrue(all("0101" not in sql for sql, _ in statements))
        self.assertTrue(any("%0101%" in args for _, args in statements))
        self.assertTrue(any(args[-2:] == (25, 50) for _, args in statements))

    def test_overview_contract_is_stable_when_a_latest_run_exists(self):
        factory = FakeConnectionFactory([
            {"rows": [{"latest_complete_date": date(2026, 7, 16), "updated_at": FIXED_NOW}]},
            {"rows": [{
                "run_id": "run-1",
                "status": "running",
                "progress_percent": Decimal("62.50"),
                "error_stage": None,
                "error_message": None,
                "updated_at": FIXED_NOW,
            }]},
            {"rows": [{"production_machines": 4, "production_machine_days": 4, "valid_count": 3}]},
        ])
        overview = HeatingRateMonitorStore(factory).overview()

        self.assertEqual(
            set(overview),
            {"latest_complete_date", "last_updated_at", "algorithm_version", "run", "summary"},
        )
        self.assertEqual(overview["latest_complete_date"], "2026-07-16")
        self.assertEqual(overview["run"]["progress_percent"], 62.5)
        self.assertEqual(overview["summary"]["production_machines"], 4)
        self.assertEqual(overview["summary"]["valid_coverage_rate"], 0.75)
        self.assertEqual(
            set(overview["summary"]),
            {
                "production_machines", "production_machine_days", "valid_count", "valid_coverage_rate", "normal_count",
                "a_candidate_count", "b_candidate_count", "no_valid_count",
                "data_delayed_count", "not_applicable_count", "threshold_pending_count",
            },
        )

    def test_trend_uses_five_valid_days_and_detail_splits_evidence(self):
        trend_rows = [
            {"stat_date": date(2026, 7, 16), "t_raw_c_per_second": Decimal("3.0"), "risk_status": "b_candidate", "rolling_risk_status": "a_candidate"},
            {"stat_date": date(2026, 7, 15), "t_raw_c_per_second": Decimal("4.0"), "risk_status": "a_candidate", "rolling_risk_status": "a_candidate"},
            {"stat_date": date(2026, 7, 14), "t_raw_c_per_second": Decimal("5.0"), "risk_status": "normal", "rolling_risk_status": "normal"},
        ]
        detail_row = {
            "id": 9,
            "stat_date": date(2026, 7, 16),
            "sn": "0101",
            "algorithm_version": ALGORITHM_VERSION,
            "fit_points_json": '[{"time_seconds":0.0,"infrared_temp_c":50}]',
            "power_points_json": '[{"time_seconds":0.0,"actual_power_kw":15}]',
            "skipped_jobs_json": '[{"job_id":1,"failure_reason":"low_r2"}]',
            "other_jobs_json": '[{"job_id":2}]',
            "source_json": '{"file_id":88}',
            "sample_info_json": '{"precision_source":"fractional_timestamp"}',
            "power_quality_json": '{"valid":true,"stable_duration_seconds":6.5}',
            "lineage_json": '{"timezone":"Asia/Shanghai"}',
        }
        factory = FakeConnectionFactory(
            [{"rows": trend_rows}],
            [{"rows": [detail_row]}],
        )
        store = HeatingRateMonitorStore(factory)

        trend = store.trend("0101")
        detail = store.detail("0101", "2026-07-16")

        self.assertEqual(set(trend), {"sn", "items", "summary"})
        self.assertEqual([item["stat_date"] for item in trend["items"]], ["2026-07-14", "2026-07-15", "2026-07-16"])
        self.assertEqual(trend["summary"]["median_t_raw_c_per_second"], 4.0)
        self.assertEqual(trend["summary"]["b_candidate_days"], 1)
        self.assertEqual(
            set(detail),
            {
                "fact", "fit_points", "power_points", "skipped_jobs", "other_jobs",
                "source", "sample_info", "power_quality", "lineage",
            },
        )
        self.assertEqual(detail["fit_points"][0]["infrared_temp_c"], 50)
        self.assertEqual(detail["skipped_jobs"][0]["job_id"], 1)
        self.assertEqual(detail["source"], {"file_id": 88})
        self.assertEqual(detail["sample_info"]["precision_source"], "fractional_timestamp")
        self.assertTrue(detail["power_quality"]["valid"])
        self.assertEqual(detail["lineage"]["timezone"], "Asia/Shanghai")


class PersistentRunTest(unittest.TestCase):
    def test_malformed_roster_row_is_queued_with_a_stable_placeholder(self):
        malformed = {
            "stat_date": "2026-07-16",
            "sn": "bad/sn",
            "customer_name": "customer",
            "store_name": "store",
            "production_count": "not-a-number",
            "rated_power_kw": float("inf"),
            "jobs": "not-a-list",
        }
        factory = FakeConnectionFactory(
            [{}, {}, {"rows": [{"total": 1}]}, {}],
            [{}, {}, {"rows": [{"total": 1}]}, {}],
        )
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        first_total = store.initialize_run_items("run-1", [malformed])
        second_total = store.initialize_run_items("run-2", [malformed])

        self.assertEqual((first_total, second_total), (1, 1))
        snapshots = []
        for connection in factory.connections:
            insert = next(
                (sql, args) for sql, args in connection.statements
                if sql.startswith("INSERT INTO heating_rate_monitor_run_items")
            )
            snapshots.append(json.loads(insert[1][-2]))
        self.assertEqual(snapshots[0]["sn"], snapshots[1]["sn"])
        self.assertTrue(snapshots[0]["sn"].startswith("invalid-roster-"))
        self.assertEqual(snapshots[0]["production_count"], 0)
        self.assertIsNone(snapshots[0]["rated_power_kw"])
        self.assertEqual(snapshots[0]["jobs"], [])
        self.assertEqual(
            set(snapshots[0]["roster_validation_error"].split(",")),
            {"invalid_sn", "invalid_production_count", "invalid_rated_power_kw", "invalid_jobs"},
        )

    def test_roster_snapshot_is_durable_and_pending_items_restore_it(self):
        roster = {
            "stat_date": "2026-07-16", "sn": "SN001", "customer_name": "customer",
            "store_name": "store", "region": "region", "rated_power_kw": 15,
            "hardware_status": "pending_validation", "hardware_reason": "missing sensor",
            "production_count": 2,
            "jobs": [{"id": 7, "cook_start_time": "2026-07-16 08:00:00", "whether": 2}],
        }
        factory = FakeConnectionFactory(
            [{}, {}, {"rows": [{"total": 1}]}, {}],
            [{"rows": [{
                "stat_date": date(2026, 7, 16), "sn": "SN001", "status": "queued",
                "roster_json": json.dumps(roster, ensure_ascii=False),
            }]}],
        )
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        store.initialize_run_items("run-1", [roster])
        pending = store.pending_run_items("run-1", "2026-07-16")

        insert = next(
            (sql, args) for sql, args in factory.connections[0].statements
            if sql.startswith("INSERT INTO heating_rate_monitor_run_items")
        )
        self.assertIn("roster_json", insert[0])
        self.assertIn('"jobs"', insert[1][-2])
        self.assertEqual(pending[0]["jobs"][0]["id"], 7)
        self.assertEqual(pending[0]["stat_date"], "2026-07-16")

    def test_finish_item_updates_progress_without_rescanning_the_whole_queue(self):
        factory = FakeConnectionFactory([
            {"rowcount": 1},
            {"rowcount": 1},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        store.finish_item("run-1", "2026-07-16", "SN001")

        statements = factory.connections[0].statements
        self.assertFalse(any("SELECT COUNT(*) AS total" in sql for sql, _ in statements))
        counter_sql, counter_args = statements[1]
        self.assertIn("completed_count=completed_count+%s", counter_sql)
        self.assertEqual(counter_args[:2], (1, 0))
        self.assertIn("status IN ('queued','retry_pending','running')", statements[0][0])

    def test_fail_run_cannot_overwrite_a_committed_terminal_status(self):
        factory = FakeConnectionFactory([{"rowcount": 0}])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        store.fail_run("run-1", "worker", "public failure")

        sql, _ = factory.connections[0].statements[0]
        self.assertIn("status IN ('queued','running','retry_pending')", sql)

    def test_create_run_validates_range_checks_conflict_and_returns_pollable_state(self):
        run_row = {
            "run_id": str(FIXED_UUID),
            "schedule_key": None,
            "trigger_type": "manual",
            "start_date": date(2026, 7, 10),
            "end_date": date(2026, 7, 16),
            "algorithm_version": ALGORITHM_VERSION,
            "status": "queued",
            "current_stage": "queued",
            "total_count": 0,
            "completed_count": 0,
            "failed_count": 0,
            "progress_percent": Decimal("0"),
            "retry_count": 0,
            "retry_status": "not_needed",
            "created_by": "admin",
            "requested_at": FIXED_NOW,
            "updated_at": FIXED_NOW,
        }
        factory = FakeConnectionFactory(
            [
                {"rows": [{"acquired": 1}]},
                {"rows": []},
                {},
                {"rows": [{"released": 1}]},
            ],
            [{"rows": [run_row]}],
        )
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW, uuid_factory=lambda: FIXED_UUID)

        run = store.create_run("2026-07-10", "2026-07-16", created_by="admin")

        self.assertEqual(run["run_id"], str(FIXED_UUID))
        self.assertEqual(run["status"], "queued")
        insert = next((sql, args) for sql, args in factory.connections[0].statements if sql.startswith("INSERT INTO heating_rate_monitor_runs"))
        self.assertNotIn("admin", insert[0])
        self.assertIn("admin", insert[1])
        self.assertEqual(factory.connections[0].commits, 1)
        self.assertTrue(any("GET_LOCK" in sql for sql, _ in factory.connections[0].statements))
        self.assertTrue(any("RELEASE_LOCK" in sql for sql, _ in factory.connections[0].statements))
        with self.assertRaises(StoreValidationError):
            store.create_run("2026-01-01", "2026-03-01", created_by="admin")

    def test_overlapping_active_run_is_a_conflict(self):
        factory = FakeConnectionFactory([
            {"rows": [{"acquired": 1}]},
            {"rows": [{"run_id": "active-1"}]},
            {"rows": [{"released": 1}]},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)
        with self.assertRaises(StoreConflict):
            store.create_run("2026-07-15", "2026-07-16", created_by="admin")
        self.assertEqual(factory.connections[0].rollbacks, 1)

    def test_existing_schedule_key_is_not_requeued_every_scheduler_cycle(self):
        factory = FakeConnectionFactory([
            {"rows": [{"acquired": 1}]},
            {"rows": [{"run_id": "daily-existing"}]},
            {"rows": [{"released": 1}]},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        with self.assertRaises(StoreConflict):
            store.create_run(
                "2026-07-14",
                "2026-07-16",
                created_by="scheduler",
                trigger_type="scheduled",
                schedule_key="daily-2026-07-16",
            )

        self.assertFalse(any(sql.startswith("INSERT INTO heating_rate_monitor_runs") for sql, _ in factory.connections[0].statements))

    def test_transient_source_failure_uses_a_bounded_durable_retry(self):
        factory = FakeConnectionFactory([
            {"rows": [{"retry_count": 0}]},
            {"rowcount": 1},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        self.assertTrue(
            store.defer_run_retry(
                "run-1",
                "source_roster",
                "public message",
                max_retries=3,
            )
        )
        sql_text = "\n".join(sql for sql, _ in factory.connections[0].statements)
        self.assertIn("status='retry_pending'", sql_text)
        self.assertIn("retry_count=retry_count+1", sql_text)
        self.assertNotIn("private", sql_text)

    def test_recovery_moves_stale_run_and_only_running_items_to_retry_pending(self):
        factory = FakeConnectionFactory([
            {"rows": [{"run_id": "run-a"}, {"run_id": "run-b"}]},
            {}, {}, {}, {},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        recovered = store.recover_stale_runs(datetime(2026, 7, 17, 12, 0, 0))

        self.assertEqual(recovered, ["run-a", "run-b"])
        sql_text = "\n".join(sql for sql, _ in factory.connections[0].statements)
        self.assertEqual(sql_text.count("heating_rate_monitor_run_items SET status='retry_pending'"), 2)
        self.assertEqual(sql_text.count("heating_rate_monitor_runs SET status='retry_pending'"), 2)
        self.assertIn("AND status='running'", sql_text)
        self.assertEqual(factory.connections[0].commits, 1)

    def test_advisory_lock_is_database_scoped_and_released(self):
        factory = FakeConnectionFactory([
            {"rows": [{"acquired": 1}]},
            {"rows": [{"released": 1}]},
        ])
        store = HeatingRateMonitorStore(factory)

        with store.advisory_lock(timeout_seconds=0) as acquired:
            self.assertTrue(acquired)
        statements = factory.connections[0].statements
        self.assertEqual(statements[0][1], (RUN_LOCK_NAME, 0))
        self.assertEqual(statements[1][1], (RUN_LOCK_NAME,))
        self.assertTrue(factory.connections[0].closed)


class FactWriteModelTest(unittest.TestCase):
    def test_roster_initialization_is_idempotent_and_leaves_existing_facts_intact(self):
        factory = FakeConnectionFactory([
            {}, {}, {"rows": [{"total": 1}]}, {},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)

        total = store.initialize_run_items("run-1", [{
            "stat_date": "2026-07-16", "sn": "SN001", "customer_name": "customer",
            "store_name": "store", "region": "region", "rated_power_kw": 15,
            "hardware_status": "pending_validation", "hardware_reason": "missing sensor",
            "production_count": 2,
        }])

        self.assertEqual(total, 1)
        statements = factory.connections[0].statements
        run_item_insert = next(sql for sql, _ in statements if sql.startswith("INSERT INTO heating_rate_monitor_run_items"))
        self.assertIn("ON DUPLICATE KEY UPDATE", run_item_insert)
        self.assertIn("roster_json", run_item_insert)
        skeleton = next(sql for sql, _ in statements if sql.startswith("INSERT IGNORE INTO heating_rate_daily_facts"))
        self.assertIn("INSERT IGNORE", skeleton)
        self.assertNotIn("ON DUPLICATE KEY UPDATE", skeleton)

    def test_late_recalculation_upserts_the_same_daily_fact_key(self):
        factory = FakeConnectionFactory(
            [{}, {"rows": [{"id": 9}]}],
            [{}, {"rows": [{"id": 9}]}],
        )
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)
        fact = {
            "stat_date": "2026-07-16", "sn": "SN001", "run_id": "run-1",
            "calculation_status": "valid", "rated_power_kw": 15,
            "hardware_status": "applicable", "production_count": 1,
            "t_raw_c_per_second": 5.0, "r_squared": 1.0,
            "fit_points": [{"time_seconds": 1, "infrared_temp_c": 50}],
            "power_points": [{"time_seconds": 1, "actual_power_kw": 15}],
        }

        first_id = store.upsert_daily_fact(fact)
        second_id = store.upsert_daily_fact({**fact, "run_id": "run-2", "t_raw_c_per_second": 4.9})

        self.assertEqual((first_id, second_id), (9, 9))
        for connection in factory.connections:
            upsert_sql = connection.statements[0][0]
            self.assertIn("ON DUPLICATE KEY UPDATE", upsert_sql)
            self.assertIn("run_id=VALUES(run_id)", upsert_sql)
            self.assertIn("updated_at=VALUES(updated_at)", upsert_sql)

    def test_claim_run_is_compare_and_swap(self):
        factory = FakeConnectionFactory([
            {"rowcount": 1},
        ])
        store = HeatingRateMonitorStore(factory, clock=lambda: FIXED_NOW)
        self.assertTrue(store.claim_run("run-1"))
        sql, args = factory.connections[0].statements[0]
        self.assertIn("status IN ('queued','retry_pending')", sql)
        self.assertEqual(args[-1], "run-1")


if __name__ == "__main__":
    unittest.main()
