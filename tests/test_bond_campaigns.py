from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

from pipeline.bond_campaigns import FIELDS, build_cases


class BondCampaignTests(unittest.TestCase):
    def row(self) -> dict:
        return {
            "case_id": "BF-7K2M9Q",
            "region": "California",
            "bond_amount": "7500",
            "amount_raised": "1250",
            "booking_category": "pending_charge_reported",
            "verified_on": "2026-08-01",
            "verification_expires_on": "2026-08-08",
            "public_summary": "Consent-based anonymous campaign.",
            "contribution_url": "https://fund.example/cases/BF-7K2M9Q",
            "contribution_recipient": "Example Bond Fund",
            "terms_url": "https://fund.example/terms",
            "status": "accepting",
            "consent_confirmed": "TRUE",
        }

    def build(self, **overrides) -> dict:
        row = {**self.row(), **overrides}
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "campaigns.csv"
            with source.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerow(row)
            return build_cases(source, today=date(2026, 8, 1))

    def build_rows(self, *rows: dict) -> dict:
        """Same as build(), for cases that need more than one row in the file."""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "campaigns.csv"
            with source.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=FIELDS)
                writer.writeheader()
                for row in rows:
                    writer.writerow({**self.row(), **row})
            return build_cases(source, today=date(2026, 8, 1))

    def test_publishes_only_anonymous_campaign_fields(self) -> None:
        campaign = self.build()["cases"][0]
        self.assertEqual(campaign["bond_amount"], 7500)
        self.assertEqual(campaign["booking_category"]["code"], "pending_charge_reported")
        self.assertNotIn("name", campaign)
        self.assertNotIn("a_number", campaign)

    def test_expired_verification_disables_contributions(self) -> None:
        campaign = self.build(
            verified_on="2026-07-24", verification_expires_on="2026-07-31"
        )["cases"][0]
        self.assertEqual(campaign["status"], "verification_expired")
        self.assertIsNone(campaign["contribution_url"])

    def test_requires_consent(self) -> None:
        with self.assertRaisesRegex(ValueError, "consent_confirmed"):
            self.build(consent_confirmed="FALSE")

    def test_rejects_a_number_in_public_summary(self) -> None:
        with self.assertRaisesRegex(ValueError, "A-Number"):
            self.build(public_summary="Case A123456789 needs support.")

    def test_rejects_a_number_in_every_published_field(self) -> None:
        """`public_summary` is not the only column that reaches the public file."""
        for field, value in (
            ("region", "A123456789"),
            ("contribution_recipient", "Fund for A-123456789"),
            ("contribution_url", "https://fund.example/cases/a123456789"),
            ("terms_url", "https://fund.example/terms/A 12345678"),
            ("case_id", "BF-A123456789"),
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, f"{field}.*A-Number"):
                    self.build(**{field: value})

    def test_rejects_duplicate_case_id(self) -> None:
        """Two rows for one case would publish the same person's bond twice."""
        with self.assertRaisesRegex(ValueError, "duplicate case_id BF-7K2M9Q"):
            self.build_rows({}, {"contribution_recipient": "Second Bond Fund"})

    def test_distinct_case_ids_both_publish(self) -> None:
        collection = self.build_rows({}, {"case_id": "BF-3X8P4R"})
        self.assertEqual(
            [case["case_id"] for case in collection["cases"]],
            ["BF-3X8P4R", "BF-7K2M9Q"],
        )


if __name__ == "__main__":
    unittest.main()
