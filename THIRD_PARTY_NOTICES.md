# Third-party notices

Calendar Aggregator is under the MIT licence (see `LICENSE`).

## Included in this repository

| File | Origin | Licence |
|---|---|---|
| `seccomp_profile.json` | Microsoft Playwright, `utils/docker/seccomp_profile.json` (github.com/microsoft/playwright), copied unchanged. It is Docker's (Moby's) default seccomp profile with user namespaces allowed | Apache-2.0, text in `LICENSES/Apache-2.0.txt` |

## Installed when the image is built (not part of this repository)

The `Dockerfile` downloads these. Versions are pinned in `requirements.txt` and
the `Dockerfile`, and the licences below were read from PyPI on 2026-12-06.

| Component | Version | Licence |
|---|---|---|
| playwright (incl. its Node.js driver) | 1.65.3 | Apache-2.0 |
| Chromium (downloaded by Playwright) | as shipped with Playwright 1.65.3 | BSD-3-Clause and others (see `chrome://credits` in the browser) |
| greenlet | 3.5.6 | MIT AND PSF-2.0 |
| icalendar | 7.3.2 | BSD-2-Clause |
| recurring-ical-events | 3.8.2 | LGPL-3.0-or-later |
| x-wr-timezone | 2.0.1 | LGPL-3.0-or-later |
| python-dateutil | 2.9.0.post0 | BSD-3-Clause |
| six | 1.17.0 | MIT |
| tzdata | 2026.6 | Apache-2.0 |
| click | 8.5.1 | BSD-3-Clause |
| Base image `python:3.13-slim-trixie` and Debian packages (Xvfb, x11vnc, noVNC, websockify, tzdata, Chromium's system libraries) | as pinned in the `Dockerfile` | their own licences (Debian: `/usr/share/doc/*/copyright` in the image) |

The LGPL libraries are used unmodified, as separate Python packages installed
by pip.
