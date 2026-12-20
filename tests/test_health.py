from fastapi.testclient import TestClient

from herald.config import HeraldSettings
from herald.web.app import create_app


def test_healthz_boots_standalone_without_platform_env(monkeypatch, tmp_path) -> None:
    for key in (
        "HERALD_PLATFORM_OIDC_ISSUER",
        "HERALD_PLATFORM_OIDC_CLIENT_ID",
        "HERALD_PLATFORM_OIDC_CLIENT_SECRET",
        "HERALD_PLATFORM_ORG_ID",
        "HERALD_PLATFORM_API_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    client = TestClient(
        create_app(
            HeraldSettings(
                secret_key="test-secret",
                database_url=f"sqlite:///{tmp_path}/test.db",
                data_dir=tmp_path / "data",
            )
        )
    )
    response = client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["version"] == "0.1.0"
    assert data["mode"] == "standalone"
    assert data["idle_safe"] is True
    assert data["active_blasts"] == 0
    assert data["in_flight_recipients"] == 0
