"""CLI entrypoint for Voice Support Proxy."""

from __future__ import annotations

import argparse
import logging
import os

from aiohttp import web

from .config import ConfigStore
from .mdns import Advertiser
from .server import build_app

_LOGGER = logging.getLogger(__name__)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="voice-support-proxy",
        description="Transparent Voice Support proxy that submits wake-word clips to WakeWordStudio",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("PROXY_CONFIG", "/config/config.yaml"),
        help="Path to config YAML file (default: $PROXY_CONFIG or /config/config.yaml)",
    )
    parser.add_argument("--host", default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--upstream-url", default=None, help="Upstream Voice Support URL override")
    parser.add_argument("--log-level", default=None, help="Log level override")
    mdns_group = parser.add_mutually_exclusive_group()
    mdns_group.add_argument("--mdns", action="store_true", help="Enable mDNS advertisement")
    mdns_group.add_argument("--no-mdns", action="store_true", help="Disable mDNS advertisement")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Start the Voice Support Proxy HTTP/WebSocket server."""
    args = _parse_args(argv)

    env = dict(os.environ)
    if args.host is not None:
        env["LISTEN_HOST"] = args.host
    if args.port is not None:
        env["LISTEN_PORT"] = str(args.port)
    if args.upstream_url is not None:
        env["UPSTREAM_URL"] = args.upstream_url
    if args.log_level is not None:
        env["LOG_LEVEL"] = args.log_level
    if args.mdns:
        env["ENABLE_MDNS"] = "true"
    elif args.no_mdns:
        env["ENABLE_MDNS"] = "false"

    config_store = ConfigStore(config_path=args.config, env=env)
    cfg = config_store.current

    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    _LOGGER.info(
        "Starting Voice Support Proxy on %s:%d -> upstream %s",
        cfg.listen_host,
        cfg.listen_port,
        cfg.upstream_url,
    )

    app = build_app(config_store)

    if cfg.enable_mdns:
        advertiser = Advertiser(port=cfg.listen_port, name=cfg.mdns_name)

        async def _start_mdns(_app: web.Application) -> None:
            await advertiser.start()

        async def _stop_mdns(_app: web.Application) -> None:
            await advertiser.stop()

        app.on_startup.append(_start_mdns)
        app.on_cleanup.append(_stop_mdns)

    web.run_app(app, host=cfg.listen_host, port=cfg.listen_port, print=None)


if __name__ == "__main__":
    main()
