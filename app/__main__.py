from __future__ import annotations

import uvicorn

from app.core.config import get_settings
from app.main import app


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        workers=1,
        access_log=True,
        server_header=False,
        date_header=True,
    )


if __name__ == "__main__":
    main()
