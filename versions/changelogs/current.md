<!--
SPDX-FileCopyrightText: 2025 Christian Winger <https://github.com/wingechr> © Öko-Institut e.V.
SPDX-FileCopyrightText: 2025 Jonas Huber <https://github.com/jh-RLI> © Reiner Lemoine Institut
SPDX-FileCopyrightText: 2025 Christian Winger <https://github.com/wingechr> © Öko-Institut e.V.

SPDX-License-Identifier: CC0-1.0
-->

# Changes to the oeplatform code

## Highlights

<!--
Three to five short points for users, shown on the platform's "What's new"
page (base:whats-new) and linked from the homepage, without the version number.
Plain words, no internals. Left empty (as in a patch release), the page keeps
the previous release's highlights.
-->

## Changes

- Django REST framework is updated from 3.17.2 to 3.18.2, which brings three
  security fixes. One effect is visible in the scenario bundle API: a validation
  error inside a list (scenarios, study reports, dataset links, authors,
  regions, ...) now names the entry it belongs to by its position,
  `{"scenarios": {"1": {...}}}`, instead of a list holding an empty object for
  every valid entry
  [(#2737)](https://github.com/OpenEnergyPlatform/oeplatform/pull/2737)

## Features

- Password fields on the log-in, sign-up and password pages have a button that
  shows the typed password
  [(#2765)](https://github.com/OpenEnergyPlatform/oeplatform/pull/2765)

- A harvest release loaded straight into the OEKG (as SPARQL, not through the
  API) can now be recorded in each bundle's history:
  `manage.py record_oekg_import` writes one `IMPORT` entry per changed bundle
  (and the delete line for a withdrawn one), naming the release in the new
  `source` field, which the history read returns. The public
  `get_oekg_modifications/` dump now leaves the stored triples out, so those
  entries do not ride along on it. Deploying needs the Django migration
  `factsheet.0014`
  [(#2781)](https://github.com/OpenEnergyPlatform/oeplatform/pull/2781)

## Bugs

- A password reset now lifts the log-in lockout after too many failed attempts.
  Before, a user who had typed the user name stayed locked out for up to an hour
  despite the new password. The lockout itself is now a page that explains it
  and links to the password reset, instead of a bare error text
  [(#2765)](https://github.com/OpenEnergyPlatform/oeplatform/pull/2765)

## Documentation updates

- The documentation Home now says what the OEP is and guides every visitor to
  the right resource: understanding the OEP and the Open Energy Family, using
  the platform, using the API, or installing and developing. The Installation
  page guides between the development and the production install

## Code Quality
