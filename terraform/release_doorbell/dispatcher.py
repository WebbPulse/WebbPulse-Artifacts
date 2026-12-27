"""Release doorbell dispatcher: starts ``promote-hub.yml`` for one enrolled repository.

It reads one queued repository name, mints an installation token that can only write Actions on
``WebbPulse/.github``, and dispatches the workflow on ``main``. The workflow, not this function,
decides whether anything is released. A failure is raised so the queue retries it and then parks
it on the dead letter queue.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

import boto3
import jwt
from botocore.config import Config

if TYPE_CHECKING:
    from collections.abc import Mapping

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

GITHUB_HOST = "api.github.com"
GITHUB_API_VERSION = "2022-11-28"
TIMEOUT_SECONDS = 10
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 300
HUB_REPOSITORY = "WebbPulse/.github"
HUB_REPOSITORY_NAME = ".github"
HUB_WORKFLOW = "promote-hub.yml"
HUB_REF = "main"
CLIENT_ID_PATTERN = re.compile(r"[0-9A-Za-z.]+")
BOTO_CONFIG = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})


class SqsRecord(TypedDict):
    """The part of a queued message this function reads."""

    body: str


class SqsEvent(TypedDict):
    """A Lambda invocation from SQS."""

    Records: list[SqsRecord]


class ParameterValue(TypedDict):
    """The value inside an SSM parameter."""

    Value: str


class GetParameterResult(TypedDict):
    """The result of reading one SSM parameter."""

    Parameter: ParameterValue


class SsmClient(Protocol):
    """The SSM call this function makes."""

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> GetParameterResult:  # noqa: N803
        """Read one parameter."""
        ...


class DispatchError(RuntimeError):
    """The release request could not be dispatched."""


@dataclass(frozen=True)
class Settings:
    """The function's configuration.

    Attributes:
        client_id: The GitHub App's client id, empty until the App exists.
        private_key_parameter: Name of the SSM parameter holding the App's private key.
        repositories: Repositories enrolled for automatic release.
    """

    client_id: str
    private_key_parameter: str
    repositories: frozenset[str]


@cache
def settings() -> Settings:
    """Read the configuration from the environment.

    Returns:
        The settings.
    """
    return Settings(
        client_id=os.environ["APP_CLIENT_ID"],
        private_key_parameter=os.environ["PRIVATE_KEY_PARAMETER"],
        repositories=frozenset(json.loads(os.environ["REPOSITORIES"])),
    )


@cache
def ssm_client() -> SsmClient:
    """Build the SSM client once per container.

    Returns:
        The client.
    """
    return cast("SsmClient", boto3.client("ssm", config=BOTO_CONFIG))


def app_token() -> str:
    """Sign the short-lived token that identifies the App to GitHub.

    Returns:
        The signed token.

    Raises:
        DispatchError: When no App client id is configured.
    """
    if CLIENT_ID_PATTERN.fullmatch(settings().client_id) is None:
        message = "No GitHub App client id is configured."
        raise DispatchError(message)
    parameter = ssm_client().get_parameter(
        Name=settings().private_key_parameter, WithDecryption=True
    )
    now = int(time.time())
    claims = {
        "iat": now - JWT_BACKDATE_SECONDS,
        "exp": now + JWT_LIFETIME_SECONDS,
        "iss": settings().client_id,
    }
    return jwt.encode(claims, parameter["Parameter"]["Value"], algorithm="RS256")


def call_github(
    method: str, path: str, token: str, body: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Make one GitHub API call.

    Args:
        method: The HTTP method.
        path: The path, starting with a slash.
        token: The bearer token.
        body: The JSON body, if any.

    Returns:
        The JSON object GitHub answered, empty when it answered nothing.

    Raises:
        DispatchError: When GitHub answers anything but success. It names only the method, path
            and status, because an answer can hold a token.
    """
    connection = http.client.HTTPSConnection(GITHUB_HOST, timeout=TIMEOUT_SECONDS)
    try:
        connection.request(
            method,
            path,
            body=None if body is None else json.dumps(body),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "release-doorbell",
                "X-GitHub-Api-Version": GITHUB_API_VERSION,
            },
        )
        response = connection.getresponse()
        answer = response.read()
        status = response.status
    finally:
        connection.close()
    if status not in {200, 201, 204}:
        message = f"GitHub answered {status} to {method} {path}."
        raise DispatchError(message)
    parsed: object = json.loads(answer) if answer else {}
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}


def installation_token() -> str:
    """Mint a token limited to Actions on the hub repository.

    Returns:
        The installation token.

    Raises:
        DispatchError: When GitHub's answers lack the installation or the token.
    """
    identity = app_token()
    installation = call_github("GET", f"/repos/{HUB_REPOSITORY}/installation", identity).get("id")
    if not isinstance(installation, int):
        message = "GitHub named no installation on the hub repository."
        raise DispatchError(message)
    token = call_github(
        "POST",
        f"/app/installations/{installation}/access_tokens",
        identity,
        {"repositories": [HUB_REPOSITORY_NAME], "permissions": {"actions": "write"}},
    ).get("token")
    if not isinstance(token, str):
        message = "GitHub minted no installation token."
        raise DispatchError(message)
    return token


def requested_repository(record: SqsRecord) -> str:
    """Read the repository from a queued message and check it is enrolled.

    Args:
        record: The queued message.

    Returns:
        The repository's name.

    Raises:
        DispatchError: When the message names no enrolled repository.
    """
    message: object = json.loads(record["body"])
    repository = (
        cast("dict[str, object]", message).get("repository") if isinstance(message, dict) else None
    )
    if not isinstance(repository, str) or repository not in settings().repositories:
        reason = "The queued message names no enrolled repository."
        raise DispatchError(reason)
    return repository


def handler(event: SqsEvent, _context: object) -> None:
    """Dispatch the promotion workflow for each queued repository.

    The event source mapping delivers one message at a time, so raising retries only that one.

    Args:
        event: The SQS invocation.
        _context: The Lambda context, unused.
    """
    for record in event["Records"]:
        repository = requested_repository(record)
        call_github(
            "POST",
            f"/repos/{HUB_REPOSITORY}/actions/workflows/{HUB_WORKFLOW}/dispatches",
            installation_token(),
            {"ref": HUB_REF, "inputs": {"repository": repository}},
        )
        LOG.info("dispatched %s for %s", HUB_WORKFLOW, repository)
