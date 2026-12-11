"""Unit tests for the interactive soulseek-mcp-init setup wizard."""

from __future__ import annotations

import stat

from soulseek_mcp.init_cli import run_init_wizard


def test_init_wizard_creates_config_and_credentials_with_custom_inputs(monkeypatch, tmp_path):
    monkeypatch.setattr("soulseek_mcp.init_cli._detect_slskd_bin", lambda: "")
    downloads_dir = tmp_path / "Music" / "Downloads"
    shares_dir = tmp_path / "Music" / "Uploads"
    app_dir = tmp_path / "slskd_app"
    creds_path = tmp_path / "Music" / "my-slskd-creds.txt"

    answers = iter(
        [
            "my_new_slsk_user",  # Soulseek username
            "50311",  # listen port
            str(downloads_dir),  # downloads dir
            str(shares_dir),  # shares dir
            str(app_dir),  # slskd app dir
            "/usr/local/bin/slskd",  # slskd bin
            "admin_ui",  # web ui user
            str(creds_path),  # credentials backup file
        ]
    )
    secrets_answers = iter(["my_slsk_secret", "my_web_secret"])
    printed: list[str] = []

    res = run_init_wizard(
        input_fn=lambda _: next(answers),
        secret_fn=lambda _: next(secrets_answers),
        print_fn=printed.append,
        project_dir=tmp_path,
    )

    assert res.config_path == app_dir / "slskd.yml"
    assert res.credentials_path == creds_path
    assert res.config_path.is_file()
    assert creds_path.is_file()
    assert downloads_dir.is_dir()
    assert shares_dir.is_dir()

    # Check chmod 600 on both sensitive files
    assert stat.S_IMODE(res.config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(creds_path.stat().st_mode) == 0o600

    yml = res.config_path.read_text(encoding="utf-8")
    assert "username: my_new_slsk_user" in yml
    assert "password: my_slsk_secret" in yml
    assert "listen_port: 50311" in yml
    assert f"downloads: {downloads_dir}" in yml
    assert f"- {shares_dir}" in yml
    assert "username: admin_ui" in yml
    assert "password: my_web_secret" in yml

    creds = creds_path.read_text(encoding="utf-8")
    assert "my_new_slsk_user" in creds
    assert "my_slsk_secret" in creds
    assert "admin_ui" in creds
    assert "my_web_secret" in creds

    full_output = "\n".join(printed)
    assert "PLEASE SAVE YOUR CREDENTIALS" in full_output
    assert str(creds_path) in full_output
    assert res.mcp_config_snippet["mcpServers"]["soulseek"]["env"]["SLSKD_AUTO_START"] == "true"


def test_init_wizard_supports_skip_credentials_and_auto_generated_passwords(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("soulseek_mcp.init_cli._detect_slskd_bin", lambda: "")
    downloads_dir = tmp_path / "dl"
    app_dir = tmp_path / "app"

    answers = iter(
        [
            "",  # auto-generated Soulseek username
            "",  # default port
            str(downloads_dir),
            "",  # default shares = downloads
            str(app_dir),
            "",  # no local bin (remote/Docker mode)
            "",  # default web user
            "skip",  # skip credentials txt
        ]
    )
    secrets_answers = iter(["", ""])  # auto-generate both passwords
    printed: list[str] = []

    res = run_init_wizard(
        input_fn=lambda _: next(answers),
        secret_fn=lambda _: next(secrets_answers),
        print_fn=printed.append,
        project_dir=tmp_path,
    )

    assert res.slsk_username.startswith("slskmcp_")
    assert res.web_username == "slskd"
    assert res.credentials_path is None
    assert res.mcp_config_snippet["mcpServers"]["soulseek"]["env"]["SLSKD_AUTO_START"] == "false"
    assert any("record the passwords above" in line for line in printed)
