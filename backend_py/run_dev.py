from __future__ import annotations

import uvicorn

from main import app


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8080,
        reload=False,
        timeout_keep_alive=2,
        timeout_graceful_shutdown=10,
        access_log=True,
    )
