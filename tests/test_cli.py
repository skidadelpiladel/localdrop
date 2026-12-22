"""CLI entry point: argument and environment wiring without starting a server."""

from __future__ import annotations

import pytest

from localdrop.__main__ import main


def test_cli_rejects_invalid_port(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--port", "0"]) == 2
    assert "configuration error" in capsys.readouterr().err


def test_cli_reports_invalid_environment(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALDROP_PORT", "nope")
    assert main([]) == 2
    assert "LOCALDROP_PORT" in capsys.readouterr().err


def test_cli_passes_overrides_to_server_app(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr("localdrop.__main__.uvicorn.run", fake_run)
    code = main(
        [
            "--host",
            "0.0.0.0",
            "--port",
            "9123",
            "--no-mdns",
            "--log-level",
            "debug",
            "--log-format",
            "text",
            "--trusted-host",
            "drop.local",
            "--trusted-host",
            "192.168.1.20",
        ]
    )

    assert code == 0
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9123
    assert captured["log_config"] is None
    settings = captured["app"].state.localdrop.settings  # type: ignore[attr-defined]
    assert settings.mdns_enabled is False
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "text"
    assert settings.trusted_hosts == ("drop.local", "192.168.1.20")


def test_version_flag_exits_cleanly() -> None:
    with pytest.raises(SystemExit) as info:
        main(["--version"])
    assert info.value.code == 0
