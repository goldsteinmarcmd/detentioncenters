"""Raw releases survive being replaced upstream (DETCTR-37).

DDP and ICE both publish to a single "latest" path, so a new release overwrites
the previous one in place. ``_download`` mirrors that: it validates into a temp
file and then ``os.replace``s the target. Without archiving, the bytes a past
build was made from are gone the moment the next release validates, and a
historical rebuild becomes impossible.
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from pipeline import fetch


class ArchiveReleaseTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        root = Path(self._dir.name)
        self.raw = root / "raw"
        self.archive = self.raw / "archive"
        self.raw.mkdir()
        patches = [
            mock.patch.object(fetch, "RAW", self.raw),
            mock.patch.object(fetch, "ARCHIVE", self.archive),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self._dir.cleanup)

    def _write(self, name: str, body: bytes) -> Path:
        target = self.raw / name
        target.write_bytes(body)
        return target

    def test_release_is_archived_under_its_publication_date(self):
        target = self._write("facilities-latest.parquet", b"first release")
        digest = fetch._sha256(target)

        archived = fetch._archive_release(target, digest, "2026-08-19")

        self.assertIsNotNone(archived)
        self.assertEqual(
            archived.name,
            f"facilities-latest.2026-08-19.{digest[:12]}.parquet",
        )
        self.assertEqual(archived.read_bytes(), b"first release")

    def test_the_previous_release_survives_being_replaced_in_place(self):
        """The point of the ticket: an overwritten release is still readable."""
        target = self._write("facilities-latest.parquet", b"august release")
        first = fetch._archive_release(target, fetch._sha256(target), "2026-08-19")

        # What _download does when a new release validates.
        replacement = self.raw / "incoming.parquet"
        replacement.write_bytes(b"september release")
        os.replace(replacement, target)
        second = fetch._archive_release(target, fetch._sha256(target), "2026-09-02")

        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), b"august release")
        self.assertEqual(second.read_bytes(), b"september release")
        self.assertEqual(target.read_bytes(), b"september release")

    def test_archiving_the_same_release_twice_is_a_no_op(self):
        """Fetch runs on a schedule; most runs re-see the release they already hold."""
        target = self._write("facilities-latest.parquet", b"same bytes")
        digest = fetch._sha256(target)

        first = fetch._archive_release(target, digest, "2026-08-19")
        second = fetch._archive_release(target, digest, "2026-08-19")

        self.assertEqual(first, second)
        self.assertEqual(len(list(self.archive.iterdir())), 1)

    def test_archive_costs_no_extra_disk_until_the_next_release(self):
        """Hard-linked, so holding the current release is free."""
        target = self._write("facilities-latest.parquet", b"release bytes")
        archived = fetch._archive_release(target, fetch._sha256(target), "2026-08-19")

        self.assertEqual(archived.stat().st_ino, target.stat().st_ino)

    def test_undated_sources_fall_back_to_the_retrieval_date(self):
        """The Census gazetteer publishes "2024", not a date."""
        target = self._write("gaz_place.zip", b"gazetteer")
        digest = fetch._sha256(target)

        archived = fetch._archive_release(target, digest, "2024")

        self.assertEqual(archived.name, f"gaz_place.2024.{digest[:12]}.zip")

    def test_missing_target_archives_nothing(self):
        absent = self.raw / "never-fetched.parquet"

        self.assertIsNone(fetch._archive_release(absent, "0" * 64, "2026-08-19"))
        self.assertFalse(self.archive.exists())

    def test_a_failed_archive_does_not_fail_the_fetch(self):
        """Losing an archive copy is not worth failing a build over."""
        target = self._write("facilities-latest.parquet", b"release bytes")
        with mock.patch.object(fetch.os, "link", side_effect=OSError("no links")):
            with mock.patch.object(
                fetch.shutil, "copy2", side_effect=OSError("disk full")
            ):
                self.assertIsNone(
                    fetch._archive_release(target, fetch._sha256(target), "2026-08-19")
                )

    def test_copy_is_used_when_hard_linking_is_unsupported(self):
        target = self._write("facilities-latest.parquet", b"release bytes")
        with mock.patch.object(fetch.os, "link", side_effect=OSError("no links")):
            archived = fetch._archive_release(
                target, fetch._sha256(target), "2026-08-19"
            )

        self.assertIsNotNone(archived)
        self.assertEqual(archived.read_bytes(), b"release bytes")
        self.assertNotEqual(archived.stat().st_ino, target.stat().st_ino)

    def test_archived_releases_lists_by_source(self):
        facilities = self._write("facilities-latest.parquet", b"a")
        gazetteer = self._write("gaz_place.zip", b"b")
        fetch._archive_release(facilities, fetch._sha256(facilities), "2026-08-19")
        fetch._archive_release(gazetteer, fetch._sha256(gazetteer), "2024")

        self.assertEqual(len(fetch.archived_releases()), 2)
        self.assertEqual(len(fetch.archived_releases("facilities-latest")), 1)
        self.assertEqual(fetch.archived_releases("nothing-here"), [])


if __name__ == "__main__":
    unittest.main()
