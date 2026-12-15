"""Data-freshness monitoring for the published map.

    python -m pipeline.freshness
    python -m pipeline.freshness --json
    python -m pipeline.freshness --url https://<pages-host>/data/build-report.json

The question this answers is "is what the public sees still current?", and the
answer already exists on disk: `web/public/data/build-report.json` carries
`built_at` plus, per source, `as_of`, `retrieved_at` and `sha256`. Monitoring
polls that file rather than waiting on an API — the site is static GitHub Pages,
so there is no server to ask.

The headline condition is deliberately the one the backlog calls newsworthy: if
no source has published anything in over 30 days, that silence is itself the
story. The other checks exist because a stale build and a stale *source* look
identical from outside, and confusing them would report the wrong thing.

Checks report a severity rather than raising. `alert` means say something;
`warn` means look when convenient; `ok` means nothing to do. The process exit
code is 1 if anything alerted, 2 if the report could not be read at all, else 0,
so a launchd job or CI step can act on it without parsing the output.

What this cannot do: tell you whether ICE published something and we failed to
fetch it. It sees our record of the world, not the world. A source that goes
quiet and a fetcher that silently breaks produce the same reading here, which is
why `retrieved_at` is reported alongside `as_of` rather than folded into it.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_REPORT = (
    Path(__file__).parent.parent / "web" / "public" / "data" / "build-report.json"
)

# No source publishing for this long is the condition worth alerting on. ICE's
# detention statistics release is biweekly and DDP's parquet is irregular, so 30
# days is comfortably past both without being so wide it stops meaning anything.
MAX_SOURCE_AGE_DAYS = 30

# The build is a local job, not a publisher, so it gets a tighter bar. This does
# not mean the data changed -- only that the pipeline ran.
MAX_BUILD_AGE_DAYS = 14

# `built_at` should track when the report was written. When the file is much
# newer than the timestamp inside it, one of the two is lying and neither the
# freshness numbers above nor the published data can be taken at face value.
MAX_BUILD_REPORT_SKEW_DAYS = 2

OK, WARN, ALERT = "ok", "warn", "alert"


@dataclass
class Finding:
    check: str
    severity: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)


def parse_timestamp(raw: Optional[str]) -> Optional[datetime]:
    """Parse a report timestamp as UTC-aware, tolerating three shapes.

    `built_at` is written by `build.py` with a naive `datetime.now()`, source
    `as_of` is a bare date, and `retrieved_at` is tz-aware. Naive values are read
    as UTC: that can be off by the local offset, which is immaterial against
    thresholds measured in days and is the only assumption available.
    """
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def age_days(when: datetime, now: datetime) -> float:
    return (now - when).total_seconds() / 86400.0


def evaluate(
    report: dict[str, Any],
    now: datetime,
    *,
    report_mtime: Optional[datetime] = None,
    max_source_age_days: float = MAX_SOURCE_AGE_DAYS,
    max_build_age_days: float = MAX_BUILD_AGE_DAYS,
    max_build_report_skew_days: float = MAX_BUILD_REPORT_SKEW_DAYS,
) -> list[Finding]:
    """Grade one build report. Pure: no clock, no filesystem, no network."""
    findings: list[Finding] = []

    sources = report.get("sources")
    if not isinstance(sources, list) or not sources:
        findings.append(Finding(
            "sources_present", ALERT,
            "build report lists no sources, so freshness cannot be judged at all",
        ))
        sources = []

    dated: list[tuple[str, datetime]] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        name = str(source.get("source") or source.get("local_file") or "<unnamed>")
        as_of = parse_timestamp(source.get("as_of"))
        if as_of is None:
            findings.append(Finding(
                "source_as_of_parsable", WARN,
                f"{name}: no usable as_of date, so it cannot be aged",
                {"source": name, "as_of": source.get("as_of")},
            ))
            continue
        dated.append((name, as_of))

    # The headline check. Any one source going quiet is normal; all of them going
    # quiet is the newsworthy condition, so this grades the newest publication.
    if dated:
        newest_name, newest = max(dated, key=lambda pair: pair[1])
        age = age_days(newest, now)
        findings.append(Finding(
            "source_publication",
            ALERT if age > max_source_age_days else OK,
            (
                f"no source has published in {age:.0f} days "
                f"(threshold {max_source_age_days:.0f}); newest is {newest_name} "
                f"as of {newest.date().isoformat()}"
            ) if age > max_source_age_days else (
                f"newest publication is {age:.0f} days old "
                f"({newest_name}, {newest.date().isoformat()})"
            ),
            {"newest_source": newest_name,
             "newest_as_of": newest.date().isoformat(),
             "age_days": round(age, 1),
             "threshold_days": max_source_age_days},
        ))
        # Per-source ages are a warning only: sources publish on their own
        # cadences and one lagging the other is not by itself a fault.
        for name, as_of in sorted(dated, key=lambda pair: pair[1]):
            age = age_days(as_of, now)
            if age > max_source_age_days:
                findings.append(Finding(
                    "source_age", WARN,
                    f"{name} last published {age:.0f} days ago "
                    f"({as_of.date().isoformat()})",
                    {"source": name, "as_of": as_of.date().isoformat(),
                     "age_days": round(age, 1)},
                ))

    built_at = parse_timestamp(report.get("built_at"))
    if built_at is None:
        findings.append(Finding(
            "build_recency", ALERT,
            "build report has no usable built_at, so the pipeline's last run is unknown",
            {"built_at": report.get("built_at")},
        ))
    else:
        age = age_days(built_at, now)
        findings.append(Finding(
            "build_recency",
            ALERT if age > max_build_age_days else OK,
            f"pipeline last built {age:.0f} days ago ({built_at.date().isoformat()})",
            {"built_at": built_at.isoformat(), "age_days": round(age, 1),
             "threshold_days": max_build_age_days},
        ))

        if report_mtime is not None:
            skew = age_days(built_at, report_mtime)
            if skew > max_build_report_skew_days:
                findings.append(Finding(
                    "build_report_self_consistency", ALERT,
                    (
                        f"build-report.json was written "
                        f"{report_mtime.date().isoformat()} but claims it was built "
                        f"{built_at.date().isoformat()}, {skew:.0f} days earlier — "
                        f"the timestamps inside it cannot be trusted"
                    ),
                    {"built_at": built_at.isoformat(),
                     "file_written_at": report_mtime.isoformat(),
                     "skew_days": round(skew, 1)},
                ))

    return findings


def load_report(path: Path) -> tuple[Optional[dict[str, Any]], Optional[datetime], Optional[str]]:
    """Return (report, file mtime as UTC, error). Never raises."""
    try:
        raw = path.read_text()
    except OSError as e:
        return None, None, f"cannot read {path}: {e}"
    try:
        report = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, None, f"{path} is not valid JSON: {e}"
    if not isinstance(report, dict):
        return None, None, f"{path} does not contain a JSON object"
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        mtime = None
    return report, mtime, None


def fetch_report(url: str, timeout: float = 30.0) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Read a published build report over HTTP. Opt-in; no mtime is available."""
    from urllib.error import URLError
    from urllib.request import Request, urlopen

    try:
        with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=timeout) as resp:
            if resp.status != 200:
                return None, f"{url} returned HTTP {resp.status}"
            report = json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, ValueError) as e:
        return None, f"cannot fetch {url}: {e}"
    if not isinstance(report, dict):
        return None, f"{url} did not return a JSON object"
    return report, None


def worst(findings: list[Finding]) -> str:
    for level in (ALERT, WARN):
        if any(f.severity == level for f in findings):
            return level
    return OK


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT,
                    help="path to build-report.json (default: the published copy)")
    ap.add_argument("--url", help="fetch the report over HTTP instead of reading a file")
    ap.add_argument("--max-source-age-days", type=float, default=MAX_SOURCE_AGE_DAYS)
    ap.add_argument("--max-build-age-days", type=float, default=MAX_BUILD_AGE_DAYS)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    if args.url:
        report, error = fetch_report(args.url)
        mtime = None
    else:
        report, mtime, error = load_report(args.report)

    if error is not None:
        if args.json:
            print(json.dumps({"status": "unreadable", "error": error}, indent=2))
        else:
            print(f"UNREADABLE  {error}")
        return 2

    findings = evaluate(
        report,
        datetime.now(timezone.utc),
        report_mtime=mtime,
        max_source_age_days=args.max_source_age_days,
        max_build_age_days=args.max_build_age_days,
    )
    status = worst(findings)

    if args.json:
        print(json.dumps({
            "status": status,
            "source": args.url or str(args.report),
            "findings": [
                {"check": f.check, "severity": f.severity,
                 "message": f.message, "detail": f.detail}
                for f in findings
            ],
        }, indent=2))
    else:
        print(f"{status.upper()}  {args.url or args.report}")
        for f in findings:
            print(f"  [{f.severity:5}] {f.check}: {f.message}")

    return 1 if status == ALERT else 0


if __name__ == "__main__":
    sys.exit(main())
