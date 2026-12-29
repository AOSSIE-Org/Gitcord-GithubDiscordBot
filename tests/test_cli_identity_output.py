"""Identity CLI output must work when Windows redirects stdout to a pipe."""

import io
import sys
from contextlib import redirect_stdout
from unittest.mock import Mock

import pytest

from ghdcbot import cli
from ghdcbot.config.models import IdentityMapping


@pytest.fixture(params=["cp1252", "utf-8"])
def stdout_encoding(request):
    return request.param


@pytest.fixture
def run_cli(monkeypatch, stdout_encoding):
    monkeypatch.setattr(cli, "load_config", Mock())
    monkeypatch.setattr(cli, "configure_logging", Mock())

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["ghdcbot", "--config", "demo.yaml", *args])
        with io.TextIOWrapper(io.BytesIO(), encoding=stdout_encoding) as stream:
            with redirect_stdout(stream):
                cli.main()
            stream.seek(0)
            return stream.read()

    return run


def test_identity_help(run_cli):
    with pytest.raises(SystemExit) as exc:
        run_cli("identity", "--help")
    assert exc.value.code == 0


def test_identity_list(monkeypatch, run_cli, stdout_encoding):
    storage = Mock()
    storage.list_verified_identity_mappings.return_value = [
        IdentityMapping(discord_user_id="user-雪", github_user="testuser"),
        IdentityMapping(discord_user_id="123456789", github_user="octocat"),
    ]
    monkeypatch.setattr(cli, "build_adapter", Mock(return_value=storage))

    output = run_cli("identity", "list")

    expected_id = r"user-\u96ea" if stdout_encoding == "cp1252" else "user-雪"
    assert f"Discord: {expected_id}  <->  GitHub: testuser" in output
    assert "Discord: 123456789  <->  GitHub: octocat" in output


@pytest.mark.parametrize("location", ["bio", "gist:abc:café-雪.txt"])
def test_verify_link_success(monkeypatch, run_cli, stdout_encoding, location):
    service = Mock()
    service.verify_claim.return_value = (True, location)
    monkeypatch.setattr(cli, "_build_identity_service", Mock(return_value=(service, None, None)))

    output = run_cli("verify-link", "--discord-user-id", "123456789", "octocat")

    expected = location.replace("雪", r"\u96ea") if stdout_encoding == "cp1252" else location
    assert f"Verified: octocat <-> 123456789 (found in {expected})" in output
