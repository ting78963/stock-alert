import contextlib
import io
import math
import os
import sys
import types
import unittest
from datetime import datetime
from unittest.mock import patch

from research import snowyowl_chip_probe_v1 as probe
from research.snowyowl_chip_probe_v1 import inspect_matrix


class FakeSeries:
    def __init__(self, values, index=None, labels=None):
        self.values = list(values)
        self.index = list(index or range(len(self.values)))
        self.labels = list(labels or range(len(self.values)))

    def count(self):
        return sum(_valid(value) for value in self.values)

    def last_valid_index(self):
        for idx, value in reversed(list(zip(self.index, self.values))):
            if _valid(value):
                return idx
        return None

    def __getitem__(self, key):
        return self.values[self.labels.index(key)]

    def __gt__(self, value):
        return FakeSeries([int(v > value) for v in self.values])

    def sum(self):
        return sum(self.values)


class FakeILoc:
    def __init__(self, frame):
        self.frame = frame

    def __getitem__(self, index):
        return FakeSeries(self.frame.rows[index], labels=self.frame.columns)


class FakeFrame:
    def __init__(self, index, columns, rows):
        self.index = list(index)
        self.columns = list(columns)
        self.rows = [list(row) for row in rows]
        self.shape = (len(index), len(columns))
        self.iloc = FakeILoc(self)

    def count(self, axis=0):
        if axis == 0:
            vals = [sum(_valid(row[col]) for row in self.rows)
                    for col in range(len(self.columns))]
            return FakeSeries(vals, labels=self.columns)
        return FakeSeries([sum(_valid(value) for value in row) for row in self.rows])

    def __getitem__(self, column):
        position = self.columns.index(column)
        return FakeSeries([row[position] for row in self.rows], index=self.index)


def _valid(value):
    try:
        return value is not None and math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


class ChipProbeMatrixTests(unittest.TestCase):
    def test_reports_full_market_coverage_and_exact_benchmark_date(self):
        matrix = FakeFrame(
            ["2026-12-03", "2026-12-04"],
            ["2330", "2317", "9999"],
            [[-6.0, 2.0, None], [-7.75, None, 1.5]],
        )
        result = inspect_matrix(matrix, -7.75)
        self.assertEqual(result["shape"], (2, 3))
        self.assertEqual(result["history_start"], "2026-12-03")
        self.assertEqual(result["history_end"], "2026-12-04")
        self.assertEqual(result["covered_stock_columns"], 3)
        self.assertEqual(result["latest_date_valid_stocks"], 2)
        self.assertEqual(result["target_status"], "OK")
        self.assertEqual(result["actual_value"], -7.75)
        self.assertTrue(result["matches_within_0_01"])

    def test_datetime_index_is_normalized_to_date_without_time(self):
        matrix = FakeFrame([datetime(2026, 12, 4)], ["2330"], [[3.75]])
        result = inspect_matrix(matrix, 3.75)
        self.assertEqual(result["history_end"], "2026-12-04")
        self.assertEqual(result["target_status"], "OK")

    def test_never_substitutes_latest_day_for_missing_2026_12_04(self):
        matrix = FakeFrame(["2026-12-03"], ["2330"], [[-7.75]])
        result = inspect_matrix(matrix, -7.75)
        self.assertEqual(result["history_end"], "2026-12-03")
        self.assertEqual(result["target_status"], "TARGET_DATE_NOT_AVAILABLE")
        self.assertIsNone(result["actual_value"])
        self.assertIsNone(result["matches_within_0_01"])

    def test_duplicate_target_date_is_reported_ambiguous(self):
        matrix = FakeFrame(["2026-12-04", "2026-12-04"], ["2330"], [[1.0], [2.0]])
        result = inspect_matrix(matrix, 1.0)
        self.assertEqual(result["target_status"], "TARGET_DATE_DUPLICATE_AMBIGUOUS")
        self.assertIsNone(result["actual_value"])

    def test_symbol_missing_is_not_misreported_as_zero(self):
        matrix = FakeFrame(["2026-12-04"], ["2317"], [[3.0]])
        result = inspect_matrix(matrix, 0.0)
        self.assertEqual(result["target_status"], "SYMBOL_COLUMN_MISSING")
        self.assertIsNone(result["actual_value"])

    def test_empty_matrix_is_explicit(self):
        result = inspect_matrix(FakeFrame([], ["2330"], []), -7.75)
        self.assertEqual(result["status"], "EMPTY_OR_INVALID_MATRIX")

    def test_matrix_failure_marks_overall_fail_without_leaking_error_or_fetching_next(self):
        class FailingMSMP:
            def __init__(self):
                self.calls = []

            def get(self, table, field):
                self.calls.append((table, field))
                raise RuntimeError("private-account private-password token-value")

        msmp = FailingMSMP()
        fake_api = types.SimpleNamespace(MSMP=msmp)
        fake_snowyowl = types.ModuleType("snowyowl")
        fake_snowyowl.__file__ = probe.__file__
        output = io.StringIO()
        env = {
            "SNOWYOWL_ACCOUNT": "private-account",
            "SNOWYOWL_PASSWORD": "private-password",
        }
        with patch.dict(os.environ, env, clear=False), \
             patch.object(probe.importlib.metadata, "version", return_value="1.0.4"), \
             patch.dict(sys.modules, {"snowyowl": fake_snowyowl}), \
             patch.object(probe, "_login", return_value=(fake_api, probe.Path(probe.__file__).parent)), \
             contextlib.redirect_stdout(output):
            status = probe.run_probe()

        rendered = output.getvalue()
        self.assertEqual(status, 1)
        self.assertEqual(msmp.calls, [(probe.TABLE, probe.FIELDS[0][0])])
        self.assertIn("STAGE=MSMP_1D STATUS=FAIL ERROR_TYPE=RuntimeError", rendered)
        self.assertIn("OVERALL_STATUS=FAIL", rendered)
        self.assertNotIn("private-account", rendered)
        self.assertNotIn("private-password", rendered)
        self.assertNotIn("token-value", rendered)


if __name__ == "__main__":
    unittest.main()
