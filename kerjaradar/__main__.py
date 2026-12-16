"""python -m kerjaradar {serve|login|check}"""

from __future__ import annotations

import argparse
import logging
import sys

from .browser import BrowserProfileBusy, BrowserSession
from .config import LINKEDIN_LOGIN_URL, Config, ConfigError
from .session import check_page
from .store import Store


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    config = Config.from_env()
    app = create_app(config)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", access_log=False)
    return 0


def _check(config: Config, store: Store) -> str:
    with BrowserSession(config.profile_dir, headless=True) as browser:
        if not browser.has_linkedin_session():
            state = "needs_login"
        else:
            page = browser.new_page()
            state = check_page(page, timeout_ms=config.page_timeout_ms)
    store.set_session_state(state, "checked from the CLI")
    return state


def cmd_check(_: argparse.Namespace) -> int:
    config = Config.from_env(require_api_key=False)
    with Store(config.db_path) as store:
        try:
            state = _check(config, store)
        except BrowserProfileBusy:
            print("STATUS=profile_busy")
            return 3
    print(f"STATUS={state}")
    return 0 if state == "authenticated" else 2


def cmd_login(_: argparse.Namespace) -> int:
    config = Config.from_env(require_api_key=False)
    try:
        with BrowserSession(config.profile_dir, headless=False) as browser:
            page = browser.first_page()
            page.goto(LINKEDIN_LOGIN_URL, wait_until="domcontentloaded")
            print("Chromium terbuka di layar virtual. Login lewat noVNC, lalu tekan Enter di sini.")
            try:
                input()
            except EOFError:
                pass
    except BrowserProfileBusy:
        print("STATUS=profile_busy (run atau login lain sedang memakai profil)")
        return 3
    with Store(config.db_path) as store:
        state = _check(config, store)
    print(f"STATUS={state}")
    return 0 if state == "authenticated" else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m kerjaradar")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the HTTP API")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=cmd_serve)
    login = commands.add_parser("login", help="open a headed browser for manual login (needs DISPLAY)")
    login.set_defaults(func=cmd_login)
    check = commands.add_parser("check", help="headless LinkedIn session check")
    check.set_defaults(func=cmd_check)
    args = parser.parse_args(argv)
    _configure_logging()
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"Konfigurasi salah: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
