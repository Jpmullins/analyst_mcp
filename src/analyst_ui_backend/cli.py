from __future__ import annotations

import typer

from .config import UIBackendSettings

app = typer.Typer(no_args_is_help=True)


@app.command()
def serve() -> None:
    import uvicorn

    settings = UIBackendSettings()
    uvicorn.run("analyst_ui_backend.api:create_app", factory=True, host=settings.host, port=settings.port)
