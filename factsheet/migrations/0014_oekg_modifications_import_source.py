"""One more nullable column: the pipeline release an `IMPORT` came from.

Purely additive -- one nullable varchar, no backfill, nothing altered, no
index. Every existing row keeps NULL, which is also what every row other than
an import will keep.

SPDX-FileCopyrightText: 2026 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-License-Identifier: AGPL-3.0-or-later
"""  # noqa: 501

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("factsheet", "0013_oekg_modifications_deleted_acronym"),
    ]

    operations = [
        migrations.AddField(
            model_name="oekg_modifications",
            name="source",
            field=models.CharField(blank=True, max_length=400, null=True),
        ),
    ]
