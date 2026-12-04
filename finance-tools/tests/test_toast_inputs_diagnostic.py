"""Unit tests for toast.inputs_diagnostic — presence-only inputs/ walker."""
from datetime import date
from pathlib import Path

import pytest

from toast.inputs_diagnostic import (
    InputsDiagnostic,
    PayoutOverviewFile,
    describe_inputs_state,
    format_diagnostic,
)


def _touch(dir_: Path, name: str) -> None:
    (dir_ / name).write_text("")


class TestDescribeInputsState:
    def test_empty_directory(self, tmp_path):
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.salessummary_present_count == 0
        assert diag.salessummary_expected_count == 30
        assert diag.salessummary_missing_count == 30
        assert diag.payout_overview_files == []
        assert diag.payout_overview_count == 0
        assert diag.unrecognized_toastshaped == []

    def test_missing_directory(self, tmp_path):
        diag = describe_inputs_state(tmp_path / "nope", date(2026, 6, 1), date(2026, 6, 30))
        assert diag.salessummary_present_count == 0
        assert diag.salessummary_expected_count == 30
        assert diag.payout_overview_count == 0

    def test_full_month_covered(self, tmp_path):
        for day in range(1, 31):
            _touch(tmp_path, f"SalesSummary_2026-06-{day:02d}_2026-06-{day:02d}.zip")
        _touch(tmp_path, "PayoutOverviewByPayout_2026-06-01_2026-06-30.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.salessummary_present_count == 30
        assert diag.salessummary_expected_count == 30
        assert diag.salessummary_missing_count == 0
        assert diag.payout_overview_count == 1
        assert diag.payout_overview_files[0].in_range is True
        assert diag.unrecognized_toastshaped == []

    def test_partial_coverage(self, tmp_path):
        for day in range(1, 31):
            if day == 6:
                continue
            _touch(tmp_path, f"SalesSummary_2026-06-{day:02d}_2026-06-{day:02d}.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.salessummary_present_count == 29
        assert diag.salessummary_missing_count == 1

    def test_salessummary_outside_range_not_counted(self, tmp_path):
        _touch(tmp_path, "SalesSummary_2026-06-15_2026-06-15.zip")
        _touch(tmp_path, "SalesSummary_2026-07-01_2026-07-01.zip")
        _touch(tmp_path, "SalesSummary_2025-12-01_2025-12-01.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.salessummary_present_count == 1
        assert diag.salessummary_missing_count == 29


class TestPayoutOverviewListing:
    def test_csv_file_gets_none_range_annotation(self, tmp_path):
        _touch(tmp_path, "Payout overview.csv")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert len(diag.payout_overview_files) == 1
        assert diag.payout_overview_files[0].name == "Payout overview.csv"
        assert diag.payout_overview_files[0].in_range is None

    def test_multiple_csv_files_all_no_range(self, tmp_path):
        _touch(tmp_path, "Payout overview.csv")
        _touch(tmp_path, "Payout overview - april.csv")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.payout_overview_count == 2
        assert all(f.in_range is None for f in diag.payout_overview_files)

    def test_bypayout_zip_in_range_annotated(self, tmp_path):
        _touch(tmp_path, "PayoutOverviewByPayout_2026-06-01_2026-06-30.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 3))
        assert diag.payout_overview_files[0].in_range is True

    def test_bypayout_zip_out_of_range_annotated(self, tmp_path):
        _touch(tmp_path, "PayoutOverviewByPayout_2025-12-01_2025-12-31.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.payout_overview_files[0].in_range is False

    def test_bypayout_zip_partial_overlap_is_in_range(self, tmp_path):
        # zip covers June 15 – July 15; target is June 1 – June 30 → overlap.
        _touch(tmp_path, "PayoutOverviewByPayout_2026-06-15_2026-07-15.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.payout_overview_files[0].in_range is True

    def test_bypayout_zip_exact_boundary_touch_is_in_range(self, tmp_path):
        # zip ends on target start date → still overlaps (inclusive).
        _touch(tmp_path, "PayoutOverviewByPayout_2026-05-01_2026-06-01.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.payout_overview_files[0].in_range is True

    def test_three_file_mix(self, tmp_path):
        _touch(tmp_path, "Payout overview.csv")
        _touch(tmp_path, "PayoutOverviewByPayout_2025-12-01_2025-12-31.zip")
        _touch(tmp_path, "PayoutOverviewByPayout_2026-06-01_2026-06-30.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 3))
        assert diag.payout_overview_count == 3
        by_name = {f.name: f.in_range for f in diag.payout_overview_files}
        assert by_name["Payout overview.csv"] is None
        assert by_name["PayoutOverviewByPayout_2025-12-01_2025-12-31.zip"] is False
        assert by_name["PayoutOverviewByPayout_2026-06-01_2026-06-30.zip"] is True

    def test_bypayout_zip_with_invalid_dates_is_unrecognized(self, tmp_path):
        # Regex matches but dates unparseable — treat as unrecognized.
        _touch(tmp_path, "PayoutOverviewByPayout_9999-99-99_2026-06-30.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.payout_overview_count == 0
        assert "PayoutOverviewByPayout_9999-99-99_2026-06-30.zip" in diag.unrecognized_toastshaped


class TestUnrecognizedListing:
    def test_salesdaybreakdown_flagged(self, tmp_path):
        _touch(tmp_path, "PayoutOverviewSalesDayBreakdown_2026-06-01_2026-06-30.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.payout_overview_count == 0
        assert diag.unrecognized_toastshaped == [
            "PayoutOverviewSalesDayBreakdown_2026-06-01_2026-06-30.zip",
        ]

    def test_salessummary_misshapen(self, tmp_path):
        _touch(tmp_path, "SalesSummary_bogus.zip")
        _touch(tmp_path, "SalesSummary_2026-06-15.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.salessummary_present_count == 0
        assert sorted(diag.unrecognized_toastshaped) == [
            "SalesSummary_2026-06-15.zip",
            "SalesSummary_bogus.zip",
        ]

    def test_unrelated_files_ignored(self, tmp_path):
        _touch(tmp_path, "README.md")
        _touch(tmp_path, ".mercury_cache.json")
        _touch(tmp_path, "notes.txt")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert diag.unrecognized_toastshaped == []

    def test_case_insensitive_toastprefix_match(self, tmp_path):
        _touch(tmp_path, "payoutoverviewweird.zip")
        _touch(tmp_path, "SALESSUMMARY_bad.zip")
        diag = describe_inputs_state(tmp_path, date(2026, 6, 1), date(2026, 6, 30))
        assert sorted(diag.unrecognized_toastshaped) == [
            "SALESSUMMARY_bad.zip",
            "payoutoverviewweird.zip",
        ]


class TestFormatDiagnostic:
    def test_zero_files_uses_zero_line(self):
        diag = InputsDiagnostic(
            salessummary_present_count=0,
            salessummary_expected_count=30,
            payout_overview_files=[],
        )
        out = format_diagnostic(diag, date(2026, 6, 1), date(2026, 6, 30))
        assert "0/30" in out
        assert "missing 30 files" in out
        assert "Payout overview: 0 files" in out
        assert "Unrecognized" not in out

    def test_missing_one_file_is_singular(self):
        diag = InputsDiagnostic(
            salessummary_present_count=29,
            salessummary_expected_count=30,
            payout_overview_files=[PayoutOverviewFile(name="Payout overview.csv", in_range=None)],
        )
        out = format_diagnostic(diag, date(2026, 6, 1), date(2026, 6, 30))
        assert "missing 1 file)" in out  # singular

    def test_listing_shows_filenames(self):
        diag = InputsDiagnostic(
            salessummary_present_count=3,
            salessummary_expected_count=3,
            payout_overview_files=[
                PayoutOverviewFile(name="Payout overview.csv", in_range=None),
                PayoutOverviewFile(
                    name="PayoutOverviewByPayout_2025-12-01_2025-12-31.zip",
                    in_range=False,
                ),
                PayoutOverviewFile(
                    name="PayoutOverviewByPayout_2026-06-01_2026-06-30.zip",
                    in_range=True,
                ),
            ],
        )
        out = format_diagnostic(diag, date(2026, 6, 1), date(2026, 6, 3))
        assert "Payout overview files (3):" in out
        assert "- Payout overview.csv" in out
        assert "- PayoutOverviewByPayout_2025-12-01_2025-12-31.zip (out of target range)" in out
        assert "- PayoutOverviewByPayout_2026-06-01_2026-06-30.zip (in target range)" in out

    def test_csv_receives_no_range_annotation(self):
        diag = InputsDiagnostic(
            salessummary_present_count=0,
            salessummary_expected_count=1,
            payout_overview_files=[PayoutOverviewFile(name="Payout overview.csv", in_range=None)],
        )
        out = format_diagnostic(diag, date(2026, 6, 1), date(2026, 6, 1))
        # No "(in target range)" or "(out of target range)" annotation on the CSV.
        line = next(ln for ln in out.splitlines() if "Payout overview.csv" in ln)
        assert "target range" not in line

    def test_includes_unrecognized_list(self):
        diag = InputsDiagnostic(
            salessummary_present_count=0,
            salessummary_expected_count=30,
            payout_overview_files=[],
            unrecognized_toastshaped=["PayoutOverviewSalesDayBreakdown_2026-06-01_2026-06-30.zip"],
        )
        out = format_diagnostic(diag, date(2026, 6, 1), date(2026, 6, 30))
        assert "Unrecognized (not parsed):" in out
        assert "PayoutOverviewSalesDayBreakdown_2026-06-01_2026-06-30.zip" in out


class TestSingleDayRange:
    def test_expected_count_one(self, tmp_path):
        diag = describe_inputs_state(tmp_path, date(2026, 3, 2), date(2026, 3, 2))
        assert diag.salessummary_expected_count == 1

    def test_expected_count_never_negative(self, tmp_path):
        diag = describe_inputs_state(tmp_path, date(2026, 3, 5), date(2026, 3, 2))
        assert diag.salessummary_expected_count == 0
