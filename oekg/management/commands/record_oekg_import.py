"""Record a pipeline release loaded into the OEKG in each bundle's history.

A harvest release is loaded straight into the graph store as one SPARQL
update, not through the REST API, so none of the API's writes ran and nothing
was recorded. This writes what the API would have: **one entry per bundle the
load changed**, verb ``IMPORT``, the release in ``source``, the actor the
account named here, and the triples the load removed from and added to that
bundle. A bundle the release withdrew gets the whole-bundle delete line instead
(``record_bundle_deletion``), so its earlier payloads are pruned like any other
deleted bundle's.

The input is the ``history.jsonl`` the re-import step writes beside its update
(one JSON object per line: ``bundle``, ``event`` = ``import`` | ``withdrawn``,
``acronym``, ``version_before``, ``version_after``, ``removed``, ``added``, the
last two as N-Triples). Run it **after** the update has been applied.

**The dry run is the default.** ``--apply`` writes every entry in one
transaction, and a release that is already in the table is refused, so a
second run cannot double the ledger. ``--at`` dates the entries to when the
load happened, for recording a load after the fact.

SPDX-FileCopyrightText: 2026 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-License-Identifier: AGPL-3.0-or-later
"""  # noqa: 501

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.dateparse import parse_datetime
from rdflib import Graph

from factsheet.models import OEKG_Modifications
from login.models import myuser
from oekg.history import IMPORT, record_bundle_deletion, record_write

EVENTS = ("import", "withdrawn")


class Command(BaseCommand):
    help = "Record a pipeline release loaded into the OEKG in the bundle history."

    def add_arguments(self, parser):
        parser.add_argument("manifest", type=Path, help="history.jsonl")
        parser.add_argument(
            "--source",
            required=True,
            help="Pipeline and release, e.g. 'fvossel/mhp-harvest scenarios-…'.",
        )
        parser.add_argument(
            "--username", required=True, help="The account that ran the load."
        )
        parser.add_argument(
            "--at", help="When the load happened (ISO 8601). Default: now."
        )
        parser.add_argument(
            "--apply", action="store_true", help="Write. Without it: dry run."
        )

    def handle(self, *args, **options):
        source = options["source"].strip()
        if not source:
            raise CommandError("--source must name the pipeline release.")
        try:
            actor = myuser.objects.get(name=options["username"])
        except myuser.DoesNotExist:
            raise CommandError(f"No account named {options['username']!r}.")
        at = None
        if options["at"]:
            at = parse_datetime(options["at"])
            if at is None or at.tzinfo is None:
                raise CommandError("--at needs an ISO 8601 time with a timezone.")
        entries = read_manifest(options["manifest"])
        if OEKG_Modifications.objects.filter(source=source).exists():
            raise CommandError(f"{source!r} is already recorded; nothing written.")

        imports = [e for e in entries if e["event"] == "import"]
        withdrawn = [e for e in entries if e["event"] == "withdrawn"]
        self.stdout.write(
            f"{source}: {len(imports)} bundles imported, {len(withdrawn)} withdrawn, "
            f"actor {actor.name}, at {at.isoformat() if at else 'now'}"
        )
        if not options["apply"]:
            self.stdout.write("Dry run, nothing written. Add --apply to record.")
            return

        with transaction.atomic():
            for e in imports:
                recorded = record_write(
                    bundle_uid=e["bundle"],
                    verb=IMPORT,
                    actor=actor,
                    version_before=e["version_before"],
                    version_after=e["version_after"],
                    removed=e["removed"],
                    added=e["added"],
                    source=source,
                )
                if not recorded:
                    raise CommandError(
                        f"Could not record {e['bundle']}; nothing written."
                    )
            for e in withdrawn:
                recorded = record_bundle_deletion(
                    bundle_uid=e["bundle"],
                    acronym=e["acronym"],
                    actor=actor,
                    version_before=e["version_before"],
                    source=source,
                )
                if not recorded:
                    raise CommandError(
                        f"Could not record {e['bundle']}; nothing written."
                    )
            if at:
                OEKG_Modifications.objects.filter(source=source).update(timestamp=at)
        self.stdout.write(f"Recorded {len(entries)} entries.")


def read_manifest(path: Path) -> list:
    """Every line parsed and checked before anything is written."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise CommandError(f"Cannot read {path}: {error}")
    entries, seen = [], set()
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            entry = {
                "bundle": str(raw["bundle"]),
                "event": raw["event"],
                "acronym": raw.get("acronym"),
                "version_before": int(raw["version_before"]),
                "version_after": (
                    None
                    if raw.get("version_after") is None
                    else int(raw["version_after"])
                ),
                "removed": _graph(raw.get("removed", "")),
                "added": _graph(raw.get("added", "")),
            }
        except Exception as error:
            raise CommandError(f"{path}:{number}: {error}")
        if entry["event"] not in EVENTS:
            raise CommandError(f"{path}:{number}: event must be one of {EVENTS}.")
        if entry["bundle"] in seen:
            raise CommandError(f"{path}:{number}: {entry['bundle']} appears twice.")
        seen.add(entry["bundle"])
        entries.append(entry)
    if not entries:
        raise CommandError(f"{path} lists no bundles.")
    return entries


def _graph(ntriples: str) -> Graph:
    graph = Graph()
    if ntriples.strip():
        graph.parse(data=ntriples, format="nt")
    return graph
