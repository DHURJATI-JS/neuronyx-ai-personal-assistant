"""Command line entry point.

    python -m neuronyx                # run the web app (uvicorn, optional TLS)
    python -m neuronyx worker         # run only background workers (scale out)
    python -m neuronyx hash-password  # print an argon2id hash for NYX_ADMIN_PASSWORD_HASH
"""

from __future__ import annotations

import asyncio
import getpass
import importlib
import logging
import sys


def run_server() -> None:
    import uvicorn

    from .config import get_settings

    settings = get_settings()
    options = {
        "host": settings.host,
        "port": settings.port,
        "proxy_headers": settings.trust_proxy_headers,
        "forwarded_allow_ips": "*" if settings.trust_proxy_headers else "127.0.0.1",
        "server_header": False,
        "date_header": False,
        "log_level": "info",
        "ws_max_size": 16 * 1024 * 1024,
    }
    if settings.tls_enabled:
        options["ssl_certfile"] = str(settings.ssl_certfile)
        options["ssl_keyfile"] = str(settings.ssl_keyfile)
    uvicorn.run("neuronyx.main:app", **options)


async def run_worker() -> None:
    from .config import get_settings
    from .core.jobs import WorkerPool
    from .db import init_db
    from .main import SERVICE_MODULES
    from .redisx import get_redis
    from .services.embedding_worker import embed_loop
    from .state import build_state, close_state

    settings = get_settings()
    await init_db()
    await get_redis().ping()
    app_state = build_state(settings)
    for module in SERVICE_MODULES:
        importlib.import_module(f"neuronyx.services.{module}")
    pool = WorkerPool(settings.workers)
    await pool.start(extra_loops=[embed_loop])
    app_state.pool = pool
    logging.getLogger("neuronyx").info("standalone worker running (%d workers)", settings.workers)
    try:
        await asyncio.Event().wait()
    finally:
        await close_state()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "serve":
        run_server()
    elif command == "worker":
        asyncio.run(run_worker())
    elif command == "hash-password":
        from .security.passwords import hash_password

        password = getpass.getpass("password: ")
        print(hash_password(password))
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
