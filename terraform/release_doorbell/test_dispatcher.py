"""Behavior of the release doorbell dispatcher through its handler."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import dispatcher

REPOSITORY = "WebbPulse/Standupless"
KEY_PARAMETER = "/artifacts-shared/release-doorbell/app-private-key"
CLIENT_ID = "Iv23liExample"
INSTALLATION_TOKEN = "installation-token"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_KEY_PEM = PRIVATE_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
).decode()

INSTALLATION = ("GET", "/repos/WebbPulse/.github/installation")
TOKENS = ("POST", "/app/installations/42/access_tokens")
DISPATCH = (
    "POST",
    "/repos/WebbPulse/.github/actions/workflows/promote-hub.yml/dispatches",
)


@dataclass
class Call:
    """One request sent to GitHub."""

    host: str
    route: tuple[str, str]
    body: object
    authorization: str


@dataclass
class FakeGitHub:
    """Stands in for GitHub and SSM, and records every request."""

    calls: list[Call] = field(default_factory=list)
    answers: dict[tuple[str, str], tuple[int, bytes]] = field(
        default_factory=lambda: {
            INSTALLATION: (200, b'{"id": 42}'),
            TOKENS: (201, json.dumps({"token": INSTALLATION_TOKEN}).encode()),
            DISPATCH: (204, b""),
        }
    )

    def get_parameter(self, **request: object) -> dict[str, dict[str, str]]:
        """Answer the App's private key."""
        assert request == {"Name": KEY_PARAMETER, "WithDecryption": True}
        return {"Parameter": {"Value": PRIVATE_KEY_PEM}}


class FakeResponse:
    """One answer from GitHub."""

    def __init__(self, status: int, body: bytes) -> None:
        """Hold the answer."""
        self.status = status
        self._body = body

    def read(self) -> bytes:
        """Answer the body."""
        return self._body


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """Configure the dispatcher against the fake."""
    fake = FakeGitHub()

    class Connection:
        """Stands in for one HTTPS connection."""

        def __init__(self, host: str, timeout: int) -> None:
            """Remember the host."""
            assert timeout > 0
            self.host = host

        def request(
            self, method: str, path: str, body: str | None, headers: dict[str, str]
        ) -> None:
            """Record the request."""
            self.route = (method, path)
            fake.calls.append(
                Call(
                    self.host,
                    self.route,
                    None if body is None else json.loads(body),
                    headers["Authorization"],
                )
            )

        def getresponse(self) -> FakeResponse:
            """Answer the recorded request."""
            return FakeResponse(*fake.answers[self.route])

        def close(self) -> None:
            """Close nothing."""

    monkeypatch.setenv("APP_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("PRIVATE_KEY_PARAMETER", KEY_PARAMETER)
    monkeypatch.setenv("REPOSITORIES", json.dumps([REPOSITORY]))
    monkeypatch.setattr(dispatcher.boto3, "client", lambda *_args, **_kwargs: fake)
    monkeypatch.setattr(dispatcher.http.client, "HTTPSConnection", Connection)
    dispatcher.settings.cache_clear()
    dispatcher.ssm_client.cache_clear()
    return fake


def queued(message: object) -> dispatcher.SqsEvent:
    """Build the invocation for one queued message."""
    return {"Records": [{"body": json.dumps(message)}]}


def test_dispatches_exactly_one_workflow_run(github: FakeGitHub) -> None:
    """The three requests carry the narrow token scope, main and the repository only."""
    dispatcher.handler(queued({"repository": REPOSITORY}), None)
    assert [(call.host, call.route, call.body) for call in github.calls] == [
        ("api.github.com", INSTALLATION, None),
        (
            "api.github.com",
            TOKENS,
            {"repositories": [".github"], "permissions": {"actions": "write"}},
        ),
        ("api.github.com", DISPATCH, {"ref": "main", "inputs": {"repository": REPOSITORY}}),
    ]
    assert github.calls[2].authorization == f"Bearer {INSTALLATION_TOKEN}"


def test_extra_message_fields_never_reach_github(github: FakeGitHub) -> None:
    """A ref or commit in the message changes nothing."""
    dispatcher.handler(queued({"repository": REPOSITORY, "ref": "evil", "sha": "0" * 40}), None)
    assert github.calls[2].body == {"ref": "main", "inputs": {"repository": REPOSITORY}}


def test_app_token_is_signed_and_short_lived(github: FakeGitHub) -> None:
    """The App identifies itself with a valid RS256 token under GitHub's ten minute limit."""
    dispatcher.handler(queued({"repository": REPOSITORY}), None)
    token = github.calls[0].authorization.removeprefix("Bearer ")
    claims = jwt.decode(token, PRIVATE_KEY.public_key(), algorithms=["RS256"])
    assert claims["iss"] == CLIENT_ID
    assert claims["exp"] - claims["iat"] <= 600


@pytest.mark.parametrize(
    "message",
    [
        {"repository": "WebbPulse/WebbPulse-Platform"},
        {"repository": [REPOSITORY]},
        {"repository": None},
        {},
        [REPOSITORY],
        REPOSITORY,
    ],
)
def test_repository_outside_the_allowlist_never_reaches_github(
    github: FakeGitHub, message: object
) -> None:
    """The allowlist is checked again before any call."""
    with pytest.raises(dispatcher.DispatchError):
        dispatcher.handler(queued(message), None)
    assert github.calls == []


def test_missing_client_id_fails_before_any_call(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until the App exists every message fails and is parked."""
    monkeypatch.setenv("APP_CLIENT_ID", "")
    dispatcher.settings.cache_clear()
    with pytest.raises(dispatcher.DispatchError):
        dispatcher.handler(queued({"repository": REPOSITORY}), None)
    assert github.calls == []


@pytest.mark.parametrize("route", [INSTALLATION, TOKENS, DISPATCH])
def test_github_refusal_is_raised_without_its_answer(
    github: FakeGitHub, route: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """A refusal fails the message, and nothing GitHub answered is repeated."""
    caplog.set_level(logging.DEBUG)
    github.answers[route] = (403, b'{"message": "answer-marker"}')
    with pytest.raises(dispatcher.DispatchError) as raised:
        dispatcher.handler(queued({"repository": REPOSITORY}), None)
    assert "403" in str(raised.value)
    assert "answer-marker" not in str(raised.value) + caplog.text


@pytest.mark.parametrize(
    ("route", "answer"), [(INSTALLATION, b"{}"), (TOKENS, b"{}"), (TOKENS, b"[]")]
)
def test_incomplete_answer_is_raised(
    github: FakeGitHub, route: tuple[str, str], answer: bytes
) -> None:
    """An answer without the installation or the token fails the message."""
    github.answers[route] = (200, answer)
    with pytest.raises(dispatcher.DispatchError):
        dispatcher.handler(queued({"repository": REPOSITORY}), None)
    assert DISPATCH not in [call.route for call in github.calls]


def test_logs_hold_no_token(github: FakeGitHub, caplog: pytest.LogCaptureFixture) -> None:
    """A successful dispatch logs the repository and no credential."""
    caplog.set_level(logging.DEBUG)
    dispatcher.handler(queued({"repository": REPOSITORY}), None)
    assert REPOSITORY in caplog.text
    for call in github.calls:
        assert call.authorization.removeprefix("Bearer ") not in caplog.text
