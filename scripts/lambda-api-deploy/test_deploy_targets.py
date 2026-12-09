import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

import deploy_targets as subject

NOT_FOUND = (
    "An error occurred (ResourceNotFoundException) when calling the GetFunction operation:"
    " Function not found: arn:aws:lambda:us-west-2:1:function:app-staging-worker"
)
ACCESS_DENIED = (
    "An error occurred (AccessDeniedException) when calling the GetFunction operation:"
    " User is not authorized to perform: lambda:GetFunction"
)


class FakeAws:
    """Answers get-function calls from a table of function name to (exit code, stderr)."""

    def __init__(self, answers: dict[str, tuple[int, str]]) -> None:
        """Store the answers.

        Args:
            answers: Function name mapped to the exit code and stderr its lookup returns.
        """
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result for the function named after --function-name.
        """
        arguments = list(command)
        self.calls.append(arguments)
        function = arguments[arguments.index("--function-name") + 1]
        code, stderr = self.answers[function]
        return subprocess.CompletedProcess(arguments, code, stdout=function if code == 0 else "", stderr=stderr)


class FunctionExistsTests(unittest.TestCase):
    """function_exists."""

    def test_present_function(self) -> None:
        """It is True when GetFunction succeeds, and calls GetFunction in the given region."""
        fake = FakeAws({"app-api": (0, "")})
        self.assertTrue(subject.function_exists("app-api", "us-west-2", fake))
        self.assertEqual(fake.calls[0][:3], ["aws", "lambda", "get-function"])
        self.assertIn("us-west-2", fake.calls[0])

    def test_absent_function(self) -> None:
        """It is False when Lambda answers ResourceNotFoundException."""
        self.assertFalse(subject.function_exists("app-api", "us-west-2", FakeAws({"app-api": (254, NOT_FOUND)})))

    def test_other_errors_fail(self) -> None:
        """It raises on any other error, naming the function and the error."""
        with self.assertRaisesRegex(subject.PresenceError, "app-api.*AccessDeniedException"):
            subject.function_exists("app-api", "us-west-2", FakeAws({"app-api": (254, ACCESS_DENIED)}))

    def test_a_failure_with_no_stderr_fails(self) -> None:
        """It raises with the exit code when the CLI fails silently."""
        with self.assertRaisesRegex(subject.PresenceError, "exit code 255"):
            subject.function_exists("app-api", "us-west-2", FakeAws({"app-api": (255, "")}))


class PlanPresenceTests(unittest.TestCase):
    """plan_presence and PresencePlan."""

    def test_splits_present_and_absent(self) -> None:
        """It deploys the functions that exist and skips the rest, keeping their order."""
        fake = FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND), "a-cron": (0, "")})
        plan = subject.plan_presence(["a-api", "a-worker", "a-cron"], "us-west-2", fake)
        self.assertEqual(
            plan.outputs(),
            {"deployed-functions": '["a-api","a-cron"]', "skipped-functions": '["a-worker"]', "any-present": "true"},
        )

    def test_all_present_has_no_notices(self) -> None:
        """It prints nothing when every function exists, as before the change."""
        plan = subject.plan_presence(["a-api"], "us-west-2", FakeAws({"a-api": (0, "")}))
        self.assertEqual(plan.notices("us-west-2", "staging"), [])
        self.assertEqual(plan.outputs()["skipped-functions"], "[]")

    def test_none_present(self) -> None:
        """It reports nothing to deploy, with a notice per function and one for the whole run."""
        fake = FakeAws({"a-api": (254, NOT_FOUND), "a-worker": (254, NOT_FOUND)})
        plan = subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake)
        self.assertEqual(plan.outputs()["any-present"], "false")
        self.assertEqual(plan.outputs()["deployed-functions"], "[]")
        notices = plan.notices("us-west-2", "staging")
        self.assertEqual(len(notices), 3)
        self.assertIn("a-api", notices[0])
        self.assertIn("after the Terraform apply", notices[0])
        self.assertIn("None of the target functions", notices[2])

    def test_an_error_stops_the_plan(self) -> None:
        """It raises on the first lookup that fails for another reason."""
        fake = FakeAws({"a-api": (254, NOT_FOUND), "a-worker": (254, ACCESS_DENIED)})
        with self.assertRaises(subject.PresenceError):
            subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake)


class PresenceCommandTests(unittest.TestCase):
    """The presence command."""

    def run_command(self, targets: object, fake: FakeAws) -> tuple[int, Path, str]:
        """Run presence against a targets file in a scratch directory.

        Args:
            targets: The JSON written to the targets file.
            fake: The AWS CLI stand-in.

        Returns:
            The exit code, the scratch directory and what was printed to stdout.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (scratch / "targets.json").write_text(json.dumps(targets))
        os.environ["GITHUB_OUTPUT"] = str(scratch / "output")
        stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                code = subject.main(
                    [
                        "presence",
                        "--targets",
                        str(scratch / "targets.json"),
                        "--requested-out",
                        str(scratch / "requested.json"),
                        "--region",
                        "us-west-2",
                        "--environment",
                        "staging",
                    ],
                    runner=fake,
                )
        finally:
            del os.environ["GITHUB_OUTPUT"]
        return code, scratch, stdout.getvalue()

    def test_narrows_the_targets_and_writes_outputs(self) -> None:
        """It keeps only present functions in the targets file, saves the request, and writes outputs."""
        targets = {"a-api": ["live"], "a-worker": ["live", "canary"]}
        code, scratch, stdout = self.run_command(targets, FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND)}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {"a-api": ["live"]})
        self.assertEqual(json.loads((scratch / "requested.json").read_text()), targets)
        lines = (scratch / "output").read_text().splitlines()
        self.assertIn('deployed-functions=["a-api"]', lines)
        self.assertIn('skipped-functions=["a-worker"]', lines)
        self.assertIn("any-present=true", lines)
        self.assertIn("::notice::Function a-worker does not exist", stdout)

    def test_succeeds_when_nothing_exists(self) -> None:
        """It exits zero with an empty targets file when no function exists yet."""
        code, scratch, _ = self.run_command({"a-api": ["live"]}, FakeAws({"a-api": (254, NOT_FOUND)}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {})
        self.assertIn("any-present=false", (scratch / "output").read_text().splitlines())

    def test_fails_on_other_errors(self) -> None:
        """It exits non-zero and leaves the targets file alone when a lookup is denied."""
        code, scratch, _ = self.run_command({"a-api": ["live"]}, FakeAws({"a-api": (254, ACCESS_DENIED)}))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {"a-api": ["live"]})

    def test_fails_on_a_malformed_targets_file(self) -> None:
        """It exits non-zero when the targets file is not a map of alias lists."""
        code, _, _ = self.run_command({"a-api": "live"}, FakeAws({}))
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
