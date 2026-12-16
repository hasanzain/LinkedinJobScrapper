# CLAUDE.md

Guidance for Claude Code in this repository.

## What this is

KerjaRadar API: a standalone service for a Proxmox container. It searches LinkedIn jobs by keywords + location through a manually logged-in Chromium profile, stores and scores results in SQLite, and exposes an HTTP API that n8n calls. n8n owns scheduling and email. It is a new project, independent of `F:\Hasan\SANDBOX\LinkedinScrapper` (jobradar, considered finished). Copy and adapt code from jobradar where `docs/SPEC.md` §11 says so; never import or mount it.

## Status

Implementation has not started. Present: `docs/SPEC.md` (source of truth: data model, API contract, limits, implementation plan), `docs/n8n.md` (n8n workflows), and draft Docker runtime files (`Dockerfile`, `docker-compose.yml`, `supervisord.conf`, `entrypoint.sh`, `login.sh`, `.env.example`) that already target the planned `kerjaradar` package. `deploy/` holds the VM installer (`install.sh`) and the git-pull auto-updater (`update.sh` + systemd timer), which rely on `/health` reporting `status`, `version` (`APP_VERSION`), `active_run`, and `login_in_progress`. Keep all files LF (`.gitattributes`). Follow the plan in `docs/SPEC.md` §12 in order.

Do not invent commands. After scaffolding, add verified commands here, including how to run a single test. Planned:

```bash
python -m unittest discover -s tests -v
python -m kerjaradar serve --host 0.0.0.0 --port 8000
python -m kerjaradar login      # CLI fallback; needs DISPLAY
python -m kerjaradar check      # headless session check
docker compose up -d --build
```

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
