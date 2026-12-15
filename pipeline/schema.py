"""Notice when an upstream source changes shape, before the build trips over it.

    python -m pipeline.schema            # report
    python -m pipeline.schema --strict   # exit 1 if anything breaking changed

Both upstream sources move on their own schedule and neither announces anything.
DDP republishes `facilities-latest.parquet` in place; ICE publishes a new
workbook every few weeks and has already moved its header row and renamed its
columns between fiscal years. Today the pipeline learns about that the same way
either time - a `KeyError` several modules deep, in the middle of a refresh, with
nothing to say which upstream column went away or when. That is what this module
is for (DETCTR-36).

It draws a distinction the build cannot:

  **Required** columns are ones this pipeline actually reads. Losing one is
  breaking, and the build was going to fail anyway - the value here is failing
  early, by name, at the source, instead of deep inside `build.py`.

  **Present** columns are ones upstream ships that nothing here reads. Losing one
  breaks nothing today. But it is still evidence that upstream restructured
  something, and it is the kind of evidence that is otherwise invisible - which
  makes it worth a notice and not a failure.

  **Added** columns are the case the build can never detect, because nothing
  looks for a column that did not exist. A new column is usually the first
  visible sign of an upstream change, and often the useful half of it: DDP adding
  an inspection or capacity field is a feature waiting to be picked up, not a
  problem. Only this check will ever mention it.

So severity follows dependency, not novelty. `breaking` means the pipeline reads
that column and it is gone or unusable. `notice` means upstream changed something
we do not read - worth a look, never worth stopping for. That is the same
"report rather than fail" posture as `validate.py`, for the same reason: drift is
a prompt to look, and a check that cries wolf gets switched off.

**On dtypes.** Only kinds are compared - numeric, boolean, datetime, other - not
exact pandas dtypes. `int64` becoming `float64` because one row arrived null is
not an upstream schema change, and a contract that fires on it is noise. Numeric
becoming text is, and that one is caught.

**Keeping this honest.** The contract below was read off the real files on
2026-09-06 and every `REQUIRED` mark was checked against an actual reference in
`pipeline/`. It is a record of what upstream published on a date, so when it
disagrees with the data, that disagreement *is* the finding - resolve it by
deciding what upstream did, not by editing the contract until the check passes.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field

import pandas as pd

REQUIRED = "required"
PRESENT = "present"

BREAKING = "breaking"
NOTICE = "notice"

# Dtype kinds. Coarse on purpose - see the module docstring.
NUMERIC = "numeric"
BOOLEAN = "boolean"
DATETIME = "datetime"
OTHER = "other"


def dtype_kind(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return BOOLEAN
    if pd.api.types.is_numeric_dtype(series):
        return NUMERIC
    if pd.api.types.is_datetime64_any_dtype(series):
        return DATETIME
    return OTHER


@dataclass(frozen=True)
class Column:
    """One expected column.

    `pattern` exists for ICE, whose column names carry the fiscal year - `FY26
    ALOS` becomes `FY27 ALOS` in October and that is a rename, not a removal.
    `build.py` already reads it by scanning for `ALOS` in the name, so the
    contract has to match the same way or it would report a breaking change every
    October for a column that is still there.
    """

    name: str
    status: str = PRESENT
    kind: str = OTHER
    pattern: str | None = None

    def matches(self, column: str) -> bool:
        if self.pattern is not None:
            return re.search(self.pattern, str(column)) is not None
        return str(column) == self.name

    def find(self, columns) -> str | None:
        for column in columns:
            if self.matches(column):
                return column
        return None


@dataclass(frozen=True)
class SourceSchema:
    key: str
    label: str
    columns: tuple[Column, ...]

    def required(self) -> tuple[Column, ...]:
        return tuple(c for c in self.columns if c.status == REQUIRED)


@dataclass
class Finding:
    severity: str
    source: str
    message: str

    def __str__(self) -> str:
        mark = "BREAKING" if self.severity == BREAKING else "notice  "
        return f"{mark}  {self.source}: {self.message}"


@dataclass
class SchemaReport:
    source: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def breaking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == BREAKING]

    @property
    def ok(self) -> bool:
        return not self.findings

    def raise_if_breaking(self) -> None:
        """Fail at the source, naming the column, instead of deep in the build."""
        if not self.breaking:
            return
        detail = "; ".join(f.message for f in self.breaking)
        raise SchemaChanged(f"{self.source}: {detail}")


class SchemaChanged(RuntimeError):
    """An upstream column this pipeline depends on is gone or unusable."""


def check_schema(df: pd.DataFrame, schema: SourceSchema) -> SchemaReport:
    """Compare a loaded frame against its contract. Never mutates the frame."""
    report = SchemaReport(source=schema.label)
    actual = list(df.columns)
    claimed: set[str] = set()

    for column in schema.columns:
        found = column.find(actual)
        if found is None:
            severity = BREAKING if column.status == REQUIRED else NOTICE
            what = "required column" if column.status == REQUIRED else "column"
            report.findings.append(Finding(
                severity, schema.label,
                f"{what} {column.name!r} is gone from upstream",
            ))
            continue

        claimed.add(found)
        if found != column.name:
            # A pattern match under a different name: the FY rename. Worth saying
            # so the contract's literal name can be refreshed deliberately.
            report.findings.append(Finding(
                NOTICE, schema.label,
                f"column {column.name!r} now appears as {found!r}",
            ))

        actual_kind = dtype_kind(df[found])
        if actual_kind != column.kind:
            severity = BREAKING if column.status == REQUIRED else NOTICE
            report.findings.append(Finding(
                severity, schema.label,
                f"column {found!r} changed type: expected {column.kind}, got {actual_kind}",
            ))

    for column in actual:
        if column not in claimed:
            report.findings.append(Finding(
                NOTICE, schema.label,
                f"new column {column!r} appeared upstream ({dtype_kind(df[column])})",
            ))

    return report


# --- the contracts ----------------------------------------------------------
#
# Read off the real files on 2026-09-06:
#   facilities-latest.parquet        (DDP, 844 rows, 26 columns)
#   FY26_detentionStats07202026.xlsx (ICE, sheet 'Facilities FY26', 208 rows, 27 columns)
#
# Every REQUIRED mark below was checked against an actual reference in pipeline/,
# not assumed from the name. The unmarked ones are genuinely unread today: DDP's
# FIPS and statistical-area codes, and the `*_midnight_*` counterparts of the
# daily population figures, which this project deliberately does not use.

DDP_FACILITIES = SourceSchema(
    key="ddp_facilities",
    label="DDP facilities (facilities-latest.parquet)",
    columns=(
        Column("detention_facility_code", REQUIRED, OTHER),
        Column("name", REQUIRED, OTHER),
        Column("address", REQUIRED, OTHER),
        Column("city", REQUIRED, OTHER),
        Column("county", REQUIRED, OTHER),
        Column("county_fips_code", PRESENT, OTHER),
        Column("core_based_statistical_area", PRESENT, OTHER),
        Column("core_based_statistical_area_code", PRESENT, OTHER),
        Column("core_based_statistical_area_type", PRESENT, OTHER),
        Column("combined_statistical_area", PRESENT, OTHER),
        Column("combined_statistical_area_code", PRESENT, OTHER),
        Column("state", REQUIRED, OTHER),
        Column("state_fips_code", PRESENT, OTHER),
        Column("zip", REQUIRED, OTHER),
        Column("address_full", REQUIRED, OTHER),
        Column("latitude", REQUIRED, NUMERIC),
        Column("longitude", REQUIRED, NUMERIC),
        Column("field_office", REQUIRED, OTHER),
        Column("federal_court_district_of_confinement", REQUIRED, OTHER),
        Column("federal_court_circuit_of_confinement", REQUIRED, OTHER),
        Column("days_with_detentions_daily_last_year", REQUIRED, NUMERIC),
        Column("days_with_detentions_midnight_last_year", PRESENT, NUMERIC),
        Column("average_daily_population_last_year", REQUIRED, NUMERIC),
        Column("average_midnight_population_last_year", PRESENT, NUMERIC),
        Column("max_daily_population_last_year", REQUIRED, NUMERIC),
        Column("max_midnight_population_last_year", PRESENT, NUMERIC),
    ),
)

# `geometry` is not in the contract on purpose. The `-sf` variant carries it and
# `load_ddp_facilities` drops it before anything downstream sees it, so by the
# time a frame reaches this check it should not be there. If it ever is, the
# "new column" notice is the correct and useful thing to say.

ICE_FACILITIES = SourceSchema(
    key="ice_facilities",
    label="ICE detention statistics (Facilities sheet)",
    columns=(
        Column("Name", REQUIRED, OTHER),
        Column("Address", REQUIRED, OTHER),
        Column("City", REQUIRED, OTHER),
        Column("State", REQUIRED, OTHER),
        # Zip arrives as int64 in FY26 and as text in earlier workbooks. It is
        # normalised downstream, so the kind is not pinned to numeric - doing so
        # would fire on a workbook that is perfectly usable.
        Column("Zip", REQUIRED, NUMERIC),
        Column("AOR", PRESENT, OTHER),
        Column("Type Detailed", REQUIRED, OTHER),
        Column("Male/Female", REQUIRED, OTHER),
        # The fiscal year is in the name. build.py:163 finds it by scanning for
        # 'ALOS', so the contract matches the same way rather than pinning FY26
        # and reporting a break every October.
        Column("FY26 ALOS", REQUIRED, NUMERIC, pattern=r"\bALOS\b"),
        Column("Level A", REQUIRED, NUMERIC),
        Column("Level B", REQUIRED, NUMERIC),
        Column("Level C", REQUIRED, NUMERIC),
        Column("Level D", REQUIRED, NUMERIC),
        Column("Male Crim", REQUIRED, NUMERIC),
        Column("Male Non-Crim", REQUIRED, NUMERIC),
        Column("Female Crim", REQUIRED, NUMERIC),
        Column("Female Non-Crim", REQUIRED, NUMERIC),
        Column("ICE Threat Level 1", PRESENT, NUMERIC),
        Column("ICE Threat Level 2", PRESENT, NUMERIC),
        Column("ICE Threat Level 3", PRESENT, NUMERIC),
        Column("No ICE Threat Level", PRESENT, NUMERIC),
        Column("Mandatory", REQUIRED, NUMERIC),
        Column("Guaranteed Minimum", REQUIRED, NUMERIC),
        Column("Last Inspection Type", REQUIRED, OTHER),
        Column("Last Inspection End Date", REQUIRED, OTHER),
        Column("Last Inspection Standard", REQUIRED, OTHER),
        Column("Last Final Rating", REQUIRED, OTHER),
    ),
)

SCHEMAS = {schema.key: schema for schema in (DDP_FACILITIES, ICE_FACILITIES)}


def check_all() -> list[SchemaReport]:
    """Load both sources and check each. Import-local to avoid a cycle."""
    from .sources import load_ddp_facilities, load_ice_facilities

    reports = []
    for loader, schema in ((load_ddp_facilities, DDP_FACILITIES),
                           (load_ice_facilities, ICE_FACILITIES)):
        df, _ = loader(check=False)
        reports.append(check_schema(df, schema))
    return reports


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict", action="store_true",
        help="Exit 1 when a column this pipeline depends on has changed. "
             "Notices never affect the exit code.",
    )
    args = parser.parse_args()

    reports = check_all()
    breaking = 0
    for report in reports:
        if report.ok:
            print(f"ok        {report.source}: schema unchanged")
            continue
        for finding in report.findings:
            print(finding)
        breaking += len(report.breaking)

    if breaking:
        print(f"\n{breaking} breaking change(s). The build will fail on these; "
              f"decide what upstream did before editing the contract.")
        return 1 if args.strict else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
