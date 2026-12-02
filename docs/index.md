# lotus-daily

[![Release](https://img.shields.io/github/v/release/lotus-initiative/lotus-daily)](https://github.com/lotus-initiative/lotus-daily/releases)
[![Build
status](https://img.shields.io/github/actions/workflow/status/lotus-initiative/lotus-daily/main.yml?branch=main)](https://github.com/lotus-initiative/lotus-daily/actions/workflows/main.yml?query=branch%3Amain)
[![License](https://img.shields.io/github/license/lotus-initiative/lotus-daily)](https://github.com/lotus-initiative/lotus-daily/blob/main/LICENSE)

**daily_lotus** posts daily natural-product occurrences from Wikidata and the
LOTUS Initiative to Mastodon (`@daily_lotus`), optionally cross-posting
confirmed public posts to LinkedIn, and monitors posted entries for community
Wikidata edits.

## Architecture

- **SPARQL & Wikidata** (`daily_lotus.sparql`, `daily_lotus.wikidata_revisions`,
  `daily_lotus.wikidata_query`, `daily_lotus.themes`): queries QLever first with
  deterministic retries and automatic fallback to WDQS v2
  (`query-next.wikidata.org`), validating QIDs and SMILES strings before query
  interpolation or depiction URL construction.
- **HTTP & Media** (`daily_lotus.http_client`, `daily_lotus.media`,
  `daily_lotus.validation`): reuses a shared HTTP session with
  `Retry-After`-aware exponential backoff on transient failures and HTTP
  429/5xx, converts SVG depictions to PNG, and falls back across Cheminformatics
  Microservice toolkits (`cdk` → `rdkit` → `openbabel`).
- **Publishers & Orchestration** (`daily_lotus.publishers`,
  `daily_lotus.mastodon_client`, `daily_lotus.linkedin`, `daily_lotus.bot`,
  `run_bot.py`): publishes idempotently to Mastodon first, persists
  `posted_log_extended.json`, and optionally cross-posts confirmed public
  statuses to LinkedIn (`POST /rest/posts` is never retried to prevent duplicate
  posts).
- **Edit Monitoring** (`daily_lotus.check_edits`, `daily_lotus.edit_formatter`,
  `daily_lotus.purge_unsigned_edits`): scans posted occurrences for label,
  `P703`, and SMILES updates and posts signed thread replies clamped to 500
  characters.

## CLI Options (`run_bot.py`)

- `--dry-run`: preview Mastodon and (when configured) LinkedIn messages without
  publishing.
- `--use-cache`: load unthemed candidate QIDs from `candidates.json`, falling
  back to live SPARQL if missing or invalid.
- `--max-retries`, `--retry-delay`, `--max-candidate-attempts`: control retry
  and candidate-attempt limits.
- `--counter` / `--no-counter`: print occurrence counter summary and exit, or
  omit the counter line from daily posts.
- `--no-linkedin`: publish only to Mastodon even when LinkedIn credentials are
  configured.
- `--theme <slug>`, `--auto-theme`, `--strict-theme`, `--list-themes`: select,
  inspect, or strictly enforce thematic posts.
- `--log-file`, `--no-file-log`, `--max-log-bytes`, `--log-backup-count`:
  configure rotating UTF-8 logs.

## Environment Variables

- Required for Mastodon publishing: `MASTODON_API_BASE_URL`,
  `MASTODON_ACCESS_TOKEN`.
- Optional LinkedIn cross-posting (fail-closed when missing or invalid):
  `LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_AUTHOR_URN` (`urn:li:organization:...` or
  `urn:li:person:...`), `LINKEDIN_API_VERSION` (default `202611`).
- Optional SPARQL & logging: `SPARQL_ENDPOINT`, `SPARQL_TIMEOUT`,
  `LOTUS_LOG_DIR`, `LOTUS_LOG_LEVEL`, `LOTUS_LOG_MAX_BYTES`,
  `LOTUS_LOG_BACKUP_COUNT`.
