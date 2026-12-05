"""Launch the Orange Group Global Intelligence Hub (Uvicorn + auto-open browser after 1.5s)."""

from __future__ import annotations

import argparse
import threading
import webbrowser

import uvicorn

from backend.config_utils import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Orange Group Intelligence Hub locally.")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open default browser")
    parser.add_argument("--host", default=None, help="Override APP_HOST from .env")
    parser.add_argument("--port", type=int, default=None, help="Override APP_PORT from .env")
    args = parser.parse_args()

    settings = load_settings()
    host = args.host or settings.app_host
    port = args.port or settings.app_port
    url = f"http://{host}:{port}"

    if not args.no_browser:
        timer = threading.Timer(1.5, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()

    print(f"[Orange Intel Hub] Starting server at {url} ...")
    uvicorn.run("backend.app:app", host=host, port=port, reload=False, log_level="info")


if __name__ == "__main__":
    main()
