"""End-to-end tests for deploy/idle-watchdog.sh using mocked commands."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "deploy" / "idle-watchdog.sh"


@pytest.fixture()
def watchdog_env(tmp_path: Path) -> dict:
    """Set up a controlled environment for the watchdog script."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_file = tmp_path / "state" / "idle.count"
    uptime_file = tmp_path / "uptime"
    uptime_file.write_text("10000.0 10000.0\n")
    shutdown_log = tmp_path / "shutdown.log"
    control = tmp_path / "docker.exit"
    control.write_text("0")  # 0 = idle-safe, 1 = busy/error

    docker_fake = bin_dir / "docker"
    docker_fake.write_text(
        "#!/bin/sh\n"
        "# Fake docker: exit code controlled by the docker.exit file.\n"
        f'exit "$(cat {control})"\n'
    )
    docker_fake.chmod(docker_fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    curl_fake = bin_dir / "curl"
    curl_fake.write_text(
        "#!/bin/sh\n"
        "# Fake curl: emits healthz JSON controlled by the curl.mode file.\n"
        f'mode=$(cat {tmp_path / "curl.mode"} 2>/dev/null || echo idle)\n'
        'case "$mode" in\n'
        "  idle) printf '{\\n  \"idle_safe\": true\\n}\\n' ;;\n"
        "  busy) printf '{\"idle_safe\": false}\\n' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    curl_fake.chmod(curl_fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HERALD_IDLE_STATE_FILE": str(state_file),
            "HERALD_IDLE_UPTIME_FILE": str(uptime_file),
            "HERALD_COMPOSE_DIR": str(tmp_path),
            "HERALD_IDLE_SHUTDOWN_COMMAND": f"echo shutdown >> {shutdown_log}",
            "HERALD_IDLE_REQUIRED_CHECKS": "3",
        }
    )
    return {
        "env": env,
        "control": control,
        "curl_mode": tmp_path / "curl.mode",
        "state_file": state_file,
        "uptime_file": uptime_file,
        "shutdown_log": shutdown_log,
    }


def run_watchdog(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def shutdown_count(log: Path) -> int:
    if not log.exists():
        return 0
    return len([line for line in log.read_text().splitlines() if line.strip()])


def state_value(state_file: Path) -> int:
    return int(state_file.read_text().strip()) if state_file.exists() else -1


def test_shell_syntax_check_passes() -> None:
    result = subprocess.run(["sh", "-n", str(SCRIPT)], capture_output=True, check=False)
    assert result.returncode == 0


def test_busy_check_resets_counter_and_never_shuts_down(watchdog_env: dict) -> None:
    watchdog_env["state_file"].parent.mkdir(parents=True, exist_ok=True)
    watchdog_env["state_file"].write_text("2")
    watchdog_env["control"].write_text("1")  # busy/error

    result = run_watchdog(watchdog_env["env"])

    assert result.returncode == 0, result.stderr
    assert state_value(watchdog_env["state_file"]) == 0
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_min_uptime_guard_blocks_shutdown_even_when_idle(watchdog_env: dict) -> None:
    watchdog_env["uptime_file"].write_text("100.0 100.0\n")  # below 600s default
    watchdog_env["env"]["HERALD_IDLE_REQUIRED_CHECKS"] = "1"

    result = run_watchdog(watchdog_env["env"])

    assert result.returncode == 0, result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0
    assert "uptime" in result.stderr


def test_consecutive_idle_checks_invoke_shutdown_exactly_once(watchdog_env: dict) -> None:
    for _ in range(2):
        result = run_watchdog(watchdog_env["env"])
        assert result.returncode == 0, result.stderr
        assert shutdown_count(watchdog_env["shutdown_log"]) == 0

    result = run_watchdog(watchdog_env["env"])
    assert result.returncode == 0, result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 1

    # Counter was reset after shutdown, so further runs do not shut down again.
    result = run_watchdog(watchdog_env["env"])
    assert result.returncode == 0, result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 1


def test_busy_gap_between_idle_checks_prevents_threshold(watchdog_env: dict) -> None:
    run_watchdog(watchdog_env["env"])
    run_watchdog(watchdog_env["env"])
    assert state_value(watchdog_env["state_file"]) == 2

    watchdog_env["control"].write_text("1")
    run_watchdog(watchdog_env["env"])
    assert state_value(watchdog_env["state_file"]) == 0

    watchdog_env["control"].write_text("0")
    run_watchdog(watchdog_env["env"])
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_missing_shutdown_command_is_fail_safe(watchdog_env: dict) -> None:
    env = dict(watchdog_env["env"])
    del env["HERALD_IDLE_SHUTDOWN_COMMAND"]

    for _ in range(3):
        result = run_watchdog(env)

    assert result.returncode == 0, result.stderr
    assert "fail-safe" in result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_dry_run_does_not_execute_shutdown(watchdog_env: dict) -> None:
    for _ in range(2):
        run_watchdog(watchdog_env["env"], "--dry-run")
    result = run_watchdog(watchdog_env["env"], "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "dry-run: would execute" in result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_dry_run_env_var(watchdog_env: dict) -> None:
    watchdog_env["env"]["HERALD_IDLE_DRY_RUN"] = "1"
    for _ in range(3):
        result = run_watchdog(watchdog_env["env"])

    assert result.returncode == 0, result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_healthz_url_mode_idle(watchdog_env: dict) -> None:
    watchdog_env["env"]["HERALD_IDLE_HEALTHZ_URL"] = "http://127.0.0.1:8000/healthz"
    watchdog_env["control"].write_text("1")  # docker must not be consulted

    for _ in range(3):
        result = run_watchdog(watchdog_env["env"])

    assert result.returncode == 0, result.stderr
    assert shutdown_count(watchdog_env["shutdown_log"]) == 1


def test_healthz_url_mode_busy_resets(watchdog_env: dict) -> None:
    watchdog_env["env"]["HERALD_IDLE_HEALTHZ_URL"] = "http://127.0.0.1:8000/healthz"
    watchdog_env["curl_mode"].write_text("busy")

    result = run_watchdog(watchdog_env["env"])

    assert result.returncode == 0, result.stderr
    assert state_value(watchdog_env["state_file"]) == 0
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_check_error_resets_counter(watchdog_env: dict) -> None:
    watchdog_env["env"]["HERALD_IDLE_HEALTHZ_URL"] = "http://127.0.0.1:8000/healthz"
    watchdog_env["curl_mode"].write_text("error")  # curl exits nonzero
    watchdog_env["state_file"].parent.mkdir(parents=True, exist_ok=True)
    watchdog_env["state_file"].write_text("2")

    result = run_watchdog(watchdog_env["env"])

    assert result.returncode == 0, result.stderr
    assert state_value(watchdog_env["state_file"]) == 0
    assert shutdown_count(watchdog_env["shutdown_log"]) == 0


def test_unknown_argument_rejected(watchdog_env: dict) -> None:
    result = run_watchdog(watchdog_env["env"], "--bogus")
    assert result.returncode == 2
