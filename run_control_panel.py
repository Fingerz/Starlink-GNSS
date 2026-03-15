#!/usr/bin/env python3

from __future__ import annotations

import uvicorn

from starlink_console.config import load_paths
from starlink_console.db import Database
from starlink_console.network import resolve_bind_host
from starlink_console.web import create_app


def main() -> None:
    paths = load_paths()
    config = Database(paths).load_config()
    bind_host = resolve_bind_host(config.web_interface, fallback=config.web_host)
    uvicorn.run(
        "starlink_console.web:create_app",
        factory=True,
        host=bind_host,
        port=config.web_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
