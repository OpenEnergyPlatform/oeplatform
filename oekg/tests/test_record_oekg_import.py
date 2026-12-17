"""`manage.py record_oekg_import`: a harvest load in the bundle history.

No graph store needed: the command writes only to the history table. The one
read through the API patches the graph's existence check.

SPDX-FileCopyrightText: 2026 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-License-Identifier: AGPL-3.0-or-later
"""  # noqa: 501

import json
import tempfile
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from factsheet.models import OEKG_Modifications
from login.models import myuser
from oekg.history import CREATE, DELETE, IMPORT, record_write

SOURCE = "fvossel/mhp-harvest scenarios-20261214-1575623"
B1 = "11111111-1111-5111-8111-111111111111"
B2 = "22222222-2222-5222-8222-222222222222"
ABSTRACT = "<http://purl.org/dc/terms/abstract>"
IRI = "<https://openenergyplatform.org/ontology/oekg/%s>"


def line(bundle, event="import", **extra):
    entry = {
        "bundle": bundle,
        "event": event,
        "acronym": "Test2026 [harvest]",
        "version_before": 0,
        # An import leaves the API version alone (see the command's docstring).
        "version_after": 0 if event == "import" else None,
        "removed": f'{IRI % bundle} {ABSTRACT} "alt" .\n',
        "added": f'{IRI % bundle} {ABSTRACT} "neu" .\n',
    }
    entry.update(extra)
    return json.dumps(entry)


class RecordImportTest(TestCase):
    def setUp(self):
        self.user = myuser.objects.create_user(
            name="harvest-loader", email="loader@example.org", affiliation=""
        )
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def manifest(self, *lines):
        path = Path(self.dir.name) / "history.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def run_command(self, path, *args, **options):
        out = StringIO()
        call_command(
            "record_oekg_import",
            str(path),
            "--source",
            SOURCE,
            "--username",
            "harvest-loader",
            *args,
            stdout=out,
            **options,
        )
        return out.getvalue()

    def test_the_dry_run_writes_nothing(self):
        out = self.run_command(self.manifest(line(B1), line(B2, "withdrawn")))

        self.assertIn("1 bundles imported, 1 withdrawn", out)
        self.assertEqual(OEKG_Modifications.objects.count(), 0)

    def test_an_import_is_one_entry_per_bundle_with_its_triples(self):
        self.run_command(self.manifest(line(B1)), "--apply")

        entry = OEKG_Modifications.objects.get()
        self.assertEqual(entry.bundle_id, B1)
        self.assertEqual(entry.verb, IMPORT)
        self.assertEqual(entry.source, SOURCE)
        self.assertEqual(entry.user, self.user)
        self.assertEqual((entry.version_before, entry.version_after), (0, 0))
        self.assertIn("neu", json.dumps(entry.added))
        self.assertIn("alt", json.dumps(entry.removed))

    def test_a_withdrawn_bundle_gets_the_delete_line_and_loses_its_payloads(self):
        record_write(
            bundle_uid=B2,
            verb=CREATE,
            actor=self.user,
            version_before=0,
            version_after=1,
        )
        OEKG_Modifications.objects.filter(bundle_id=B2).update(added={"x": 1})

        self.run_command(self.manifest(line(B2, "withdrawn")), "--apply")

        line_ = OEKG_Modifications.objects.get(bundle_id=B2, verb=DELETE)
        self.assertEqual(line_.source, SOURCE)
        self.assertEqual(line_.acronym, "Test2026 [harvest]")
        self.assertIsNone(line_.version_after)
        self.assertFalse(
            OEKG_Modifications.objects.filter(
                bundle_id=B2, added__isnull=False
            ).exists()
        )

    def test_at_dates_the_entries_to_the_load(self):
        self.run_command(
            self.manifest(line(B1), line(B2, "withdrawn")),
            "--apply",
            "--at",
            "2026-11-23T15:00:00+00:00",
        )

        self.assertEqual(
            set(OEKG_Modifications.objects.values_list("timestamp", flat=True)),
            {datetime(2026, 11, 23, 15, tzinfo=timezone.utc)},
        )

    def test_a_release_already_recorded_is_refused(self):
        path = self.manifest(line(B1))
        self.run_command(path, "--apply")

        with self.assertRaises(CommandError):
            self.run_command(path, "--apply")
        self.assertEqual(OEKG_Modifications.objects.count(), 1)

    def test_a_bad_line_stops_the_run_before_anything_is_written(self):
        path = self.manifest(line(B1), '{"bundle": "x"}')

        with self.assertRaises(CommandError):
            self.run_command(path, "--apply")
        self.assertEqual(OEKG_Modifications.objects.count(), 0)

    def test_a_failed_entry_writes_none_of_them_and_prunes_nothing(self):
        record_write(
            bundle_uid=B2,
            verb=CREATE,
            actor=self.user,
            version_before=0,
            version_after=1,
        )
        OEKG_Modifications.objects.filter(bundle_id=B2).update(added={"x": 1})
        # A real rejection, not a mock: the acronym is longer than its column,
        # and it fails in the second loop, after the import was written.
        path = self.manifest(line(B1), line(B2, "withdrawn", acronym="x" * 401))

        with self.assertRaises(CommandError):
            self.run_command(path, "--apply")
        entry = OEKG_Modifications.objects.get()
        self.assertEqual((entry.bundle_id, entry.added), (B2, {"x": 1}))

    def test_an_import_dated_before_a_recorded_delete_is_refused(self):
        self.run_command(self.manifest(line(B1, "withdrawn")), "--apply")

        with self.assertRaises(CommandError):
            call_command(
                "record_oekg_import",
                str(self.manifest(line(B1))),
                "--source",
                "fvossel/mhp-harvest scenarios-20261114-13095028",
                "--username",
                "harvest-loader",
                "--at",
                "2026-11-23T17:25:00+01:00",
                "--apply",
                stdout=StringIO(),
            )
        self.assertFalse(OEKG_Modifications.objects.filter(verb=IMPORT).exists())

    def test_an_import_after_a_recorded_delete_is_allowed(self):
        # A later release may bring a withdrawn bundle back under its uid.
        self.run_command(
            self.manifest(line(B1, "withdrawn")),
            "--apply",
            "--at",
            "2026-11-23T17:25:00+01:00",
        )

        call_command(
            "record_oekg_import",
            str(self.manifest(line(B1))),
            "--source",
            "fvossel/mhp-harvest scenarios-later",
            "--username",
            "harvest-loader",
            "--apply",
            stdout=StringIO(),
        )
        self.assertTrue(OEKG_Modifications.objects.filter(verb=IMPORT).exists())

    def test_bad_input_is_refused_before_anything_is_written(self):
        cases = {
            "not a uuid": (self.manifest(line("not-a-uuid")), ()),
            "withdrawn, no acronym": (
                self.manifest(line(B2, "withdrawn", acronym=None)),
                (),
            ),
            "--at without a timezone": (
                self.manifest(line(B1)),
                ("--at", "2026-11-23T17:25:00"),
            ),
        }
        for name, (path, extra) in cases.items():
            with self.subTest(name), self.assertRaises(CommandError):
                self.run_command(path, "--apply", *extra)
        self.assertEqual(OEKG_Modifications.objects.count(), 0)

    def test_the_public_modifications_dump_leaves_the_payloads_out(self):
        self.run_command(self.manifest(line(B1)), "--apply")

        response = self.client.get(reverse("factsheet:get-oekg-modifications"))

        [row] = json.loads(response.json())
        self.assertEqual(row["fields"]["bundle_id"], B1)
        self.assertNotIn("added", row["fields"])
        self.assertNotIn("removed", row["fields"])

    def test_an_unknown_account_is_refused(self):
        with self.assertRaises(CommandError):
            call_command(
                "record_oekg_import",
                str(self.manifest(line(B1))),
                "--source",
                SOURCE,
                "--username",
                "nobody",
                stdout=StringIO(),
            )

    def test_the_history_reads_an_import_back(self):
        self.run_command(self.manifest(line(B1)), "--apply")

        with mock.patch("oekg.history_views.bundle_exists", return_value=True):
            response = self.client.get(
                reverse("api:scenario-bundle-history", kwargs={"uid": B1})
            )

        self.assertEqual(response.status_code, 200)
        [entry] = response.json()["results"]
        self.assertEqual(entry["verb"], IMPORT)
        self.assertEqual(entry["source"], SOURCE)
        self.assertEqual(entry["actor"], "harvest-loader")
        self.assertEqual(entry["changes"][0]["field"], "abstract")
        self.assertEqual(entry["changes"][0]["added"], ["neu"])
