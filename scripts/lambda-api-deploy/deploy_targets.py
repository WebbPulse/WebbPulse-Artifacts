#!/usr/bin/env python3
"""Decide which lambda-api deploy targets exist yet, for lambda-api-deploy.yml."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

NOT_FOUND_MARKER = "(ResourceNotFoundException)"

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class PresenceError(Exception):
    """A function's presence could not be decided, reported to the workflow as an annotation."""


@dataclass(frozen=True)
class PresencePlan:
    """Which target functions exist and are deployed, and which are skipped because they do not."""

    deployed: tuple[str, ...]
    skipped: tuple[str, ...]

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
            f"Function {name} does not exist in {region} yet, so the deploy to {environment} skips it."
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


def function_exists(function: str, region: str, runner: Runner) -> bool:
    """Look a function up with GetFunction.

    Args:
        function: The function name.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        True when the function exists, False when Lambda answers ResourceNotFoundException.

    Raises:
        PresenceError: The lookup failed for any other reason, such as access denied or throttling.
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
        return True
    if NOT_FOUND_MARKER in result.stderr:
        return False
    detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
    raise PresenceError(f"Could not check whether {function} exists: {detail}. Nothing has been published or moved.")


def plan_presence(functions: Sequence[str], region: str, runner: Runner) -> PresencePlan:
    """Sort the target functions into those that exist and those that do not yet.

    Args:
        functions: The target function names, in deploy order.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        The presence plan.

    Raises:
        PresenceError: A lookup failed for a reason other than the function not existing.
    """
    deployed: list[str] = []
    skipped: list[str] = []
    for function in functions:
        (deployed if function_exists(function, region, runner) else skipped).append(function)
    return PresencePlan(deployed=tuple(deployed), skipped=tuple(skipped))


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
        PresenceError: The targets file is malformed or a lookup failed.
    """
    targets_path = Path(args.targets)
    targets = load_targets(targets_path)
    plan = plan_presence(list(targets), args.region, runner)
    Path(args.requested_out).write_text(json.dumps(targets, separators=(",", ":")))
    targets_path.write_text(json.dumps({name: targets[name] for name in plan.deployed}, separators=(",", ":")))
    for message in plan.notices(args.region, args.environment):
        print(f"::notice::{message}")
    return plan


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        The parsed namespace, with command set to presence.
    """
    parser = argparse.ArgumentParser(description="Plan a lambda-api deploy.")
    commands = parser.add_subparsers(dest="command", required=True)

    presence_parser = commands.add_parser("presence")
    presence_parser.add_argument("--targets", required=True)
    presence_parser.add_argument("--requested-out", required=True)
    presence_parser.add_argument("--region", required=True)
    presence_parser.add_argument("--environment", default="")

    return parser.parse_args(argv)


def main(argv: list[str], runner: Runner = aws_runner) -> int:
    """Run the presence command.

    Args:
        argv: Arguments after the program name.
        runner: Runs the AWS CLI command.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    try:
        plan = presence(args, runner)
    except PresenceError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    write_outputs(plan.outputs())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
