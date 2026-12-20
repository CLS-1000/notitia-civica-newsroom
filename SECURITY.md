# [Security Policy]

## [Reporting a Vulnerability]

Please report security problems privately. **Do not open a public issue.**

- On GitHub, use **Security → Report a vulnerability** on this repository when it is
  shown (GitHub offers private reporting on public repositories).
- Otherwise, contact the maintainer, [Matthew J. Lakamp](https://github.com/ominous-22),
  through GitHub and ask for a private channel before sending details.

Include what you found, where (file, route or page), how to reproduce it, and what an
attacker could do with it. Never include real credentials, private records or sealed
evidence files in a report.

You can expect an acknowledgment within 7 days. Fixes are made on a private branch and
noted in [CHANGELOG.md](CHANGELOG.md) once released.

## [Scope]

In scope: this repository's code: the Penfield Desk, `platform_api`, the importers in
`spec1_bridge`, the publication gates and sign-off, evidence sealing and signed
packets, and the public site in `web_public`.

Of particular interest: anything that lets content reach the public site without a
human sign-off, alters or forges sealed evidence or signed packets, bypasses the
desk token or edge sync signature, or exposes private personal information.

Out of scope: the other CLS-1000 repositories (report to each one), third-party
services, and findings that need an already-compromised operator machine.

## [Supported Versions]

Only the `develop` branch is supported. There are no maintained releases yet.

## [How This Repository Checks Itself]

- **Secret scan** on every pull request and push to `develop`
  (`.github/workflows/secrets.yml`, detect-secrets against `.secrets.baseline`).
- **CodeQL** for Python, JavaScript/TypeScript and the workflows themselves, weekly
  and on every pull request (`.github/workflows/codeql.yml`).
- **Dependabot** for npm, Python (`uv.lock`) and GitHub Actions, weekly.
- GitHub Actions are pinned to full commit SHAs; Python installs are locked
  (`uv sync --locked`) and the site installs from `package-lock.json` (`npm ci`).
- Secrets live only in `.env`, which is gitignored. `.env.example` holds names, never
  values.
