"""Roll the individual-level stays file up to a monthly per-facility time series.

    python -m pipeline.timeseries

Same input as `aggregate.py` — 1.09M rows, one per detention stay — and the same
integrity rules: no row from this file ever reaches the client (CLAUDE.md rule 3), and
any month/facility cell below the suppression threshold leaves as `{"suppressed": true}`
rather than a count.

What `aggregate.py` does not give you is *change over time*: it collapses a 12-month
window into one number per facility. This module keeps the month axis, which is what a
population-over-time chart and a map time slider both need.

Two measures per facility-month, deliberately kept apart:

**`book_ins` — flow.** People booked in during that month. Same quantity `aggregate.py`
reports, sliced monthly. A facility with a three-day average stay churns thousands of
people through a handful of beds, so this number is not a population.

**`population_month_end` — stock.** People held on the last instant of that month
(booked in at or before it, not yet booked out). This *is* a population, and it is the
series a time slider should drive. It is a month-end snapshot rather than an average
daily population, so it is not directly comparable to the `adp` fields on the facility
registry, which are trailing-year averages from a different release.

## Why the series starts where it does

The stays file is not a complete census of all time. Its earliest book-out is
2022-10-01, i.e. it holds stays that ended on or after the start of FY2023 (plus those
still open). That censoring is harmless for any month-end strictly after the floor — a
stay overlapping 2022-11-30 must by definition end after 2022-10-01, so it is present —
but it silently truncates months at or before it. The series therefore starts at the
first month that begins after the book-out floor, and the last partial month at the data
cutoff is dropped, because a month observed for nine days is not a data point.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

RAW = Path(__file__).parent / "data" / "raw"
OUT = Path(__file__).parent / "data" / "interim"

SUPPRESSION_THRESHOLD = 5

# Same attribution choice as aggregate.py: the facility where the person spent the most
# time is the most defensible one when a stay spans several.
BASIS_COLUMN = {
    "longest": "detention_facility_code_longest",
    "first": "detention_facility_code_first",
    "last": "detention_facility_code_last",
}

COLUMNS = [
    "detention_facility_code_first",
    "detention_facility_code_longest",
    "detention_facility_code_last",
    "stay_book_in_date_time",
    "stay_book_out_date_time",
]


def _suppress(count: int) -> dict | int:
    """Counts below the threshold never leave the pipeline as exact numbers."""
    if 0 < count < SUPPRESSION_THRESHOLD:
        return {"suppressed": True, "lt": SUPPRESSION_THRESHOLD}
    return int(count)


def load_stays(path: Path | None = None) -> tuple[pd.DataFrame, dict]:
    """Read only the five columns this rollup needs."""
    path = path or (RAW / "detention-stays-latest.parquet")
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. It is a 110 MB Git LFS download; see CLAUDE.md."
        )
    df = pq.read_table(path, columns=COLUMNS).to_pandas()
    return prepare(df)


def prepare(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Normalise timestamps and derive the publishable month range."""
    df = df.copy()
    df["book_in"] = pd.to_datetime(df["stay_book_in_date_time"], utc=True, errors="coerce")
    df["book_out"] = pd.to_datetime(df["stay_book_out_date_time"], utc=True, errors="coerce")
    df = df[df["book_in"].notna()]

    cutoff = df["book_in"].max()
    book_out_floor = df["book_out"].min()

    # First month that begins strictly after the censoring floor, and last month that
    # ended on or before the cutoff. Both are month periods, not timestamps.
    first_month = (pd.Period(book_out_floor, freq="M") + 1) if pd.notna(book_out_floor) else None
    last_month = pd.Period(cutoff, freq="M") - 1 if pd.notna(cutoff) else None

    meta = {
        "source": "Deportation Data Project — ICE detention stays (individual-level)",
        "rows_total": int(len(df)),
        "data_cutoff": cutoff.date().isoformat() if pd.notna(cutoff) else None,
        "book_out_floor": book_out_floor.date().isoformat() if pd.notna(book_out_floor) else None,
        "first_month": str(first_month) if first_month is not None else None,
        "last_month": str(last_month) if last_month is not None else None,
        "measures": {
            "book_ins": {
                "measure": "flow",
                "note": (
                    "People booked in during the month. Not a population: a facility "
                    "with a short average stay churns many people through few beds."
                ),
            },
            "population_month_end": {
                "measure": "stock",
                "note": (
                    "People held at the last instant of the month. A month-end "
                    "snapshot, not an average daily population, so it is not "
                    "comparable to the trailing-year adp on the facility registry."
                ),
            },
        },
        "attribution_basis": "longest",
        "attribution_note": (
            "A stay spanning several facilities is attributed to the one where the "
            "person spent the most time."
        ),
        "censoring_note": (
            "The stays file holds stays that ended on or after its book-out floor, so "
            "months at or before that floor would undercount. The series starts after "
            "it, and the partial month at the data cutoff is dropped."
        ),
        "suppression_threshold": SUPPRESSION_THRESHOLD,
    }
    return df, meta


def _months(meta: dict) -> list[pd.Period]:
    if not meta["first_month"] or not meta["last_month"]:
        return []
    first = pd.Period(meta["first_month"], freq="M")
    last = pd.Period(meta["last_month"], freq="M")
    if last < first:
        return []
    return list(pd.period_range(first, last, freq="M"))


def build(df: pd.DataFrame, meta: dict, basis: str = "longest") -> dict:
    """Monthly book-ins and month-end population per facility."""
    months = _months(meta)
    if not months:
        return {}

    code_col = BASIS_COLUMN[basis]
    work = df[df[code_col].notna() & (df[code_col].astype(str) != "")].copy()
    work["code"] = work[code_col].astype(str)
    # to_period() would drop the timezone with a warning; book_in is already UTC, so
    # strip it explicitly and keep the month label unambiguous.
    work["book_in_month"] = work["book_in"].dt.tz_convert("UTC").dt.tz_localize(None).dt.to_period("M")

    month_ends = {m: m.to_timestamp(how="end").tz_localize("UTC") for m in months}

    # Flow: one groupby over the whole frame rather than per month.
    flow = (
        work[work["book_in_month"].isin(months)]
        .groupby(["code", "book_in_month"])
        .size()
    )

    # Stock: a stay is present at a month end if it began at or before it and had not
    # ended. An open stay (no book-out) counts for every month end after its book-in.
    stock: dict[tuple[str, pd.Period], int] = {}
    for month, end in month_ends.items():
        held = work[
            (work["book_in"] <= end)
            & (work["book_out"].isna() | (work["book_out"] > end))
        ]
        for code, count in held.groupby("code").size().items():
            stock[(code, month)] = int(count)

    codes = sorted(set(work["code"]))
    month_labels = [str(m) for m in months]
    out: dict[str, dict] = {}
    for code in codes:
        book_ins = [int(flow.get((code, m), 0)) for m in months]
        population = [stock.get((code, m), 0) for m in months]
        if not any(book_ins) and not any(population):
            continue
        out[code] = {
            "months": month_labels,
            "book_ins": [_suppress(v) for v in book_ins],
            "population_month_end": [_suppress(v) for v in population],
        }
    return out


def validate(series: dict, meta: dict) -> None:
    """Fail the build rather than publish a series that breaks its own contract."""
    expected = len(_months(meta))
    for code, entry in series.items():
        for field in ("months", "book_ins", "population_month_end"):
            if len(entry[field]) != expected:
                raise SystemExit(
                    f"{code}.{field} has {len(entry[field])} points, expected {expected}"
                )
        for field in ("book_ins", "population_month_end"):
            for value in entry[field]:
                if isinstance(value, dict):
                    continue
                if value < 0:
                    raise SystemExit(f"negative {field} at {code}: {value}")
                if 0 < value < SUPPRESSION_THRESHOLD:
                    raise SystemExit(
                        f"unsuppressed small cell at {code}.{field}: {value}"
                    )


def main() -> int:
    df, meta = load_stays()
    print(f"stays          : {meta['rows_total']:,} rows")
    print(f"data cutoff    : {meta['data_cutoff']}")
    print(f"book-out floor : {meta['book_out_floor']}")
    print(f"months         : {meta['first_month']} -> {meta['last_month']}")

    series = build(df, meta)
    validate(series, meta)

    print(f"facilities     : {len(series)} with a non-empty series")

    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "facility_timeseries.json"
    path.write_text(json.dumps({"metadata": meta, "facilities": series}))
    print(
        f"wrote          : {path} ({path.stat().st_size / 1024:.0f} KB)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
