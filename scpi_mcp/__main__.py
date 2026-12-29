#!/usr/bin/env python
"""Command line entry point: scpi-mcp --config bench.toml"""

import argparse
import logging
import sys
from dataclasses import replace

from . import registry
from .config import LOOPBACK_HOSTS, ConfigError, load
from .server import build_app, build_server
from .session import Bench, InstrumentError

# s to wait for open connections on Ctrl-C before cancelling them
SHUTDOWN_TIMEOUT = 3


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="scpi-mcp", description=__doc__)
    parser.add_argument("-c", "--config", default="bench.toml", help="config file")
    parser.add_argument("--host", help="override [server] host")
    parser.add_argument("--port", type=int, help="override [server] port")
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the config and drivers without starting the server",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )

    try:
        config = load(args.config)
        registry.import_drivers(config.server.modules)
        bench = Bench(config, registry.driver_classes())
    except (ConfigError, InstrumentError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if args.check:
        for instrument in bench.instruments.values():
            print(
                f"{instrument.name}: {instrument.cls.__name__} at "
                f"{instrument.config.address}, {len(instrument.commands())} commands"
            )
        return 0

    import uvicorn

    server = replace(
        config.server,
        host=args.host or config.server.host,
        port=args.port or config.server.port,
    )
    config = replace(config, server=server)
    if server.host not in LOOPBACK_HOSTS and server.token is None:
        if not server.insecure:
            print(
                f"error: refusing to listen on {server.host} without a token, "
                f"set ${server.token_env}",
                file=sys.stderr,
            )
            return 1

    app = build_app(config, build_server(config, bench))
    uvicorn.run(
        app,
        host=server.host,
        port=server.port,
        log_level=server.log_level.lower(),
        # connected clients can keep a connection open, don't wait for it forever
        timeout_graceful_shutdown=SHUTDOWN_TIMEOUT,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
