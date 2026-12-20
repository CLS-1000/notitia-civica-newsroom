# [Contributing]

Notitia Civica is not open source and **does not accept outside pull requests.** What
helps most is an issue.

## [How You Can Help]

- **Report a factual error** with the "[Correction]" issue form. Say what was
  published, where, what the record actually says, and link the record. Corrections
  are published, never made silently.
- **Suggest a record** with the "[Record Suggestion]" form. Primary records (filings,
  votes, dockets, contracts) are the most useful.
- **Report a bug** in the desk, the site or an importer with the "[Bug]" form.
- **Security problems** go through [SECURITY.md](SECURITY.md), never a public issue.

Never post credentials, private personal information or evidence files in an issue.

## [How the Maintainers Work]

These are the current defaults for anyone working in the repository, people and
agents alike.

- **The code is the source of truth.** Docs are written from the code; when they
  disagree, fix the docs.
- **Branches and pull requests.** Work on a `claude/*`, `agent/*` or `gemini/*` branch
  and open a pull request into `develop`. Nothing is pushed straight to `develop` or
  `main`, and nothing is force-pushed. A human merges every pull request.
- **Before you push:** `make check` (ruff, mypy strict, pytest) and, for site changes,
  the `web_public` checks CI runs. `uvx pre-commit install` runs the formatters and
  the secret scan on every commit.
- **Never commit secrets** or local paths. `.env` is gitignored; `make secrets` checks
  the tree against `.secrets.baseline`.
- **Nothing publishes without sign-off.** Don't add a path around
  `newsroom/harlan_eternity/signoff.py` or the publication gates.
- Use American spelling. Put titles in square brackets, e.g. [Setup].
- Add a line to [CHANGELOG.md](CHANGELOG.md) under [Unreleased] for anything a
  reader or operator would notice.

## [Setup]

See the [Quick Start](README.md#quick-start) and the
[Operator Guide](docs/operator-guide.md).
