"""Entry point: `python -m order_desk.main` or the `order-desk` command."""

import argparse
import logging
import sys

import uvicorn

from order_desk.app import create_app
from order_desk.auth import ConfigError, check_bind


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="order-desk")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        app = create_app()
        check_bind(app.state.settings, args.host)
    except ConfigError as exc:
        print(f"order-desk: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
