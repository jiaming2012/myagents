"""Filesystem-only diagnostic for what's in inputs/ when apply finds zero deposits.

Called by cli.py on the empty-range path to give the operator a specific
count of what's staged vs. what's expected. Never opens a file — presence
and filename patterns only. For `PayoutOverviewByPayout_<from>_<to>.zip`
filenames, the date range is parsed FROM THE FILENAME to annotate whether
the file overlaps the target range.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


_SALESSUMMARY_RE = re.compile(r"^SalesSummary_(\d{4}-\d{2}-\d{2})_\1\.zip$")
_PAYOUT_OVERVIEW_CSV_RE = re.compile(r"^Payout overview.*\.csv$")
_PAYOUT_OVERVIEW_ZIP_RE = re.compile(
    r"^PayoutOverviewByPayout_(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.zip$"
)


@dataclass
class PayoutOverviewFile:
    name: str
    # True/False when a ByPayout zip's filename range overlaps target;
    # None for `Payout overview*.csv` (no date info in the filename).
    in_range: bool | None


@dataclass
class InputsDiagnostic:
    salessummary_present_count: int
    salessummary_expected_count: int
    payout_overview_files: list[PayoutOverviewFile] = field(default_factory=list)
    unrecognized_toastshaped: list[str] = field(default_factory=list)

    @property
    def salessummary_missing_count(self) -> int:
        return max(self.salessummary_expected_count - self.salessummary_present_count, 0)

    @property
    def payout_overview_count(self) -> int:
        return len(self.payout_overview_files)


def describe_inputs_state(
    inputs_dir: Path, from_date: date, to_date: date
) -> InputsDiagnostic:
    """Walk inputs_dir once, categorize each filename by pattern.

    Presence only — never opens a file. Missing directory returns zero
    counts (not an error; the empty-deposits path already told the
    operator what to fix).
    """
    expected = max((to_date - from_date).days + 1, 0)

    if not inputs_dir.exists() or not inputs_dir.is_dir():
        return InputsDiagnostic(
            salessummary_present_count=0,
            salessummary_expected_count=expected,
            payout_overview_files=[],
            unrecognized_toastshaped=[],
        )

    ss_present = 0
    po_files: list[PayoutOverviewFile] = []
    unrecognized: list[str] = []

    for entry in sorted(inputs_dir.iterdir()):
        if not entry.is_file():
            continue
        name = entry.name

        ss_match = _SALESSUMMARY_RE.match(name)
        if ss_match:
            try:
                d = date.fromisoformat(ss_match.group(1))
            except ValueError:
                continue
            if from_date <= d <= to_date:
                ss_present += 1
            continue

        if _PAYOUT_OVERVIEW_CSV_RE.match(name):
            po_files.append(PayoutOverviewFile(name=name, in_range=None))
            continue

        zip_match = _PAYOUT_OVERVIEW_ZIP_RE.match(name)
        if zip_match:
            try:
                zip_from = date.fromisoformat(zip_match.group(1))
                zip_to = date.fromisoformat(zip_match.group(2))
            except ValueError:
                # Regex matched but dates unparseable — treat as unrecognized.
                unrecognized.append(name)
                continue
            overlaps = zip_from <= to_date and zip_to >= from_date
            po_files.append(PayoutOverviewFile(name=name, in_range=overlaps))
            continue

        # Anything else that LOOKS Toast-shaped but didn't match: surface it.
        lower = name.lower()
        if lower.startswith("payoutoverview") or lower.startswith("salessummary"):
            unrecognized.append(name)

    return InputsDiagnostic(
        salessummary_present_count=ss_present,
        salessummary_expected_count=expected,
        payout_overview_files=po_files,
        unrecognized_toastshaped=unrecognized,
    )


def format_diagnostic(diag: InputsDiagnostic, from_date: date, to_date: date) -> str:
    """Render the diagnostic as an operator-facing block."""
    lines = [
        f"inputs/ diagnostic for {from_date} .. {to_date}:",
        f"  SalesSummary_*.zip in range: {diag.salessummary_present_count}/"
        f"{diag.salessummary_expected_count} "
        f"(missing {diag.salessummary_missing_count} file"
        f"{'' if diag.salessummary_missing_count == 1 else 's'})",
    ]
    if diag.payout_overview_files:
        lines.append(f"  Payout overview files ({diag.payout_overview_count}):")
        for f in diag.payout_overview_files:
            if f.in_range is None:
                lines.append(f"    - {f.name}")
            elif f.in_range:
                lines.append(f"    - {f.name} (in target range)")
            else:
                lines.append(f"    - {f.name} (out of target range)")
    else:
        lines.append("  Payout overview: 0 files")
    if diag.unrecognized_toastshaped:
        lines.append("  Unrecognized (not parsed):")
        for name in diag.unrecognized_toastshaped:
            lines.append(f"    - {name}")
    return "\n".join(lines)
