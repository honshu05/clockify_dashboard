#!/usr/bin/env python3
"""Entry point for Terranix Clockify Local Mac App.

Uses `pywebview` (native macOS WebView window) if installed; otherwise falls back cleanly
to opening the local Data Hub in the default browser with zero separate config.
"""

from __future__ import annotations

import os
import sys
import threading
import webbrowser
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE_ROOT))

from desktop_app import APP_NAME
from desktop_app.app_server import create_server


def main() -> None:
    os.chdir(WORKSPACE_ROOT)
    server, state, port = create_server(WORKSPACE_ROOT)
    url = f"http://127.0.0.1:{port}/"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    print(f"{APP_NAME} running at {url}")
    try:
        import webview  # type: ignore

        webview.create_window(
            APP_NAME,
            url,
            width=1280,
            height=840,
            min_size=(960, 640),
        )
        webview.start()
    except ImportError:
        print("Note: `pywebview` not installed — opening in browser. Close with Ctrl+C.")
        try:
            webbrowser.open(url)
        except Exception:
            pass
        try:
            server_thread.join()
        except KeyboardInterrupt:
            pass
    finally:
        state.db.close_db()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
