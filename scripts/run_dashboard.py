"""Launch the interactive local Job Market Intelligence dashboard."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    os.chdir(REPO_ROOT)
    sys.path.insert(0, str(REPO_ROOT / "src"))
    load_dotenv(REPO_ROOT / ".env")

    from job_market_intel.dashboard.server import serve_dashboard

    parser = argparse.ArgumentParser(description="Run the live Job Market Intelligence dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8505)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    server = serve_dashboard(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"Live dashboard running at {url} (Ctrl+C to stop)")

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard...")
        server.shutdown()


if __name__ == "__main__":
    main()
