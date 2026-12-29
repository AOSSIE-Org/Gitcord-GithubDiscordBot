"""Identity CLI output must work when Windows redirects stdout to a pipe."""

import io
import sys
from contextlib import redirect_stdout
from unittest.mock import Mock

import pytest

from ghdcbot import cli
from ghdcbot.config.models import IdentityMapping


@pytest.fixture(params=["cp1252", "utf-8"])
def run_cli(monkeypatch, request):
    monkeypatch.setattr(cli, "load_config", Mock())
    monkeypatch.setattr(cli, "configure_logging", Mock())

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["ghdcbot", "--config", "demo.yaml", *args])
        with io.TextIOWrapper(io.BytesIO(), encoding=request.param) as stream:
            with redirect_stdout(stream):
                cli.main()
            stream.seek(0)
            return stream.read()

    return run


def test_identity_help(run_cli):
    with pytest.raises(SystemExit) as exc:
        run_cli("identity", "--help")
    assert exc.value.code == 0


def test_identity_list(monkeypatch, run_cli):
    storage = Mock()
    storage.list_verified_identity_mappings.return_value = [
        IdentityMapping(discord_user_id="123456789", github_user="octocat")
    ]
    monkeypatch.setattr(cli, "build_adapter", Mock(return_value=storage))

    output = run_cli("identity", "list")

    assert "Discord: 123456789" in output
    assert "GitHub: octocat" in output


def test_verify_link_success(monkeypatch, run_cli):
    service = Mock()
    service.verify_claim.return_value = (True, "bio")
    monkeypatch.setattr(cli, "_build_identity_service", Mock(return_value=(service, None, None)))

    output = run_cli("verify-link", "--discord-user-id", "123456789", "octocat")

    assert "Verified: octocat" in output
    assert "123456789 (found in bio)" in output
