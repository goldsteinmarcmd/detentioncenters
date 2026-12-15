"""Tests for upstream schema-change detection (DETCTR-36).

What these pin is the *distinction* the module exists to make. Detecting that
columns differ is trivial; deciding which differences should stop a refresh and
which should merely be mentioned is the whole design, and getting it wrong in
either direction destroys the check. Too eager and it fires every October when
ICE renames `FY26 ALOS`, and gets switched off. Too quiet and it stays silent on
exactly the change it was built to catch.

The contracts themselves are checked against the real published files by
`test_the_contracts_match_what_upstream_actually_publishes`, which is what stops
this becoming a test of a fixture rather than of the data.
"""

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.schema import (
    BREAKING,
    DDP_FACILITIES,
    ICE_FACILITIES,
    NOTICE,
    NUMERIC,
    OTHER,
    PRESENT,
    REQUIRED,
    Column,
    SchemaChanged,
    SourceSchema,
    check_schema,
    dtype_kind,
)

SCHEMA = SourceSchema(
    key="test",
    label="Test source",
    columns=(
        Column("code", REQUIRED, OTHER),
        Column("population", REQUIRED, NUMERIC),
        Column("unused_note", PRESENT, OTHER),
    ),
)


def frame(**columns):
    return pd.DataFrame(columns)


def conforming():
    return frame(code=["A"], population=[10.0], unused_note=["x"])


def severities(report):
    return sorted({f.severity for f in report.findings})


def messages(report):
    return " | ".join(f.message for f in report.findings)


# --- the baseline -----------------------------------------------------------

def test_an_unchanged_source_produces_nothing_at_all():
    """A check that talks when nothing happened gets ignored when something does."""
    report = check_schema(conforming(), SCHEMA)
    assert report.ok
    assert report.findings == []


# --- breaking: a column we actually read ------------------------------------

def test_losing_a_required_column_is_breaking():
    report = check_schema(frame(code=["A"], unused_note=["x"]), SCHEMA)
    assert report.breaking
    assert "'population' is gone from upstream" in messages(report)


def test_a_required_column_turning_into_text_is_breaking():
    """The column is still there, which is exactly why the build would not notice
    until the arithmetic downstream produced something absurd."""
    report = check_schema(
        frame(code=["A"], population=["ten"], unused_note=["x"]), SCHEMA)
    assert report.breaking
    assert "expected numeric, got other" in messages(report)


def test_the_loader_refuses_and_names_the_column():
    """The point of the whole exercise: fail at the source saying which upstream
    column went away, not with a KeyError several modules into the build."""
    report = check_schema(frame(code=["A"]), SCHEMA)
    with pytest.raises(SchemaChanged, match="population"):
        report.raise_if_breaking()


def test_a_conforming_frame_raises_nothing():
    check_schema(conforming(), SCHEMA).raise_if_breaking()


# --- notice: upstream moved, but not under us -------------------------------

def test_a_new_column_is_a_notice_and_never_breaking():
    """The case the build structurally cannot detect - nothing looks for a column
    that did not exist - and often the useful half of an upstream change."""
    df = conforming()
    df["inspection_rating"] = ["good"]
    report = check_schema(df, SCHEMA)
    assert severities(report) == [NOTICE]
    assert "new column 'inspection_rating' appeared" in messages(report)


def test_losing_a_column_nothing_reads_is_a_notice_not_a_failure():
    """Breaks nothing today, but it is evidence upstream restructured something,
    and it is otherwise completely invisible."""
    report = check_schema(frame(code=["A"], population=[10.0]), SCHEMA)
    assert severities(report) == [NOTICE]
    assert not report.breaking
    report.raise_if_breaking()


def test_a_type_change_on_an_unread_column_does_not_stop_a_refresh():
    report = check_schema(
        frame(code=["A"], population=[10.0], unused_note=[1]), SCHEMA)
    assert not report.breaking


# --- the noise cases that would get the check switched off ------------------

def test_int_becoming_float_is_not_a_schema_change():
    """One null row is enough to do this to a pandas column. A contract that
    fires on it is noise, and noise is how a check gets ignored."""
    assert check_schema(
        frame(code=["A"], population=[10], unused_note=["x"]), SCHEMA).ok
    assert check_schema(
        frame(code=["A"], population=[10.0], unused_note=["x"]), SCHEMA).ok


def test_the_ice_fiscal_year_rename_is_a_notice_not_a_break():
    """Every October ICE ships `FY27 ALOS` in place of `FY26 ALOS`. build.py finds
    it by scanning for 'ALOS', so the contract must too - otherwise this check
    declares a breaking change annually on a column that never left."""
    df = pd.DataFrame({c.name: [1.0] if c.kind == NUMERIC else ["x"]
                       for c in ICE_FACILITIES.columns})
    df = df.rename(columns={"FY26 ALOS": "FY27 ALOS"})
    report = check_schema(df, ICE_FACILITIES)
    assert not report.breaking
    assert "now appears as 'FY27 ALOS'" in messages(report)


def test_a_genuinely_missing_alos_is_still_breaking():
    """The pattern must not be so loose that removal stops registering."""
    df = pd.DataFrame({c.name: [1.0] if c.kind == NUMERIC else ["x"]
                       for c in ICE_FACILITIES.columns})
    report = check_schema(df.drop(columns=["FY26 ALOS"]), ICE_FACILITIES)
    assert report.breaking
    assert "ALOS" in messages(report)


def test_column_order_is_not_a_schema_change():
    df = conforming()[["unused_note", "population", "code"]]
    assert check_schema(df, SCHEMA).ok


# --- dtype kinds are coarse on purpose --------------------------------------

@pytest.mark.parametrize("values,expected", [
    ([1, 2], NUMERIC),
    ([1.5, 2.5], NUMERIC),
    ([True, False], "boolean"),
    (pd.to_datetime(["2026-01-01", "2026-01-02"]), "datetime"),
    (["a", "b"], OTHER),
])
def test_dtype_kinds(values, expected):
    assert dtype_kind(pd.Series(values)) == expected


def test_booleans_are_not_reported_as_numeric():
    """pandas will happily call a bool column numeric; a contract that agrees
    cannot tell a flag turning into a count."""
    assert dtype_kind(pd.Series([True, False])) != NUMERIC


# --- the contracts must describe reality, not a fixture ---------------------

@pytest.mark.parametrize("schema,loader_name", [
    (DDP_FACILITIES, "load_ddp_facilities"),
    (ICE_FACILITIES, "load_ice_facilities"),
])
def test_the_contracts_match_what_upstream_actually_publishes(schema, loader_name):
    """Against the real raw files. If this fails, upstream moved and the finding
    is real - work out what changed before editing the contract to agree."""
    from pipeline import sources

    loader = getattr(sources, loader_name)
    try:
        df, _ = loader(check=False)
    except FileNotFoundError as exc:
        pytest.skip(f"raw source not present: {exc}")
    report = check_schema(df, schema)
    assert report.ok, messages(report)


def test_every_required_column_is_actually_read_somewhere_in_the_pipeline():
    """Guards the contract's honesty in the other direction. A column marked
    REQUIRED that nothing reads would stop a refresh over a change that costs us
    nothing - which is the same failure as being too eager, arrived at slowly."""
    root = Path(__file__).resolve().parent.parent / "pipeline"
    corpus = "\n".join(p.read_text() for p in root.glob("*.py"))
    for schema in (DDP_FACILITIES, ICE_FACILITIES):
        for column in schema.required():
            token = column.pattern.strip("\\b") if column.pattern else column.name
            assert token in corpus, f"{column.name} marked REQUIRED but unread"
