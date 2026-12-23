"""`python -m athena_browser`: start the service."""

from __future__ import annotations

import logging

import uvicorn

from .app import from_env

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    app, port = from_env()
    uvicorn.run(app, host="0.0.0.0", port=port, access_log=False)  # noqa: S104 - reachable on its own compose network only
