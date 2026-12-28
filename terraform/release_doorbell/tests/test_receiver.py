"""Behavior of the release doorbell receiver through its handler."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
from typing import TYPE_CHECKING, cast

import pytest
from botocore.exceptions import ClientError

import receiver

if TYPE_CHECKING:
    from collections.abc import Callable

SIGNING_KEY = "0123456789abcdef0123456789abcdef"
REPOSITORY = "WebbPulse/Standupless"
OTHER_REPOSITORY = "WebbPulse/Flagvane"
KEY_PARAMETER = "/artifacts-shared/release-doorbell/webhook-secret"
QUEUE_URL = "https://sqs.us-west-2.amazonaws.com/123456789012/doorbell"
NOW = 1_800_000_000


def client_error(code: str) -> ClientError:
    """Build the error AWS raises for a code."""
    return ClientError({"Error": {"Code": code, "Message": "refused"}}, "Operation")


class FakeAws:
    """Stands in for SSM, DynamoDB and SQS, and records what the receiver did."""

    def __init__(self) -> None:
        """Start with a stored secret, an empty table and an empty queue."""
        self.now = NOW
        self.parameters = {KEY_PARAMETER: SIGNING_KEY}
        self.parameter_reads = 0
        self.items: dict[str, int] = {}
        self.messages: list[dict[str, str]] = []
        self.queue_fails = False

    def get_parameter(self, **request: object) -> dict[str, dict[str, str]]:
        """Answer a stored parameter, or the error SSM raises for a missing one."""
        self.parameter_reads += 1
        assert request["WithDecryption"] is True
        name = cast("str", request["Name"])
        if name not in self.parameters:
            code = "ParameterNotFound"
            raise client_error(code)
        return {"Parameter": {"Value": self.parameters[name]}}

    def put_item(self, **request: object) -> None:
        """Store an item, enforcing the receiver's one condition."""
        item = cast("dict[str, dict[str, str]]", request["Item"])
        key = item["pk"]["S"]
        condition = request.get("ConditionExpression")
        if condition is not None:
            assert condition == "attribute_not_exists(pk) OR expires_at <= :now"
            values = cast("dict[str, dict[str, str]]", request["ExpressionAttributeValues"])
            if key in self.items and self.items[key] > int(values[":now"]["N"]):
                code = "ConditionalCheckFailedException"
                raise client_error(code)
        self.items[key] = int(item["expires_at"]["N"])

    def send_message(self, **request: str) -> None:
        """Queue a message, or fail when told to."""
        if self.queue_fails:
            code = "ServiceUnavailable"
            raise client_error(code)
        self.messages.append(request)


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> FakeAws:
    """Configure the receiver against the fake."""
    fake = FakeAws()
    environment = {
        "TABLE_NAME": "doorbell",
        "QUEUE_URL": QUEUE_URL,
        "WEBHOOK_SECRET_PARAMETER": KEY_PARAMETER,
        "REPOSITORIES": json.dumps([REPOSITORY, OTHER_REPOSITORY]),
        "DEDUPE_SECONDS": "604800",
        "DEBOUNCE_SECONDS": "60",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(receiver.boto3, "client", lambda *_args, **_kwargs: fake)
    monkeypatch.setattr(receiver.time, "time", lambda: fake.now)
    receiver.settings.cache_clear()
    receiver.ssm_client.cache_clear()
    receiver.dynamodb_client.cache_clear()
    receiver.sqs_client.cache_clear()
    receiver._secrets.clear()
    return fake


def green_check(repository: str = REPOSITORY) -> dict[str, object]:
    """Build the delivery that should ring the doorbell."""
    return {
        "action": "completed",
        "check_run": {
            "name": "e2e (staging)",
            "conclusion": "success",
            "check_suite": {"head_branch": "staging"},
        },
        "organization": {"login": "WebbPulse"},
        "repository": {"full_name": repository},
    }


def sign(raw: bytes, signing_key: str = SIGNING_KEY) -> str:
    """Sign a body the way GitHub does."""
    return "sha256=" + hmac.new(signing_key.encode(), raw, hashlib.sha256).hexdigest()


def deliver(
    payload: object,
    *,
    delivery: str = "delivery-1",
    event_name: str = "check_run",
    signing_key: str = SIGNING_KEY,
) -> receiver.Response:
    """Send a signed delivery."""
    raw = json.dumps(payload)
    headers = {
        "x-hub-signature-256": sign(raw.encode(), signing_key),
        "x-github-event": event_name,
        "x-github-delivery": delivery,
    }
    return receiver.handler({"headers": headers, "body": raw, "isBase64Encoded": False}, None)


def test_green_check_queues_only_the_repository(aws: FakeAws) -> None:
    """A green staging check queues the repository's name and nothing else."""
    assert deliver(green_check())["statusCode"] == 202
    assert aws.messages == [
        {"QueueUrl": QUEUE_URL, "MessageBody": json.dumps({"repository": REPOSITORY})}
    ]


def test_all_checks_passed_also_rings(aws: FakeAws) -> None:
    """The other release check rings the doorbell too."""
    payload = green_check()
    cast("dict[str, object]", payload["check_run"])["name"] = "all-checks-passed"
    assert deliver(payload)["statusCode"] == 202
    assert len(aws.messages) == 1


@pytest.mark.parametrize(
    "signature",
    ["", "sha1=" + "0" * 40, "sha256=" + "0" * 63, "sha256=" + "G" * 64, "sha256=é"],
)
def test_malformed_signature_is_refused_without_the_secret(aws: FakeAws, signature: str) -> None:
    """A missing or malformed signature is refused before the secret is read."""
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature-256": signature},
        "body": "{}",
    }
    assert receiver.handler(event, None)["statusCode"] == 401
    assert aws.parameter_reads == 0


def test_request_without_headers_or_body_is_refused(aws: FakeAws) -> None:
    """An empty request is refused."""
    assert receiver.handler({}, None)["statusCode"] == 401
    assert aws.parameter_reads == 0


def test_wrong_secret_is_refused(aws: FakeAws) -> None:
    """A body signed with another secret is refused."""
    assert deliver(green_check(), signing_key="another")["statusCode"] == 401
    assert aws.messages == []


def test_sha1_header_is_ignored(aws: FakeAws) -> None:
    """Only the SHA-256 header counts."""
    raw = json.dumps(green_check())
    digest = hmac.new(SIGNING_KEY.encode(), raw.encode(), hashlib.sha1).hexdigest()
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature": f"sha1={digest}"},
        "body": raw,
    }
    assert receiver.handler(event, None)["statusCode"] == 401
    assert aws.messages == []


def test_unsigned_body_is_never_parsed(aws: FakeAws, monkeypatch: pytest.MonkeyPatch) -> None:
    """The body is not parsed until its signature matches."""
    receiver.settings()

    def refuse(_raw: bytes) -> None:
        pytest.fail("the body was parsed")

    monkeypatch.setattr(receiver.json, "loads", refuse)
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature-256": "sha256=" + "0" * 64},
        "body": "{}",
    }
    assert receiver.handler(event, None)["statusCode"] == 401
    assert aws.messages == []


@pytest.mark.parametrize("encoded", [False, True])
def test_oversize_body_is_refused_before_hashing(
    aws: FakeAws, monkeypatch: pytest.MonkeyPatch, *, encoded: bool
) -> None:
    """A body over the limit is refused before it is hashed."""

    def refuse(*_args: object) -> None:
        pytest.fail("the body was hashed")

    monkeypatch.setattr(receiver.hmac, "new", refuse)
    raw = b"x" * (receiver.MAX_BODY_BYTES + 1)
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature-256": "sha256=" + "0" * 64},
        "body": base64.b64encode(raw).decode() if encoded else raw.decode(),
        "isBase64Encoded": encoded,
    }
    assert receiver.handler(event, None)["statusCode"] == 413
    assert aws.parameter_reads == 0


def test_multibyte_body_is_measured_in_bytes(aws: FakeAws) -> None:
    """A body short in characters but over the limit in bytes is refused."""
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature-256": "sha256=" + "0" * 64},
        "body": "é" * (receiver.MAX_BODY_BYTES // 2 + 1),
    }
    assert receiver.handler(event, None)["statusCode"] == 413
    assert aws.parameter_reads == 0


def test_body_at_the_limit_is_verified(aws: FakeAws) -> None:
    """A body of exactly the limit is still verified."""
    raw = b" " * receiver.MAX_BODY_BYTES
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature-256": sign(raw)},
        "body": base64.b64encode(raw).decode(),
        "isBase64Encoded": True,
    }
    assert receiver.handler(event, None)["statusCode"] == 400
    assert aws.parameter_reads == 1


def test_base64_body_is_verified_over_its_raw_bytes(aws: FakeAws) -> None:
    """A base64 request is verified over the decoded bytes."""
    raw = json.dumps(green_check()).encode()
    event: receiver.FunctionUrlEvent = {
        "headers": {
            "x-hub-signature-256": sign(raw),
            "x-github-event": "check_run",
            "x-github-delivery": "delivery-1",
        },
        "body": base64.b64encode(raw).decode(),
        "isBase64Encoded": True,
    }
    assert receiver.handler(event, None)["statusCode"] == 202
    assert len(aws.messages) == 1


def edit(path: str, value: object) -> Callable[[dict[str, object]], None]:
    """Build an edit that sets one dotted path in a payload."""

    def apply(payload: dict[str, object]) -> None:
        *parents, leaf = path.split(".")
        target = payload
        for parent in parents:
            target = cast("dict[str, object]", target[parent])
        target[leaf] = value

    return apply


@pytest.mark.parametrize(
    "change",
    [
        edit("action", "created"),
        edit("check_run.conclusion", "failure"),
        edit("check_run.conclusion", None),
        edit("check_run.name", "Lint workflows"),
        edit("check_run.name", ["all-checks-passed"]),
        edit("check_run.check_suite.head_branch", "main"),
        edit("check_run.check_suite.head_branch", "release/2026-12-27-502f235"),
        edit("check_run.check_suite", None),
        edit("organization.login", "webbpulse-fork"),
        edit("organization", None),
        edit("repository.full_name", "WebbPulse/WebbPulse-Platform"),
        edit("repository.full_name", "attacker/Standupless"),
        edit("repository.full_name", REPOSITORY.lower()),
    ],
)
def test_each_filter_field_must_match(
    aws: FakeAws, change: Callable[[dict[str, object]], None]
) -> None:
    """Changing any one filtered field keeps the doorbell quiet."""
    payload = copy.deepcopy(green_check())
    change(payload)
    assert deliver(payload)["statusCode"] == 204
    assert aws.messages == []
    assert aws.items == {}


def attention_check() -> dict[str, object]:
    """Build the delivery the release workflows cause when a release is held."""
    return {
        "action": "completed",
        "check_run": {
            "name": "Release needs attention",
            "conclusion": "failure",
            "check_suite": {"head_branch": "main"},
        },
        "organization": {"login": "WebbPulse"},
        "repository": {"full_name": "WebbPulse/.github"},
    }


def test_a_held_release_logs_the_alarm_phrase_and_queues_nothing(
    aws: FakeAws, caplog: pytest.LogCaptureFixture
) -> None:
    """The phrase the metric filter matches is logged, and no release is asked for."""
    caplog.set_level(logging.INFO)
    assert deliver(attention_check())["statusCode"] == 204
    assert "release needs attention" in caplog.text
    assert aws.messages == []
    assert aws.items == {}


@pytest.mark.parametrize(
    "change",
    [
        edit("action", "created"),
        edit("check_run.conclusion", "success"),
        edit("check_run.conclusion", "skipped"),
        edit("check_run.name", "release needs attention"),
        edit("check_run.name", ["Release needs attention"]),
        edit("check_run.check_suite.head_branch", "tw/anything"),
        edit("organization.login", "webbpulse-fork"),
        edit("repository.full_name", "WebbPulse/Standupless"),
    ],
)
def test_nothing_else_raises_the_hold_alarm(
    aws: FakeAws, caplog: pytest.LogCaptureFixture, change: Callable[[dict[str, object]], None]
) -> None:
    """Changing any one field keeps the alarm phrase out of the log."""
    caplog.set_level(logging.INFO)
    payload = attention_check()
    change(payload)
    assert deliver(payload)["statusCode"] == 204
    assert "release needs attention" not in caplog.text
    assert aws.messages == []


def test_an_unsigned_hold_is_refused(aws: FakeAws, caplog: pytest.LogCaptureFixture) -> None:
    """Nobody without the webhook secret can raise the alarm."""
    caplog.set_level(logging.INFO)
    assert deliver(attention_check(), signing_key="x" * 40)["statusCode"] == 401
    assert "release needs attention" not in caplog.text
    assert aws.messages == []


@pytest.mark.parametrize("event_name", ["ping", "check_suite", "workflow_run", ""])
def test_other_events_are_ignored(aws: FakeAws, event_name: str) -> None:
    """Only check_run events count."""
    assert deliver(green_check(), event_name=event_name)["statusCode"] == 204
    assert aws.messages == []


@pytest.mark.parametrize("payload", [[], "text", None, 1])
def test_signed_json_that_is_not_an_object_is_ignored(aws: FakeAws, payload: object) -> None:
    """A signed body that is not an object asks for nothing."""
    assert deliver(payload)["statusCode"] == 204
    assert aws.messages == []


@pytest.mark.parametrize("delivery", ["", "has space", "x" * 65])
def test_unusable_delivery_id_is_refused(aws: FakeAws, delivery: str) -> None:
    """A delivery that cannot be deduplicated is refused."""
    assert deliver(green_check(), delivery=delivery)["statusCode"] == 400
    assert aws.messages == []


def test_repeated_delivery_is_dropped_for_seven_days(aws: FakeAws) -> None:
    """The same delivery id rings once until its item expires."""
    assert deliver(green_check())["statusCode"] == 202
    aws.now += 604_799
    assert deliver(green_check())["statusCode"] == 204
    aws.now += 1
    assert deliver(green_check())["statusCode"] == 202
    assert len(aws.messages) == 2


def test_repository_is_debounced_and_others_are_not(aws: FakeAws) -> None:
    """A second check inside the window is dropped for that repository only."""
    assert deliver(green_check(), delivery="a")["statusCode"] == 202
    aws.now += 59
    assert deliver(green_check(), delivery="b")["statusCode"] == 204
    assert deliver(green_check(OTHER_REPOSITORY), delivery="c")["statusCode"] == 202
    aws.now += 1
    assert deliver(green_check(), delivery="d")["statusCode"] == 202
    assert len(aws.messages) == 3


def test_failed_queue_send_lets_the_redelivery_ring(aws: FakeAws) -> None:
    """A delivery that never reached the queue is not remembered as handled."""
    aws.queue_fails = True
    with pytest.raises(ClientError):
        deliver(green_check())
    aws.queue_fails = False
    assert deliver(green_check())["statusCode"] == 202
    assert len(aws.messages) == 1


def test_missing_secret_fails_closed_as_an_error(aws: FakeAws) -> None:
    """Without the secret nothing is accepted, and Lambda records an error."""
    aws.parameters.clear()
    with pytest.raises(receiver.SecretUnavailableError):
        deliver(green_check())
    assert aws.messages == []


@pytest.mark.parametrize("value", ["", " ", "short"])
def test_unusable_secret_fails_closed_as_an_error(aws: FakeAws, value: str) -> None:
    """An empty or short secret never verifies a request signed with it."""
    aws.parameters[KEY_PARAMETER] = value
    with pytest.raises(receiver.SecretUnavailableError):
        deliver(green_check(), signing_key=value)
    assert aws.messages == []


def test_secret_is_cached_and_read_again_after_rotation(aws: FakeAws) -> None:
    """The secret is reused for five minutes, then a rotated one takes over."""
    deliver(green_check(), delivery="a")
    deliver(green_check(), delivery="b")
    assert aws.parameter_reads == 1
    rotated = "f" * 32
    aws.parameters[KEY_PARAMETER] = rotated + "\n"
    aws.now += receiver.SECRET_CACHE_SECONDS
    assert deliver(green_check(), delivery="c", signing_key=rotated)["statusCode"] == 202


def test_logs_hold_no_body_header_or_secret(aws: FakeAws, caplog: pytest.LogCaptureFixture) -> None:
    """Nothing from an unverified request, and no secret, reaches the log."""
    caplog.set_level(logging.DEBUG)
    event: receiver.FunctionUrlEvent = {
        "headers": {"x-hub-signature-256": "sha256=" + "0" * 64, "x-marker": "header-marker"},
        "body": "body-marker",
    }
    receiver.handler(event, None)
    deliver(green_check(), delivery="delivery-marker")
    assert aws.messages
    for marker in ("header-marker", "body-marker", "delivery-marker", "sha256=", SIGNING_KEY):
        assert marker not in caplog.text
