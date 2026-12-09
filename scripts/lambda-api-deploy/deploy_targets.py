#!/usr/bin/env python3
"""Plan which lambda-api deploy targets exist yet, and verify their aliases after a deploy."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

NOT_FOUND_MARKER = "(ResourceNotFoundException)"
ACCESS_DENIED_MARKER = "(AccessDeniedException)"

Lookup = Literal["present", "absent", "denied"]

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class PresenceError(Exception):
    """A function's presence could not be decided, reported to the workflow as an annotation."""


class VerifyError(Exception):
    """The aliases could not be checked, or do not serve what this run published."""


@dataclass(frozen=True)
class Published:
    """The version a run published for one function, and the CodeSha256 Lambda reported for it."""

    version: str
    code_sha256: str


@dataclass(frozen=True)
class PresencePlan:
    """Which target functions exist and are deployed, and which are skipped because they are not provisioned yet.

    denied lists the skipped functions the deploy role was refused GetFunction on, which allow-unprovisioned
    treats as not provisioned yet; the rest of skipped do not exist.
    """

    deployed: tuple[str, ...]
    skipped: tuple[str, ...]
    denied: tuple[str, ...] = ()

    def outputs(self) -> dict[str, str]:
        """Render the plan as GitHub step outputs.

        Returns:
            The output names mapped to their string values.
        """
        return {
            "deployed-functions": json.dumps(list(self.deployed), separators=(",", ":")),
            "skipped-functions": json.dumps(list(self.skipped), separators=(",", ":")),
            "any-present": "true" if self.deployed else "false",
        }

    def notices(self, region: str, environment: str) -> list[str]:
        """Render a notice for every skipped function, and one more when nothing is left to deploy.

        Args:
            region: Region the functions were looked up in.
            environment: GitHub Environment the deploy is bound to.

        Returns:
            The notice messages, without the ::notice:: prefix.
        """
        messages = [
            f"The deploy role may not read function {name} in {region} yet (AccessDeniedException), so the"
            f" deploy to {environment} skips it as not provisioned. The first deploy after the Terraform apply"
            " that attaches the deploy policy will ship it."
            if name in self.denied
            else f"Function {name} does not exist in {region} yet, so the deploy to {environment} skips it."
            " The first deploy after the Terraform apply that creates it will ship it."
            for name in self.skipped
        ]
        if not self.deployed:
            messages.append(
                f"None of the target functions exist in {region} yet, so nothing was published and no alias"
                f" moved in {environment}. The job succeeds; deploy again after the apply."
            )
        return messages


def aws_runner(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run an AWS CLI command and capture its output.

    Args:
        command: The command and its arguments.

    Returns:
        The completed process, whatever its exit code.
    """
    return subprocess.run(list(command), capture_output=True, text=True, check=False)


def lookup_function(function: str, region: str, runner: Runner) -> tuple[Lookup, str]:
    """Look a function up with GetFunction.

    Args:
        function: The function name.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        present when the function exists, absent when Lambda answers ResourceNotFoundException, or denied
        when it answers AccessDeniedException, with the last line of the error ("" when present).

    Raises:
        PresenceError: The lookup failed for any other reason, such as throttling.
    """
    result = runner(
        [
            "aws",
            "lambda",
            "get-function",
            "--region",
            region,
            "--function-name",
            function,
            "--query",
            "Configuration.FunctionName",
            "--output",
            "text",
        ]
    )
    if result.returncode == 0:
        return "present", ""
    detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
    if NOT_FOUND_MARKER in result.stderr:
        return "absent", detail
    if ACCESS_DENIED_MARKER in result.stderr:
        return "denied", detail
    raise PresenceError(lookup_failure(function, detail))


def lookup_failure(function: str, detail: str) -> str:
    """Word the error for a lookup that could not decide whether a function exists.

    Args:
        function: The function name.
        detail: The last line of the AWS CLI error.

    Returns:
        The error message.
    """
    return f"Could not check whether {function} exists: {detail}. Nothing has been published or moved."


def plan_presence(
    functions: Sequence[str],
    region: str,
    runner: Runner,
    *,
    allow_unprovisioned: bool = False,
) -> PresencePlan:
    """Sort the target functions into those that exist and those that are not provisioned yet.

    A function Lambda answers ResourceNotFoundException for is always skipped. One it answers
    AccessDeniedException for is skipped only with allow_unprovisioned, and only while no target can be
    read: a role that reads one function but is refused another is broken, not waiting for an apply.

    Args:
        functions: The target function names, in deploy order.
        region: The AWS region.
        runner: Runs the AWS CLI command.
        allow_unprovisioned: Treat AccessDeniedException as a function that is not provisioned yet.

    Returns:
        The presence plan.

    Raises:
        PresenceError: A lookup failed for a reason other than the function not existing, or was denied
            without allow_unprovisioned, or was denied while another target could be read.
    """
    deployed: list[str] = []
    skipped: list[str] = []
    denied: list[str] = []
    for function in functions:
        state, detail = lookup_function(function, region, runner)
        if state == "denied" and not allow_unprovisioned:
            raise PresenceError(lookup_failure(function, detail))
        if state == "present":
            deployed.append(function)
        else:
            skipped.append(function)
        if state == "denied":
            denied.append(function)
    if denied and deployed:
        raise PresenceError(
            f"The deploy role was refused GetFunction on {', '.join(denied)} but can read"
            f" {', '.join(deployed)}, so the role is misconfigured rather than not provisioned yet."
            " Nothing has been published or moved."
        )
    return PresencePlan(deployed=tuple(deployed), skipped=tuple(skipped), denied=tuple(denied))


def load_targets(path: Path) -> dict[str, list[str]]:
    """Read the normalised deploy targets the workflow wrote.

    Args:
        path: The targets file, a JSON object of function name to alias list.

    Returns:
        The targets.

    Raises:
        PresenceError: The file is not a JSON object of string lists.
    """
    targets: object = json.loads(path.read_text())
    if not isinstance(targets, dict):
        raise PresenceError(f"{path} is not a JSON object.")
    checked: dict[str, list[str]] = {}
    for name, aliases in targets.items():
        if not isinstance(name, str) or not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            raise PresenceError(f"{path} must map each function name to a list of alias names.")
        checked[name] = [str(alias) for alias in aliases]
    return checked


def write_outputs(outputs: dict[str, str]) -> None:
    """Append outputs to $GITHUB_OUTPUT when it is set, and print them.

    Args:
        outputs: Output names mapped to values.
    """
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with Path(target).open("a") as handle:
            handle.writelines(f"{key}={value}\n" for key, value in outputs.items())
    print(json.dumps(outputs, indent=2))


def presence(args: argparse.Namespace, runner: Runner) -> PresencePlan:
    """Check the targets, narrow the targets file to the functions that exist, and print notices.

    Args:
        args: Parsed presence arguments.
        runner: Runs the AWS CLI command.

    Returns:
        The presence plan.

    Raises:
        PresenceError: The targets file is malformed, a lookup failed, or require_deploy is set and a
            function does not exist while allow_unprovisioned is not.
    """
    targets_path = Path(args.targets)
    targets = load_targets(targets_path)
    plan = plan_presence(list(targets), args.region, runner, allow_unprovisioned=args.allow_unprovisioned)
    if args.require_deploy and plan.skipped and not args.allow_unprovisioned:
        names = ", ".join(plan.skipped)
        raise PresenceError(
            f"require-deploy is true, but {names} does not exist in {args.region}, so the deploy to"
            f" {args.environment} would skip it. Nothing has been published or moved."
        )
    Path(args.requested_out).write_text(json.dumps(targets, separators=(",", ":")))
    targets_path.write_text(json.dumps({name: targets[name] for name in plan.deployed}, separators=(",", ":")))
    for message in plan.notices(args.region, args.environment):
        print(f"::notice::{message}")
    return plan


def load_published(path: Path) -> dict[str, Published]:
    """Read the versions the publish step recorded.

    Args:
        path: The published file, a JSON object of function name to {version, code_sha256}.

    Returns:
        The published version and CodeSha256 of each function.

    Raises:
        VerifyError: The file is not a JSON object of {version, code_sha256} string pairs.
    """
    published: object = json.loads(path.read_text())
    if not isinstance(published, dict):
        raise VerifyError(f"{path} is not a JSON object.")
    checked: dict[str, Published] = {}
    for name, entry in published.items():
        version = entry.get("version") if isinstance(entry, dict) else None
        code_sha256 = entry.get("code_sha256") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not isinstance(version, str) or not isinstance(code_sha256, str):
            raise VerifyError(f"{path} must map each function name to its version and code_sha256.")
        checked[name] = Published(version=version, code_sha256=code_sha256)
    return checked


def read_lambda_field(command: Sequence[str], what: str, runner: Runner) -> str:
    """Run an AWS CLI read that prints one text field, and return the field.

    Args:
        command: The AWS CLI command, ending in --query <field> --output text.
        what: What is being read, for the error message.
        runner: Runs the AWS CLI command.

    Returns:
        The field, stripped.

    Raises:
        VerifyError: The command failed.
    """
    result = runner(command)
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
        raise VerifyError(f"Could not read {what}: {detail}.")
    return result.stdout.strip()


def check_alias(
    function: str,
    alias: str,
    published: Published,
    expected_sha256: str,
    region: str,
    runner: Runner,
) -> str | None:
    """Check that one alias points at the version this run published and that the version holds the expected code.

    Args:
        function: The function name.
        alias: The alias name.
        published: What this run published for the function.
        expected_sha256: The CodeSha256 the version must have.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        None when the alias is right, otherwise a message saying what is wrong.

    Raises:
        VerifyError: GetAlias or GetFunctionConfiguration failed.
    """
    version = read_lambda_field(
        [
            "aws",
            "lambda",
            "get-alias",
            "--region",
            region,
            "--function-name",
            function,
            "--name",
            alias,
            "--query",
            "FunctionVersion",
            "--output",
            "text",
        ],
        f"alias {alias} of {function}",
        runner,
    )
    if version != published.version:
        return f"{function}:{alias} is on version {version}, not version {published.version} that this run published."
    code_sha256 = read_lambda_field(
        [
            "aws",
            "lambda",
            "get-function-configuration",
            "--region",
            region,
            "--function-name",
            function,
            "--qualifier",
            version,
            "--query",
            "CodeSha256",
            "--output",
            "text",
        ],
        f"the configuration of {function} version {version}",
        runner,
    )
    if code_sha256 != expected_sha256:
        return (
            f"{function}:{alias} is on version {version} with CodeSha256 {code_sha256},"
            f" not the expected {expected_sha256}."
        )
    return None


def verify_aliases(
    targets: dict[str, list[str]],
    published: dict[str, Published],
    source_code_hash: str,
    region: str,
    runner: Runner,
) -> list[str]:
    """Check every alias of every deployed function against what this run published.

    Args:
        targets: The deployed functions mapped to their aliases.
        published: What this run published for each function.
        source_code_hash: The expected CodeSha256 of every version; empty checks each against the
            CodeSha256 recorded when it was published.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        One message per alias that is wrong, empty when every alias is right.

    Raises:
        VerifyError: A function has no published version, or a read failed.
    """
    problems: list[str] = []
    for function, aliases in targets.items():
        if function not in published:
            raise VerifyError(f"{function} is a deploy target, but this run published no version of it.")
        expected = source_code_hash or published[function].code_sha256
        for alias in aliases:
            problem = check_alias(function, alias, published[function], expected, region, runner)
            if problem is None:
                print(f"{function}:{alias} serves version {published[function].version}, CodeSha256 {expected}.")
            else:
                problems.append(problem)
    return problems


def verify(args: argparse.Namespace, runner: Runner) -> None:
    """Check that every alias this run moved serves the version it published, with the expected code.

    Args:
        args: Parsed verify arguments.
        runner: Runs the AWS CLI command.

    Raises:
        VerifyError: A file is malformed, a read failed, or an alias does not serve what was published.
    """
    try:
        targets = load_targets(Path(args.targets))
    except PresenceError as error:
        raise VerifyError(str(error)) from error
    published = load_published(Path(args.published))
    problems = verify_aliases(targets, published, args.source_code_hash, args.region, runner)
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    if problems:
        raise VerifyError(
            f"{len(problems)} alias(es) do not serve what this run published."
            " The job summary has the rollback commands."
        )


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        The parsed namespace, with command set to presence or verify.
    """
    parser = argparse.ArgumentParser(description="Plan and verify a lambda-api deploy.")
    commands = parser.add_subparsers(dest="command", required=True)

    presence_parser = commands.add_parser("presence")
    presence_parser.add_argument("--targets", required=True)
    presence_parser.add_argument("--requested-out", required=True)
    presence_parser.add_argument("--region", required=True)
    presence_parser.add_argument("--environment", default="")
    presence_parser.add_argument("--require-deploy", action="store_true")
    presence_parser.add_argument("--allow-unprovisioned", action="store_true")

    verify_parser = commands.add_parser("verify")
    verify_parser.add_argument("--targets", required=True)
    verify_parser.add_argument("--published", required=True)
    verify_parser.add_argument("--region", required=True)
    verify_parser.add_argument("--source-code-hash", default="")

    return parser.parse_args(argv)


def main(argv: list[str], runner: Runner = aws_runner) -> int:
    """Run the presence or verify command.

    Args:
        argv: Arguments after the program name.
        runner: Runs the AWS CLI command.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    if args.command == "verify":
        try:
            verify(args, runner)
        except VerifyError as error:
            print(f"::error::{error}", file=sys.stderr)
            return 1
        return 0
    try:
        plan = presence(args, runner)
    except PresenceError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    write_outputs(plan.outputs())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
