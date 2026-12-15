from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from pipeline.freshness import (
    ALERT,
    OK,
    WARN,
    evaluate,
    load_report,
    parse_timestamp,
    worst,
)

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)


def source(name: str, as_of: str, retrieved_at: str = "2026-09-01T00:00:00+00:00"):
    return {
        "source": name,
        "url": "https://example.org/data.parquet",
        "as_of": as_of,
        "retrieved_at": retrieved_at,
        "sha256": "0" * 64,
        "local_file": "data.parquet",
        "rows": 844,
    }


def report(*sources, built_at="2026-09-07T03:00:00"):
    return {"built_at": built_at, "sources": list(sources)}


def by_check(findings, check):
    return [f for f in findings if f.check == check]


class TestTimestampParsing(unittest.TestCase):
    def test_the_three_shapes_the_report_actually_contains(self) -> None:
        # build.py writes a naive datetime, as_of is a bare date, retrieved_at is aware.
        self.assertEqual(
            parse_timestamp("2026-08-02T03:17:21"),
            datetime(2026, 8, 2, 3, 17, 21, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse_timestamp("2026-06-15"),
            datetime(2026, 6, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse_timestamp("2026-08-01T22:21:12+00:00"),
            datetime(2026, 8, 1, 22, 21, 12, tzinfo=timezone.utc),
        )

    def test_junk_is_none_rather_than_an_exception(self) -> None:
        for raw in (None, "", "not a date", 17, {}):
            self.assertIsNone(parse_timestamp(raw))


class TestSourcePublication(unittest.TestCase):
    def test_a_recent_publication_is_ok(self) -> None:
        findings = evaluate(report(source("ICE", "2026-09-01")), NOW)
        self.assertEqual(by_check(findings, "source_publication")[0].severity, OK)

    def test_silence_past_the_threshold_alerts(self) -> None:
        findings = evaluate(report(source("ICE", "2026-07-20")), NOW)
        finding = by_check(findings, "source_publication")[0]
        self.assertEqual(finding.severity, ALERT)
        self.assertEqual(finding.detail["age_days"], 50.5)

    def test_the_headline_grades_the_newest_source_not_the_oldest(self) -> None:
        # One quiet source is normal cadence; the alert is for all of them going quiet.
        findings = evaluate(
            report(source("DDP", "2026-06-15"), source("ICE", "2026-09-02")), NOW
        )
        headline = by_check(findings, "source_publication")[0]
        self.assertEqual(headline.severity, OK)
        self.assertEqual(headline.detail["newest_source"], "ICE")
        # ...but the lagging source is still surfaced, as a warning only.
        lagging = by_check(findings, "source_age")
        self.assertEqual([f.severity for f in lagging], [WARN])
        self.assertEqual(lagging[0].detail["source"], "DDP")

    def test_the_threshold_is_configurable(self) -> None:
        findings = evaluate(
            report(source("ICE", "2026-08-25")), NOW, max_source_age_days=7
        )
        self.assertEqual(by_check(findings, "source_publication")[0].severity, ALERT)

    def test_an_undated_source_warns_and_does_not_poison_the_headline(self) -> None:
        findings = evaluate(
            report(source("Broken", "n/a"), source("ICE", "2026-09-02")), NOW
        )
        self.assertEqual(by_check(findings, "source_as_of_parsable")[0].severity, WARN)
        self.assertEqual(by_check(findings, "source_publication")[0].severity, OK)

    def test_a_report_with_no_sources_alerts_rather_than_reporting_fresh(self) -> None:
        findings = evaluate({"built_at": "2026-09-07T03:00:00", "sources": []}, NOW)
        self.assertEqual(by_check(findings, "sources_present")[0].severity, ALERT)
        self.assertEqual(worst(findings), ALERT)


class TestBuildRecency(unittest.TestCase):
    def test_a_recent_build_is_ok(self) -> None:
        findings = evaluate(report(source("ICE", "2026-09-01")), NOW)
        self.assertEqual(by_check(findings, "build_recency")[0].severity, OK)

    def test_a_stale_build_alerts_separately_from_a_stale_source(self) -> None:
        # Fresh source, stale build: the two conditions must not be conflated.
        findings = evaluate(
            report(source("ICE", "2026-09-06"), built_at="2026-07-01T03:00:00"), NOW
        )
        self.assertEqual(by_check(findings, "source_publication")[0].severity, OK)
        self.assertEqual(by_check(findings, "build_recency")[0].severity, ALERT)

    def test_a_missing_built_at_alerts(self) -> None:
        findings = evaluate({"sources": [source("ICE", "2026-09-06")]}, NOW)
        self.assertEqual(by_check(findings, "build_recency")[0].severity, ALERT)


class TestSelfConsistency(unittest.TestCase):
    def test_a_report_written_long_after_it_claims_to_be_built_alerts(self) -> None:
        # The real condition on disk 2026-09-08: built_at 2026-08-02, mtime 2026-08-18.
        findings = evaluate(
            report(source("ICE", "2026-09-06"), built_at="2026-08-02T03:17:21"),
            NOW,
            report_mtime=datetime(2026, 8, 18, 13, 26, tzinfo=timezone.utc),
            max_build_age_days=90,
        )
        finding = by_check(findings, "build_report_self_consistency")[0]
        self.assertEqual(finding.severity, ALERT)
        self.assertEqual(finding.detail["skew_days"], 16.4)

    def test_a_normal_write_delay_is_not_flagged(self) -> None:
        built = NOW - timedelta(hours=1)
        findings = evaluate(
            report(source("ICE", "2026-09-06"), built_at=built.isoformat()),
            NOW,
            report_mtime=NOW,
        )
        self.assertEqual(by_check(findings, "build_report_self_consistency"), [])


class TestLoadReport(unittest.TestCase):
    def test_a_missing_file_is_an_error_not_a_crash(self) -> None:
        report_obj, mtime, error = load_report(Path("/nonexistent/build-report.json"))
        self.assertIsNone(report_obj)
        self.assertIsNotNone(error)

    def test_malformed_json_is_an_error_not_a_crash(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "build-report.json"
            path.write_text("{not json")
            report_obj, mtime, error = load_report(path)
        self.assertIsNone(report_obj)
        self.assertIn("not valid JSON", error)

    def test_a_good_file_comes_back_with_its_mtime(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "build-report.json"
            path.write_text(json.dumps(report(source("ICE", "2026-09-06"))))
            report_obj, mtime, error = load_report(path)
        self.assertIsNone(error)
        self.assertEqual(len(report_obj["sources"]), 1)
        self.assertIsNotNone(mtime)


if __name__ == "__main__":
    unittest.main()
