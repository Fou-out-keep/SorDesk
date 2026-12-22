from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import uvicorn

from .config import ROOT_DIR, config
from .main import app

logger = logging.getLogger("recommend.dual")


async def _serve_both() -> None:
    cert_file = ROOT_DIR / "data" / "certs" / "cert.pem"
    key_file = ROOT_DIR / "data" / "certs" / "key.pem"

    http_cfg = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        log_level="info",
    )
    http_server = uvicorn.Server(http_cfg)
    tasks = [asyncio.create_task(http_server.serve())]

    # Share the EXACT same in-process FastAPI/Portal/ASR/Session instance on LAN HTTPS :8771
    # so mobile browsers unlock microphone + continuous VAD over fast direct LAN (zero DERP lag).
    if cert_file.exists() and key_file.exists():
        https_port = config.port + 1
        https_cfg = uvicorn.Config(
            app,
            host=config.host,
            port=https_port,
            ssl_certfile=str(cert_file),
            ssl_keyfile=str(key_file),
            log_level="warning",
        )
        https_server = uvicorn.Server(https_cfg)
        tasks.append(asyncio.create_task(https_server.serve()))
        logger.info("Dual-listener active: HTTP :%d + LAN HTTPS :%d (single process)", config.port, https_port)

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(_serve_both())
