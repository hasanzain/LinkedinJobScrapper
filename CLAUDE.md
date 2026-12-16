# CLAUDE.md

Guidance for Claude Code in this repository.

## What this is

KerjaRadar API: a standalone service for a Proxmox container. It searches LinkedIn jobs by keywords + location through a manually logged-in Chromium profile, stores and scores results in SQLite, and exposes an HTTP API that n8n calls. n8n owns scheduling and email. It is a new project, independent of `F:\Hasan\SANDBOX\LinkedinScrapper` (jobradar, considered finished). Copy and adapt code from jobradar where `docs/SPEC.md` §11 says so; never import or mount it.

## Status

Implemented through `docs/SPEC.md` §12 step 9. Step 10 (end-to-end on Proxmox, §13) has not been run. `docs/SPEC.md` is the source of truth for data model, API contract and limits. `deploy/` holds the VM installer (`install.sh`) and the git-pull auto-updater (`update.sh` + systemd timer), which rely on `/health` reporting `status`, `version` (`APP_VERSION`), `active_run`, and `login_in_progress`. Keep all files LF (`.gitattributes`).

## Commands

Run from the repository root with Python 3.12. Local setup: `pip install -r requirements.txt playwright httpx` and `python -m playwright install chromium` (httpx is only for `fastapi.testclient`).

```bash
python -m unittest discover -s tests -v                 # all tests (collector tests start headless Chromium)
python -m unittest tests.test_runner.StopRuleTests.test_needs_login_stops_the_run -v   # one test
python -m compileall -q kerjaradar tests
API_KEY=dev DATA_DIR=./data python -m kerjaradar serve --host 127.0.0.1 --port 8000
python -m kerjaradar check      # headless session check, prints STATUS=...
python -m kerjaradar login      # CLI login fallback; needs DISPLAY (login.sh in the container)
docker compose up -d --build    # on the VM; deploy/update.sh does this with APP_VERSION set
```

No lint command exists. `n8n/*.json` have not been imported into a live n8n yet.

## Layout

`kerjaradar/`: `config.py` (env), `store.py` (sole SQLite writer, migrations in `MIGRATIONS`), `urls.py` (search URL builder/validator), `browser.py` (profile lock, `assert_authenticated`, `li_at` cookie-name check), `collector.py` (returns jobs, never writes), `scoring.py` (score-v1 plus `Job`/`Preferences`), `worker.py` (single thread owning all Playwright objects), `runner.py` (gate, admission 409/429, serial execution, stop rules, cancel, recovery), `session.py` (check, login start/finish, login timeout), `callbacks.py` (allowlist, no redirects, retries), `services.py` (wiring), `api.py` (FastAPI, `create_app`), `models.py` (Pydantic requests). Tests use fakes from `tests/helpers.py`; only `tests/test_collector.py` needs Chromium.

## Invariants

- Manual sign-in only. No auto-apply, messaging, or any LinkedIn write action. No stealth, proxy rotation, CAPTCHA or verification bypass, and no login-free guest-endpoint scraping. On a login or challenge page, stop the run and report `needs_login` / `challenge`.
- Bounded collection: one results page per search, at most 10 results and 5 detail loads, 180 s per search, at most 10 searches per run, one active run at a time, and a minimum interval between runs (`docs/SPEC.md` §8).
- One owner for the browser profile: a run and an interactive login never overlap (profile lock, 409 from the API).
- `jobs.first_seen_at` is written once. "New" means first seen globally in this run; re-running must not resurface old jobs as new.
- A failure in one search must not abort the other searches in a run, except `needs_login` and `challenge`, which stop the run.
- Runs are persisted. Startup marks `queued`/`running` runs `interrupted` and clears stale profile locks.
- UTC timestamps in storage; monotonic timers for limits. Schema changes are transactional migrations with `schema_version` and a DB backup.
- Every `/api` route requires `X-API-Key`; `/health` does not. Callbacks only go to hosts in `CALLBACK_ALLOWED_HOSTS`.
- Never put profile paths, cookies, or session material in logs or API responses.
