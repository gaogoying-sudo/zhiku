# -*- coding: utf-8 -*-
import unittest

from deploy.backend.heating_rate_monitor import (
    ALGORITHM_VERSION,
    STATUS_VALID,
    calculate_heating_rate,
    classify_heating_rate,
    parse_c1_raw_temperature_log,
    rolling_five_day_summary,
    select_first_qualified_job,
)


def temperature_series(rate=5.0, interval=0.5, start=-1.0, end=24.0, noise=None):
    rows = []
    count = int(round((end - start) / interval)) + 1
    for index in range(count):
        time_seconds = start + index * interval
        value = 45.0 + rate * (time_seconds - start)
        if noise:
            value += noise(index)
        rows.append({
            "sample_index": index,
            "time_seconds": time_seconds,
            "infrared_temp_c": value,
        })
    return rows


def power_series(value=15.0, interval=0.5, start=-1.0, end=24.0):
    count = int(round((end - start) / interval)) + 1
    return [
        {"time_seconds": start + index * interval, "actual_power_kw": value}
        for index in range(count)
    ]


class HeatingRateAlgorithmTest(unittest.TestCase):
    def test_perfect_linear_fit_uses_full_50_to_150_window(self):
        result = calculate_heating_rate(
            temperature_series(rate=5.0),
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["algorithm_version"], ALGORITHM_VERSION)
        self.assertEqual(result["calculation_status"], STATUS_VALID)
        self.assertAlmostEqual(result["t_raw_c_per_second"], 5.0, places=8)
        self.assertAlmostEqual(result["r_squared"], 1.0, places=8)
        self.assertEqual(result["observed_start_c"], 50.0)
        self.assertEqual(result["observed_end_c"], 150.0)
        self.assertGreaterEqual(result["fit_duration_seconds"], 6.0)

    def test_small_deterministic_noise_can_still_pass(self):
        result = calculate_heating_rate(
            temperature_series(rate=5.0, noise=lambda index: (index % 3 - 1) * 0.3),
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["calculation_status"], STATUS_VALID)
        self.assertGreaterEqual(result["r_squared"], 0.95)

    def test_low_quality_curve_fails_r_squared(self):
        result = calculate_heating_rate(
            temperature_series(rate=5.0, noise=lambda index: 22.0 if index % 2 else -22.0),
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["calculation_status"], "invalid")
        self.assertEqual(result["failure_reason"], "r_squared_below_threshold")

    def test_incomplete_temperature_range_is_not_normal(self):
        rows = temperature_series(rate=2.0, end=20.0)
        result = calculate_heating_rate(
            rows,
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["failure_reason"], "temperature_end_not_crossed")

    def test_second_level_samples_are_rejected(self):
        result = calculate_heating_rate(
            temperature_series(rate=5.0, interval=1.0),
            power_series(15.0, interval=1.0),
            rated_power_kw=15,
            sample_interval_seconds=1.0,
        )
        self.assertEqual(result["failure_reason"], "sample_precision_insufficient")

    def test_missing_temperature_sample_breaks_continuity(self):
        rows = temperature_series(rate=5.0)
        del rows[20]
        result = calculate_heating_rate(
            rows,
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["failure_reason"], "temperature_timeline_discontinuous")

    def test_regular_timestamps_cannot_hide_a_sample_sequence_gap(self):
        rows = temperature_series(rate=5.0)
        for row in rows[20:]:
            row["sample_index"] += 1
        result = calculate_heating_rate(
            rows,
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["failure_reason"], "temperature_sequence_discontinuous")

    def test_array_position_is_not_used_as_a_fake_timeline(self):
        rows = [{"infrared_temp_c": 45.0 + index * 2.5} for index in range(60)]
        result = calculate_heating_rate(
            rows,
            power_series(15.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["calculation_status"], "no_data")
        self.assertEqual(result["failure_reason"], "temperature_samples_missing")

    def test_power_out_of_range_rejects_measurement(self):
        result = calculate_heating_rate(
            temperature_series(rate=5.0),
            power_series(12.5),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["failure_reason"], "actual_power_out_of_range")

    def test_twelve_kw_uses_same_measurement_algorithm(self):
        result = calculate_heating_rate(
            temperature_series(rate=4.0, end=30.0),
            power_series(12.0, end=30.0),
            rated_power_kw=12,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["calculation_status"], STATUS_VALID)
        self.assertAlmostEqual(result["t_raw_c_per_second"], 4.0, places=8)

    def test_valid_extreme_low_rate_is_not_filtered(self):
        result = calculate_heating_rate(
            temperature_series(rate=0.4, end=270.0),
            power_series(15.0, end=270.0),
            rated_power_kw=15,
            sample_interval_seconds=0.5,
        )
        self.assertEqual(result["calculation_status"], STATUS_VALID)
        classification = classify_heating_rate(
            result["t_raw_c_per_second"],
            hardware_status="applicable",
            threshold_version={
                "status": "active",
                "version": "report_15kw_v1",
                "a_threshold_c_per_second": 4.77,
                "b_threshold_c_per_second": 3.83,
            },
        )
        self.assertEqual(classification["risk_status"], "b_candidate")

    def test_negative_rate_is_retained_as_highest_priority_candidate(self):
        classification = classify_heating_rate(
            -0.25,
            hardware_status="applicable",
            threshold_version={
                "status": "active",
                "version": "report_15kw_v1",
                "a_threshold_c_per_second": 4.77,
                "b_threshold_c_per_second": 3.83,
            },
        )
        self.assertEqual(classification["risk_status"], "b_candidate")


class RawC1LogParsingTest(unittest.TestCase):
    def test_fractional_timestamps_preserve_half_second_samples(self):
        text = "\n".join([
            "[2026-07-16_08:00:00.000] 48_50_50",
            "[2026-07-16_08:00:00.500] 50_52_52",
            "[2026-07-16_08:00:01.000] 52_54_54",
            "[2026-07-16_08:00:01.500] 54_56_56",
        ])
        result = parse_c1_raw_temperature_log(text)
        self.assertEqual(result["precision_status"], "valid")
        self.assertEqual(result["precision_source"], "fractional_timestamp")
        self.assertAlmostEqual(result["sample_interval_seconds"], 0.5)
        self.assertEqual(len(result["samples"]), 4)

    def test_repeated_second_labels_never_create_a_synthetic_timeline(self):
        lines = []
        for second in range(6):
            for within in range(2):
                lines.append(f"[2026-07-16_08:00:{second:02d}] 48_{50 + second * 4 + within * 2}_50")
        result = parse_c1_raw_temperature_log("\n".join(lines))
        self.assertEqual(result["precision_status"], "sample_precision_insufficient")
        self.assertEqual(result["precision_source"], "second_only_timestamp")
        self.assertIsNone(result["sample_interval_seconds"])
        self.assertEqual(result["samples"], [])

    def test_ambiguous_second_only_cadence_is_rejected(self):
        counts = [1, 2, 3, 1, 4, 2]
        lines = []
        for second, count in enumerate(counts):
            for within in range(count):
                lines.append(f"[2026-07-16_08:00:{second:02d}] 48_{50 + second + within}_50")
        result = parse_c1_raw_temperature_log("\n".join(lines))
        self.assertEqual(result["precision_status"], "sample_precision_insufficient")
        self.assertEqual(result["samples"], [])


class HeatingRateClassificationTest(unittest.TestCase):
    def setUp(self):
        self.threshold = {
            "status": "active",
            "version": "report_15kw_v1",
            "a_threshold_c_per_second": 4.77,
            "b_threshold_c_per_second": 3.83,
        }

    def test_draft_threshold_does_not_classify_as_normal(self):
        result = classify_heating_rate(
            5.2,
            hardware_status="applicable",
            threshold_version={**self.threshold, "status": "draft"},
        )
        self.assertEqual(result["risk_status"], "threshold_pending")

    def test_hardware_not_applicable_wins_over_threshold(self):
        result = classify_heating_rate(
            3.0,
            hardware_status="not_applicable",
            threshold_version=self.threshold,
        )
        self.assertEqual(result["risk_status"], "hardware_not_applicable")

    def test_unknown_hardware_stays_pending_instead_of_becoming_not_applicable(self):
        result = classify_heating_rate(
            3.0,
            hardware_status="pending_validation",
            threshold_version=self.threshold,
        )
        self.assertEqual(result["risk_status"], "hardware_pending_validation")

    def test_five_day_median_requires_three_valid_days(self):
        rows = [
            {"stat_date": "2026-07-15", "calculation_status": "valid", "t_raw_c_per_second": 5.2, "risk_status": "normal"},
            {"stat_date": "2026-07-14", "calculation_status": "valid", "t_raw_c_per_second": 3.7, "risk_status": "b_candidate"},
        ]
        self.assertEqual(
            rolling_five_day_summary(rows, threshold_version=self.threshold)["rolling_status"],
            "insufficient_evidence",
        )
        rows.append({
            "stat_date": "2026-07-13",
            "calculation_status": "valid",
            "t_raw_c_per_second": 4.1,
            "risk_status": "a_candidate",
        })
        summary = rolling_five_day_summary(rows, threshold_version=self.threshold)
        self.assertEqual(summary["median_t_raw_c_per_second"], 4.1)
        self.assertEqual(summary["rolling_status"], "a_candidate")
        self.assertEqual(summary["b_candidate_days"], 1)

    def test_five_day_window_means_five_valid_days_not_five_calendar_rows(self):
        rows = [{
            "stat_date": "2026-07-16",
            "calculation_status": "invalid",
            "t_raw_c_per_second": None,
            "risk_status": "no_valid_measurement",
        }]
        rows.extend({
            "stat_date": f"2026-07-{day:02d}",
            "calculation_status": "valid",
            "t_raw_c_per_second": float(day - 8),
            "risk_status": "normal",
        } for day in range(15, 9, -1))
        summary = rolling_five_day_summary(rows, threshold_version=self.threshold)
        self.assertEqual(summary["valid_days"], 5)
        self.assertEqual(summary["daily_rates"], [7.0, 6.0, 5.0, 4.0, 3.0])
        self.assertEqual(summary["median_t_raw_c_per_second"], 5.0)

    def test_first_invalid_job_is_retained_before_second_valid_job(self):
        jobs = [
            {"id": 1, "cook_start_time": "2026-07-16 08:00:00", "recipe_name": "first"},
            {"id": 2, "cook_start_time": "2026-07-16 09:00:00", "recipe_name": "second"},
        ]

        def evaluator(job):
            if job["id"] == 1:
                return {"calculation_status": "invalid", "failure_reason": "r_squared_below_threshold"}
            return {"calculation_status": "valid", "t_raw_c_per_second": 5.0}

        result = select_first_qualified_job(jobs, evaluator)
        self.assertEqual(result["selected_job"]["id"], 2)
        self.assertEqual(result["skipped_jobs"][0]["job_id"], 1)
        self.assertEqual(result["skipped_jobs"][0]["failure_reason"], "r_squared_below_threshold")

    def test_jobs_after_the_selected_one_remain_as_detail_evidence(self):
        jobs = [
            {"id": 1, "cook_start_time": "2026-07-16 08:00:00"},
            {"id": 2, "cook_start_time": "2026-07-16 09:00:00"},
            {"id": 3, "cook_start_time": "2026-07-16 10:00:00"},
        ]
        result = select_first_qualified_job(
            jobs,
            lambda job: {"calculation_status": "valid", "t_raw_c_per_second": 5.0},
        )
        self.assertEqual(result["selected_job"]["id"], 1)
        self.assertEqual([job["id"] for job in result["other_jobs"]], [2, 3])


if __name__ == "__main__":
    unittest.main()
