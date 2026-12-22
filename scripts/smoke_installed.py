#!/usr/bin/env python3
"""Install a built LocalDrop wheel in a clean virtualenv and smoke-test it.

Runs only against the installed distribution: the working directory for every
check is a temporary directory outside the repository, so missing package data
or source-tree imports fail loudly. Uses only the standard library and works on
Linux, Windows and macOS.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import venv
from pathlib import Path
from typing import Any

STARTUP_TIMEOUT_SECONDS = 30.0

STATIC_CHECKS = (
    ("/static/css/app.css", "text/css", "--bg:"),
    ("/static/js/app.js", "javascript", "use strict"),
    ("/static/favicon.svg", "image/svg+xml", "<svg"),
)


class SmokeError(RuntimeError):
    """A smoke check failed."""


def locate_wheel(argument: str | None) -> Path:
    if argument:
        wheel = Path(argument).resolve()
    else:
        wheels = sorted(Path("dist").glob("localdrop-*.whl"))
        if len(wheels) != 1:
            raise SmokeError(f"expected one wheel in dist/, found {len(wheels)}")
        wheel = wheels[0].resolve()
    if not wheel.is_file() or wheel.suffix != ".whl":
        raise SmokeError(f"wheel not found: {wheel}")
    return wheel


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
        env.pop(name, None)
    env["PYTHONNOUSERSITE"] = "1"
    if extra:
        env.update(extra)
    return env


def run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float = 300.0,
) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        raise SmokeError(
            f"command failed ({result.returncode}): {' '.join(command)}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout.strip()


def fetch(url: str, *, timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            headers = {key.lower(): value for key, value in response.headers.items()}
            return response.status, headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {}, exc.read()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def wait_for_health(
    base_url: str,
    process: subprocess.Popen[str],
    server_log: Path,
) -> dict[str, Any]:
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    last_error = "no response"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SmokeError(
                f"server exited early with code {process.returncode}\n"
                f"server log:\n{server_log.read_text(encoding='utf-8', errors='replace')}"
            )
        try:
            status, _, body = fetch(f"{base_url}/api/health", timeout=2.0)
            if status == 200:
                payload = json.loads(body)
                if payload.get("status") == "ok":
                    return payload
            last_error = f"HTTP {status}"
        except (OSError, TimeoutError, ValueError) as exc:
            last_error = str(exc)
        time.sleep(0.2)
    raise SmokeError(
        f"server did not become healthy within {STARTUP_TIMEOUT_SECONDS:.0f}s "
        f"({last_error})\nserver log:\n"
        f"{server_log.read_text(encoding='utf-8', errors='replace')}"
    )


def smoke(work_dir: Path, wheel: Path) -> None:
    env = clean_env()
    venv_dir = work_dir / "venv"
    print(f"Creating clean virtualenv: {venv_dir}")
    venv.EnvBuilder(with_pip=True).create(venv_dir)
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    print(f"Installing {wheel.name} with dependencies")
    run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            str(wheel),
        ],
        cwd=work_dir,
        env=env,
    )

    # Import must resolve inside the clean venv, not the source checkout.
    module_file = run(
        [str(python), "-c", "import localdrop; print(localdrop.__file__)"],
        cwd=work_dir,
        env=env,
    )
    installed = Path(module_file).resolve()
    if not installed.is_relative_to(venv_dir.resolve()):
        raise SmokeError(f"localdrop imported from outside the clean venv: {installed}")

    expected_version = run(
        [str(python), "-c", "import localdrop; print(localdrop.__version__)"],
        cwd=work_dir,
        env=env,
    )

    console_script = shutil.which("localdrop", path=str(python.parent))
    if console_script is None:
        raise SmokeError(f"console script 'localdrop' not found in {python.parent}")

    for args in ([console_script, "--version"], [str(python), "-m", "localdrop", "--version"]):
        output = run(args, cwd=work_dir, env=env)
        if output != f"LocalDrop {expected_version}":
            raise SmokeError(f"unexpected version output from {args}: {output!r}")

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    server_log = work_dir / "server.log"
    server_env = clean_env(
        {
            "LOCALDROP_HOST": "127.0.0.1",
            "LOCALDROP_PORT": str(port),
            "LOCALDROP_MDNS": "false",
            "LOCALDROP_LOG_LEVEL": "WARNING",
        }
    )
    print(f"Starting installed server on {base_url}")
    logging_file = server_log.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [
            console_script,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-mdns",
            "--log-level",
            "warning",
        ],
        cwd=work_dir,
        env=server_env,
        stdout=logging_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    logging_file.close()
    try:
        health = wait_for_health(base_url, process, server_log)
        if health.get("version") != expected_version:
            raise SmokeError(
                f"health version {health.get('version')!r} != {expected_version!r}"
            )
        if health.get("service") != "LocalDrop":
            raise SmokeError(f"unexpected service name: {health.get('service')!r}")

        status, headers, body = fetch(f"{base_url}/")
        if status != 200 or b"LocalDrop" not in body or b"/static/css/app.css" not in body:
            raise SmokeError("dashboard was not served correctly at /")
        if not headers.get("content-security-policy", "").startswith("default-src 'self'"):
            raise SmokeError("dashboard response is missing the CSP header")

        for path, content_type, marker in STATIC_CHECKS:
            status, headers, body = fetch(f"{base_url}{path}")
            if status != 200:
                raise SmokeError(f"{path} returned HTTP {status}")
            if content_type not in headers.get("content-type", ""):
                raise SmokeError(f"{path} content-type was {headers.get('content-type')!r}")
            if marker.encode("utf-8") not in body:
                raise SmokeError(f"{path} is missing expected content marker {marker!r}")
    except Exception as exc:
        terminate(process)
        if isinstance(exc, SmokeError):
            raise
        raise SmokeError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        terminate(process)
    print("Stopping installed server")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "wheel",
        nargs="?",
        help="path to a built wheel (default: the single wheel in ./dist)",
    )
    args = parser.parse_args(argv)
    try:
        wheel = locate_wheel(args.wheel)
        with tempfile.TemporaryDirectory(prefix="localdrop-smoke-") as directory:
            smoke(Path(directory), wheel)
    except SmokeError as exc:
        print(f"smoke test failed: {exc}", file=sys.stderr)
        return 1
    print("Installed wheel smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
