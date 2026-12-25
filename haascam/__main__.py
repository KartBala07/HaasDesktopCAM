"""`uv run python -m haascam`: serve the app on 127.0.0.1:8765."""

from __future__ import annotations

import argparse
import logging

import uvicorn

from .api import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Haas Desktop Mill CAM server (this computer only).")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    print(f"Open http://127.0.0.1:{args.port}")
    # The host is fixed on purpose: there are no accounts, so the app is not exposed to the network.
    uvicorn.run(create_app(), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
