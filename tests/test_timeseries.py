from __future__ import annotations

import unittest

import pandas as pd

from pipeline.timeseries import SUPPRESSION_THRESHOLD, build, prepare, validate


def stay(code: str, book_in: str, book_out: str | None):
    """One row in the shape prepare() expects, attributed to `code` on every basis."""
    return {
        "detention_facility_code_first": code,
        "detention_facility_code_longest": code,
        "detention_facility_code_last": code,
        "stay_book_in_date_time": book_in,
        "stay_book_out_date_time": book_out,
    }


def frame(*rows):
    return pd.DataFrame(list(rows))


def many(code: str, n: int, book_in: str, book_out: str | None):
    """`n` identical stays — enough to clear the suppression threshold."""
    return [stay(code, book_in, book_out) for _ in range(n)]


class MonthRangeTests(unittest.TestCase):
    def test_series_starts_after_the_book_out_floor(self) -> None:
        # Earliest book-out is in January, so January is censored and February is the
        # first month the file can describe honestly.
        _, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                stay("AAA", "2023-03-01T00:00:00Z", "2023-06-01T00:00:00Z"),
            )
        )
        self.assertEqual(meta["book_out_floor"], "2023-01-20")
        self.assertEqual(meta["first_month"], "2023-02")

    def test_drops_the_partial_month_at_the_cutoff(self) -> None:
        # Latest book-in is 2023-06-14, so June is observed for half a month and the
        # series must stop at May.
        _, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                stay("AAA", "2023-06-14T00:00:00Z", None),
            )
        )
        self.assertEqual(meta["data_cutoff"], "2023-06-14")
        self.assertEqual(meta["last_month"], "2023-05")


class MeasureTests(unittest.TestCase):
    def _built(self, *rows):
        df, meta = prepare(frame(*rows))
        return build(df, meta), meta

    def test_book_ins_count_arrivals_in_their_own_month(self) -> None:
        series, _ = self._built(
            stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
            *many("AAA", SUPPRESSION_THRESHOLD, "2023-03-10T00:00:00Z", "2023-03-15T00:00:00Z"),
            stay("AAA", "2023-05-02T00:00:00Z", None),
        )
        entry = series["AAA"]
        by_month = dict(zip(entry["months"], entry["book_ins"]))
        self.assertEqual(by_month["2023-03"], SUPPRESSION_THRESHOLD)
        self.assertEqual(by_month["2023-02"], 0)

    def test_population_counts_stays_open_at_month_end(self) -> None:
        # Five stays spanning February to May: held at the end of Feb, Mar and Apr.
        series, _ = self._built(
            stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
            *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", "2023-05-10T00:00:00Z"),
            stay("AAA", "2023-06-14T00:00:00Z", None),
        )
        entry = series["AAA"]
        by_month = dict(zip(entry["months"], entry["population_month_end"]))
        self.assertEqual(by_month["2023-02"], SUPPRESSION_THRESHOLD)
        self.assertEqual(by_month["2023-03"], SUPPRESSION_THRESHOLD)
        self.assertEqual(by_month["2023-04"], SUPPRESSION_THRESHOLD)

    def test_a_stay_ending_mid_month_is_gone_by_that_month_end(self) -> None:
        series, _ = self._built(
            stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
            *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", "2023-03-15T00:00:00Z"),
            stay("AAA", "2023-06-14T00:00:00Z", None),
        )
        entry = series["AAA"]
        by_month = dict(zip(entry["months"], entry["population_month_end"]))
        self.assertEqual(by_month["2023-02"], SUPPRESSION_THRESHOLD)
        self.assertEqual(by_month["2023-03"], 0)

    def test_an_open_stay_counts_for_every_later_month_end(self) -> None:
        series, _ = self._built(
            stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
            *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", None),
            stay("AAA", "2023-06-14T00:00:00Z", None),
        )
        entry = series["AAA"]
        by_month = dict(zip(entry["months"], entry["population_month_end"]))
        for month in ("2023-02", "2023-03", "2023-04", "2023-05"):
            self.assertEqual(by_month[month], SUPPRESSION_THRESHOLD)

    def test_flow_and_stock_are_not_the_same_series(self) -> None:
        # Five people arrive in February and stay; nobody arrives in March. Flow goes
        # to zero, population does not. Conflating them is the failure this guards.
        series, _ = self._built(
            stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
            *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", None),
            stay("AAA", "2023-06-14T00:00:00Z", None),
        )
        entry = series["AAA"]
        flow = dict(zip(entry["months"], entry["book_ins"]))
        stock = dict(zip(entry["months"], entry["population_month_end"]))
        self.assertEqual(flow["2023-03"], 0)
        self.assertEqual(stock["2023-03"], SUPPRESSION_THRESHOLD)


class SuppressionTests(unittest.TestCase):
    def test_small_cells_are_suppressed_not_published(self) -> None:
        df, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                stay("AAA", "2023-03-10T00:00:00Z", None),
                stay("AAA", "2023-06-14T00:00:00Z", None),
            )
        )
        series = build(df, meta)
        entry = series["AAA"]
        by_month = dict(zip(entry["months"], entry["book_ins"]))
        self.assertEqual(by_month["2023-03"], {"suppressed": True, "lt": SUPPRESSION_THRESHOLD})
        self.assertEqual(by_month["2023-02"], 0)

    def test_validate_accepts_a_well_formed_series(self) -> None:
        df, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", None),
                stay("AAA", "2023-06-14T00:00:00Z", None),
            )
        )
        validate(build(df, meta), meta)

    def test_validate_rejects_an_unsuppressed_small_cell(self) -> None:
        df, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", None),
                stay("AAA", "2023-06-14T00:00:00Z", None),
            )
        )
        series = build(df, meta)
        series["AAA"]["book_ins"][0] = 1
        with self.assertRaises(SystemExit):
            validate(series, meta)

    def test_validate_rejects_a_series_of_the_wrong_length(self) -> None:
        df, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", None),
                stay("AAA", "2023-06-14T00:00:00Z", None),
            )
        )
        series = build(df, meta)
        series["AAA"]["population_month_end"].pop()
        with self.assertRaises(SystemExit):
            validate(series, meta)


class AttributionTests(unittest.TestCase):
    def test_each_facility_gets_its_own_series(self) -> None:
        df, meta = prepare(
            frame(
                stay("AAA", "2023-01-05T00:00:00Z", "2023-01-20T00:00:00Z"),
                *many("AAA", SUPPRESSION_THRESHOLD, "2023-02-10T00:00:00Z", None),
                *many("BBB", SUPPRESSION_THRESHOLD, "2023-04-10T00:00:00Z", None),
                stay("AAA", "2023-06-14T00:00:00Z", None),
            )
        )
        series = build(df, meta)
        self.assertEqual(sorted(series), ["AAA", "BBB"])
        bbb = dict(zip(series["BBB"]["months"], series["BBB"]["population_month_end"]))
        self.assertEqual(bbb["2023-03"], 0)
        self.assertEqual(bbb["2023-04"], SUPPRESSION_THRESHOLD)


if __name__ == "__main__":
    unittest.main()
