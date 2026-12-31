import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from herald.config import HeraldSettings
from herald.providers.telephony import MockTelephonyProvider
from herald.web.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILDER = REPO_ROOT / "scripts" / "build_source_tarball.py"


def run_builder(source_dir: Path, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(BUILDER),
            "--source-dir",
            str(source_dir),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def tar_names(path: Path) -> set[str]:
    with tarfile.open(path, "r:gz") as archive:
        return set(archive.getnames())


def make_client(tmp_path: Path, tarball_path: Path) -> TestClient:
    settings = HeraldSettings(
        secret_key="test-secret-source",
        database_url=f"sqlite:///{tmp_path}/test.db",
        data_dir=tmp_path / "data",
        source_tarball_path=tarball_path,
    )
    telephony = MockTelephonyProvider()
    app = create_app(settings, telephony_factory=lambda: telephony)
    return TestClient(app, follow_redirects=False)


def test_builder_packages_repository_source(tmp_path: Path) -> None:
    output = tmp_path / "source.tar.gz"
    result = run_builder(REPO_ROOT, output)

    assert result.returncode == 0, result.stderr
    names = tar_names(output)
    assert "LICENSE" in names
    assert "pyproject.toml" in names
    assert ".dockerignore" in names
    assert "src/herald/web/app.py" in names


def test_builder_excludes_secret_and_runtime_files(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "src").mkdir(parents=True)
    (source / "deploy").mkdir()
    (source / "data").mkdir()
    (source / ".git").mkdir()
    (source / "LICENSE").write_text("license", encoding="utf-8")
    (source / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (source / ".env").write_text("SECRET=bad", encoding="utf-8")
    (source / ".env.example").write_text("SECRET=placeholder", encoding="utf-8")
    (source / "deploy" / ".env.prod").write_text("SECRET=bad", encoding="utf-8")
    (source / "deploy" / ".env.prod.example").write_text("SECRET=placeholder", encoding="utf-8")
    (source / "data" / "herald.db").write_text("database", encoding="utf-8")
    (source / "secret.pem").write_text("key", encoding="utf-8")
    (source / ".git" / "config").write_text("git-config", encoding="utf-8")

    output = tmp_path / "source.tar.gz"
    result = run_builder(source, output)

    assert result.returncode == 0, result.stderr
    names = tar_names(output)
    assert ".env.example" in names
    assert "deploy/.env.prod.example" in names
    assert ".env" not in names
    assert "deploy/.env.prod" not in names
    assert "data/herald.db" not in names
    assert "secret.pem" not in names
    assert ".git/config" not in names


@pytest.mark.parametrize("missing", ["LICENSE", "src"])
def test_builder_fails_when_required_files_are_missing(tmp_path: Path, missing: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    if missing != "LICENSE":
        (source / "LICENSE").write_text("license", encoding="utf-8")
    (source / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    if missing != "src":
        (source / "src").mkdir()

    result = run_builder(source, tmp_path / "source.tar.gz")

    assert result.returncode != 0
    assert "required source paths missing" in result.stderr


def test_source_tarball_endpoint_is_unauthenticated(tmp_path: Path) -> None:
    tarball = tmp_path / "built-source.tar.gz"
    result = run_builder(REPO_ROOT, tarball)
    assert result.returncode == 0, result.stderr
    client = make_client(tmp_path, tarball)

    response = client.get("/source.tar.gz")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/gzip"
    assert response.headers["content-disposition"] == (
        'attachment; filename="georg-herald-0.1.0-source.tar.gz"'
    )
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        names = set(archive.getnames())
    assert "LICENSE" in names
    assert "pyproject.toml" in names
    assert any(name.startswith("src/") for name in names)


def test_source_tarball_endpoint_returns_404_when_missing(tmp_path: Path) -> None:
    client = make_client(tmp_path, tmp_path / "missing.tar.gz")

    response = client.get("/source.tar.gz")

    assert response.status_code == 404
    assert response.json()["detail"] == "Source tarball is not available in this environment"


def test_login_footer_links_to_source_tarball_not_github(tmp_path: Path) -> None:
    client = make_client(tmp_path, tmp_path / "missing.tar.gz")

    response = client.get("/login")

    assert response.status_code == 200
    assert '<a href="/source.tar.gz" hx-boost="false">Source Code</a>' in response.text
    assert "github.com" not in response.text.lower()
