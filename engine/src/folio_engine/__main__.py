"""Entry point: `folio-engine --port 0` prints the chosen port on stdout."""

import argparse
import logging
import os
import socket
import sys


def main() -> None:
    # BabelDOC isolates font subsetting and PDF saves in subprocesses.
    from multiprocessing import freeze_support

    freeze_support()
    parser = argparse.ArgumentParser(prog="folio-engine")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data-dir")
    parser.add_argument("--selfcheck", action="store_true",
                        help="import everything translation needs, then exit (for release builds)")
    args = parser.parse_args()
    if args.selfcheck:
        from .selfcheck import run

        sys.exit(run())
    if args.data_dir:
        os.environ["FOLIO_DATA_DIR"] = args.data_dir

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stderr)

    # Its warnings quote paragraphs of the book.
    logging.getLogger("babeldoc").setLevel(logging.ERROR)

    import uvicorn

    from .server import app

    sock = socket.socket()
    sock.bind(("127.0.0.1", args.port))
    port = sock.getsockname()[1]
    # The Tauri side reads this line to learn where to connect.
    print(f"FOLIO_ENGINE_PORT={port}", flush=True)
    config = uvicorn.Config(app, log_level="warning", ws_ping_interval=20)
    server = uvicorn.Server(config)
    server.run(sockets=[sock])


if __name__ == "__main__":
    main()
