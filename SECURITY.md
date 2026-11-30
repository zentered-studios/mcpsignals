# Security Policy

## Supported Versions

mcpsignals ships as three packages that share one version number:

- [`mcpsignals` on npm](https://www.npmjs.com/package/mcpsignals) (`packages/node`)
- [`mcpsignals` on PyPI](https://pypi.org/project/mcpsignals/) (`packages/python`)
- `github.com/zentered-studios/mcpsignals/packages/go/v2` (`packages/go`), the Go module

semantic-release picks the version from the commit history and tags each
release `vX.Y.Z`. Every release publishes the npm and PyPI packages at that
version. The Go module is published by a `packages/go/vX.Y.Z` tag that a
separately approved job pushes, so the newest Go tag can be older than the
newest release. The
[tag list](https://github.com/zentered-studios/mcpsignals/tags) shows the
newest `packages/go/` tag.

Only the latest release is supported with security fixes. For Go, that is the
newest `packages/go/` tag. Upgrade to the latest version before reporting an
issue.

## Reporting a Vulnerability

Report suspected vulnerabilities privately through GitHub:

1. Go to the [Security tab](https://github.com/zentered-studios/mcpsignals/security).
2. Click **Report a vulnerability** to open a private advisory.

Do not open a public issue for a suspected vulnerability.

Name the affected package (npm, PyPI, Go, or several) and version.
Give steps to reproduce, or a minimal repro. State the impact - what an
attacker can do, what data is exposed.

We will acknowledge new reports within 5 business days and aim to ship a fix
or mitigation within 30 days, depending on severity and complexity. We will
credit reporters in the advisory unless asked not to.

## Scope

In scope: the `packages/node`, `packages/python` and `packages/go` libraries in
this repository, including their build and release workflows.

Out of scope: vulnerabilities in the databases or warehouses a user
configures mcpsignals to write to (Postgres, BigQuery, etc.) - report those
to the respective vendor.
