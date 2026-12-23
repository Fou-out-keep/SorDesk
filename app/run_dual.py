from __future__ import annotations

import uvicorn

from .config import config
from .main import app


def main() -> None:
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
