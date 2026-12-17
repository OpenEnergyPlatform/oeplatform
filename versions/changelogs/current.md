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

- The scenario bundle API validates against the current OEKG shape (oekg#68). A
  scenario may now have the type "integrated assessment modeling scenario"
  (`OEO_00020517`, new in OEO 2.14.0). The shape now accepts a bundle with a
  name or an acronym; the API still requires both when it creates or replaces a
  bundle, because bundles are found by their acronym and listed by their name.
  Deploying needs `fetch_oekg_shapes` run again with the OEO version the host
  loads (2.15.0 on production)
  [(#2763)](https://github.com/OpenEnergyPlatform/oeplatform/pull/2763)

## Features

## Bugs

## Documentation updates

- The documentation Home now says what the OEP is and guides every visitor to
  the right resource: understanding the OEP and the Open Energy Family, using
  the platform, using the API, or installing and developing. The Installation
  page guides between the development and the production install

## Code Quality
