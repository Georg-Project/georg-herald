from fastapi import FastAPI

from herald import __version__
from herald.config import HeraldSettings


def create_app(settings: HeraldSettings | None = None) -> FastAPI:
    app_settings = settings or HeraldSettings()
    app = FastAPI(title="Herald", version=__version__)
    app.state.settings = app_settings

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__, "mode": app_settings.mode}

    return app
