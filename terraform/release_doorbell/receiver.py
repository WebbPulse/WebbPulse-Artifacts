"""Release doorbell receiver: turns a green staging check into one queued release request.

A GitHub organization webhook posts ``check_run`` events to this function's URL. Nothing in a
request is trusted, parsed or logged until its HMAC signature matches. A request that passes
every filter puts only the repository's name on a queue, so the most a forged or replayed
delivery could do is ask for a promotion whose own gates re-read all state from GitHub.

The queue delays each message by the debounce window. An event dropped inside the window is
therefore still covered: the promotion it would have asked for starts after the window closes.

The release workflows in ``WebbPulse/.github`` fail one fixed check when a release is held or
broken. A verified delivery of that failure is only logged, as a fixed phrase that a metric
filter turns into an alarm.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from collections.abc import Mapping

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

MAX_BODY_BYTES = 1_000_000
MAX_BASE64_CHARACTERS = 4 * (MAX_BODY_BYTES // 3 + 1)
SECRET_CACHE_SECONDS = 300
MINIMUM_SECRET_LENGTH = 32
SIGNATURE_PATTERN = re.compile(r"sha256=[0-9a-f]{64}")
DELIVERY_PATTERN = re.compile(r"[0-9A-Za-z-]{1,64}")
RELEASE_CHECKS = frozenset({"all-checks-passed", "e2e (staging)"})
ORGANIZATION = "WebbPulse"
ATTENTION_REPOSITORY = "WebbPulse/.github"
ATTENTION_CHECK = "Release needs attention"
BOTO_CONFIG = Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 2})


class FunctionUrlEvent(TypedDict, total=False):
    """The parts of a Lambda function URL request this function reads."""

    headers: dict[str, str]
    body: str
    isBase64Encoded: bool


class Response(TypedDict):
    """A Lambda function URL response."""

    statusCode: int
    body: str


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


class DynamoDbClient(Protocol):
    """The DynamoDB call this function makes."""

    def put_item(self, **request: object) -> object:
        """Write one item."""
        ...


class SqsClient(Protocol):
    """The SQS call this function makes."""

    def send_message(self, *, QueueUrl: str, MessageBody: str) -> object:  # noqa: N803
        """Send one message."""
        ...


class SecretUnavailableError(RuntimeError):
    """The webhook secret is missing or unusable, so no request can be verified."""


@dataclass(frozen=True)
class Settings:
    """The function's configuration.

    Attributes:
        table_name: Table holding the dedupe and debounce items.
        queue_url: Queue the dispatcher reads.
        secret_parameter: Name of the SSM parameter holding the webhook secret.
        repositories: Repositories enrolled for automatic release.
        dedupe_seconds: How long a delivery id is remembered.
        debounce_seconds: How long a repository stays quiet after a request is queued.
    """

    table_name: str
    queue_url: str
    secret_parameter: str
    repositories: frozenset[str]
    dedupe_seconds: int
    debounce_seconds: int


@dataclass(frozen=True)
class CachedSecret:
    """The webhook secret and when to read it again."""

    value: bytes
    expires_at: float


_secrets: dict[str, CachedSecret] = {}


@cache
def settings() -> Settings:
    """Read the configuration from the environment.

    Returns:
        The settings.
    """
    return Settings(
        table_name=os.environ["TABLE_NAME"],
        queue_url=os.environ["QUEUE_URL"],
        secret_parameter=os.environ["WEBHOOK_SECRET_PARAMETER"],
        repositories=frozenset(json.loads(os.environ["REPOSITORIES"])),
        dedupe_seconds=int(os.environ["DEDUPE_SECONDS"]),
        debounce_seconds=int(os.environ["DEBOUNCE_SECONDS"]),
    )


@cache
def ssm_client() -> SsmClient:
    """Build the SSM client once per container.

    Returns:
        The client.
    """
    return cast("SsmClient", boto3.client("ssm", config=BOTO_CONFIG))


@cache
def dynamodb_client() -> DynamoDbClient:
    """Build the DynamoDB client once per container.

    Returns:
        The client.
    """
    return cast("DynamoDbClient", boto3.client("dynamodb", config=BOTO_CONFIG))


@cache
def sqs_client() -> SqsClient:
    """Build the SQS client once per container.

    Returns:
        The client.
    """
    return cast("SqsClient", boto3.client("sqs", config=BOTO_CONFIG))


def webhook_secret() -> bytes:
    """Read the webhook secret, from memory while it is fresh.

    Returns:
        The secret's bytes.

    Raises:
        SecretUnavailableError: When the parameter cannot be read or is too short to be the
            secret. Lambda counts it as an error, which the receiver error alarm watches.
    """
    name = settings().secret_parameter
    cached = _secrets.get(name)
    if cached is not None and time.time() < cached.expires_at:
        return cached.value
    try:
        parameter = ssm_client().get_parameter(Name=name, WithDecryption=True)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "unknown")
        message = f"The webhook secret parameter cannot be read: {code}."
        raise SecretUnavailableError(message) from None
    value = parameter["Parameter"]["Value"].strip()
    if len(value) < MINIMUM_SECRET_LENGTH:
        message = f"The webhook secret is shorter than {MINIMUM_SECRET_LENGTH} characters."
        raise SecretUnavailableError(message)
    secret = value.encode()
    _secrets[name] = CachedSecret(secret, time.time() + SECRET_CACHE_SECONDS)
    return secret


def respond(status: int, outcome: str) -> Response:
    """Log a fixed outcome and build the response.

    Args:
        status: The HTTP status.
        outcome: A fixed phrase, never anything taken from the request.

    Returns:
        The response, with no body.
    """
    LOG.info("%d %s", status, outcome)
    return {"statusCode": status, "body": ""}


def raw_body(event: FunctionUrlEvent) -> bytes | None:
    """Recover the exact bytes GitHub sent.

    Args:
        event: The function URL request.

    Returns:
        The bytes, or None when they are over the size limit.
    """
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        if len(body) > MAX_BASE64_CHARACTERS:
            return None
        try:
            raw = base64.b64decode(body, validate=True)
        except binascii.Error:
            raw = b""
    else:
        if len(body) > MAX_BODY_BYTES:
            return None
        raw = body.encode("utf-8", "surrogatepass")
    return raw if len(raw) <= MAX_BODY_BYTES else None


def signature_matches(raw: bytes, signature: str) -> bool:
    """Compare a request's signature with the one its body should carry.

    A malformed signature is refused without reading the secret.

    Args:
        raw: The request's body.
        signature: The ``X-Hub-Signature-256`` header.

    Returns:
        Whether the signature matches.
    """
    if SIGNATURE_PATTERN.fullmatch(signature) is None:
        return False
    expected = "sha256=" + hmac.new(webhook_secret(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def nested(payload: object, *keys: str) -> object:
    """Read a nested value from parsed JSON.

    Args:
        payload: The parsed JSON.
        *keys: The path to the value.

    Returns:
        The value, or None when any step is missing.
    """
    value = payload
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = cast("dict[str, object]", value).get(key)
    return value


def release_repository(event_name: str, payload: object) -> str | None:
    """Decide whether a verified delivery is a green staging check worth acting on.

    Args:
        event_name: The ``X-GitHub-Event`` header.
        payload: The parsed body.

    Returns:
        The enrolled repository's name, or None when any condition fails.
    """
    repository = nested(payload, "repository", "full_name")
    check = nested(payload, "check_run", "name")
    if (
        event_name == "check_run"
        and nested(payload, "action") == "completed"
        and nested(payload, "check_run", "conclusion") == "success"
        and isinstance(check, str)
        and check in RELEASE_CHECKS
        and nested(payload, "check_run", "check_suite", "head_branch") == "staging"
        and nested(payload, "organization", "login") == ORGANIZATION
        and isinstance(repository, str)
        and repository in settings().repositories
    ):
        return repository
    return None


def needs_attention(event_name: str, payload: object) -> bool:
    """Decide whether a verified delivery says a release is held or broken.

    Args:
        event_name: The ``X-GitHub-Event`` header.
        payload: The parsed body.

    Returns:
        Whether the release workflows' attention check failed on ``main``.
    """
    return (
        event_name == "check_run"
        and nested(payload, "action") == "completed"
        and nested(payload, "check_run", "conclusion") == "failure"
        and nested(payload, "check_run", "name") == ATTENTION_CHECK
        and nested(payload, "check_run", "check_suite", "head_branch") == "main"
        and nested(payload, "organization", "login") == ORGANIZATION
        and nested(payload, "repository", "full_name") == ATTENTION_REPOSITORY
    )


def claim(key: str, seconds: int) -> bool:
    """Take a key for a while, unless it is already taken.

    Args:
        key: The item's key.
        seconds: How long to hold it.

    Returns:
        Whether this call took it.
    """
    now = int(time.time())
    try:
        dynamodb_client().put_item(
            TableName=settings().table_name,
            Item={"pk": {"S": key}, "expires_at": {"N": str(now + seconds)}},
            ConditionExpression="attribute_not_exists(pk) OR expires_at <= :now",
            ExpressionAttributeValues={":now": {"N": str(now)}},
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def release_claim(key: str) -> None:
    """Give a key back by overwriting it with an expired item.

    The function may only put items, so it cannot delete one.

    Args:
        key: The item's key.
    """
    dynamodb_client().put_item(
        TableName=settings().table_name,
        Item={"pk": {"S": key}, "expires_at": {"N": "0"}},
    )


def ring(delivery: str, repository: str) -> Response:
    """Queue one release request, unless this delivery or repository was just handled.

    Args:
        delivery: The ``X-GitHub-Delivery`` header.
        repository: The enrolled repository.

    Returns:
        202 when a request was queued, 204 when it was a repeat.
    """
    delivery_key = f"delivery#{delivery}"
    repository_key = f"repository#{repository}"
    if not claim(delivery_key, settings().dedupe_seconds):
        return respond(204, "delivery already handled")
    claimed = [delivery_key]
    try:
        if not claim(repository_key, settings().debounce_seconds):
            return respond(204, f"debounced {repository}")
        claimed.append(repository_key)
        sqs_client().send_message(
            QueueUrl=settings().queue_url,
            MessageBody=json.dumps({"repository": repository}),
        )
    except Exception:
        for key in claimed:
            release_claim(key)
        raise
    return respond(202, f"queued {repository}")


def handler(event: FunctionUrlEvent, _context: object) -> Response:
    """Answer one webhook delivery.

    Args:
        event: The function URL request.
        _context: The Lambda context, unused.

    Returns:
        413 for an oversize body, 401 for a missing or wrong signature, 400 for a signed body
        that is not JSON or has no usable delivery id, 204 for a delivery that needs nothing,
        and 202 once a release request is queued.
    """
    headers: Mapping[str, str] = event.get("headers") or {}
    raw = raw_body(event)
    if raw is None:
        return respond(413, "body too large")
    if not signature_matches(raw, headers.get("x-hub-signature-256", "")):
        return respond(401, "signature refused")
    try:
        payload: object = json.loads(raw)
    except ValueError:
        return respond(400, "signed body is not JSON")
    event_name = headers.get("x-github-event", "")
    repository = release_repository(event_name, payload)
    if repository is None:
        held = needs_attention(event_name, payload)
        return respond(204, "release needs attention" if held else "nothing to release")
    delivery = headers.get("x-github-delivery", "")
    if DELIVERY_PATTERN.fullmatch(delivery) is None:
        return respond(400, "no usable delivery id")
    return ring(delivery, repository)
