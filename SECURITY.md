# Security Policy

## Reporting a vulnerability

Please report vulnerabilities privately via
[GitHub private vulnerability reporting](https://github.com/alexta69/metube/security/advisories/new)
(Security tab → "Report a vulnerability"). Do **not** open a public issue for
security problems.

You can expect an initial response within a few days. Please include a
reproduction and the MeTube release version (visible in the UI footer).

## Supported versions

MeTube is continuously released; only the **latest release** is supported.
Update to the current Docker image before reporting.

## Scope notes

MeTube ships **without authentication by design** — it is intended to run on a
trusted network or behind an authenticating reverse proxy (see the
[wiki](https://github.com/alexta69/metube/wiki/Reverse-proxy-configurations)).
Reports that reduce to "the UI is reachable without a login" are expected
behavior, not vulnerabilities.

**DNS rebinding** is a known limitation of an instance with no login on plain
HTTP. MeTube refuses requests that come from other websites, but a website whose
own domain name is switched to your instance's address looks to it like its own
UI, and it has no way to tell which domain names are yours. An authenticating
reverse proxy prevents this, and so does serving MeTube only over HTTPS. Make
sure MeTube's plain HTTP port can't be reached around the proxy.

**Downloads that ffmpeg fetches** have a known gap in the protection against
reaching internal addresses. MeTube refuses to connect to private, loopback and
other internal addresses, and that covers the downloads yt-dlp hands to ffmpeg:
clips, live streams and some playlists. One case is not covered. A playlist
served by the site being downloaded from can make ffmpeg open a connection to an
address on your network and send it an HTTP `CONNECT` request. This comes from
how ffmpeg accepts the URLs in a playlist, and MeTube cannot filter it. Network
isolation is the backstop, as for the rest of this protection: run MeTube where
it cannot reach services that trust anything able to connect to them.

## CVEs

Fixed vulnerabilities are published as GitHub security advisories, which
credit the reporter and name the fixed release. MeTube does not request CVE
IDs.
