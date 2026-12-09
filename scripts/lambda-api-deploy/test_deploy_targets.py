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
THROTTLED = "An error occurred (ThrottlingException) when calling the GetFunction operation: Rate exceeded"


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


class LookupFunctionTests(unittest.TestCase):
    """lookup_function."""

    def test_present_function(self) -> None:
        """It is present when GetFunction succeeds, and calls GetFunction in the given region."""
        fake = FakeAws({"app-api": (0, "")})
        self.assertEqual(subject.lookup_function("app-api", "us-west-2", fake)[0], "present")
        self.assertEqual(fake.calls[0][:3], ["aws", "lambda", "get-function"])
        self.assertIn("us-west-2", fake.calls[0])

    def test_absent_function(self) -> None:
        """It is absent when Lambda answers ResourceNotFoundException."""
        state, _ = subject.lookup_function("app-api", "us-west-2", FakeAws({"app-api": (254, NOT_FOUND)}))
        self.assertEqual(state, "absent")

    def test_denied_function(self) -> None:
        """It is denied when Lambda answers AccessDeniedException, with the error line."""
        state, detail = subject.lookup_function("app-api", "us-west-2", FakeAws({"app-api": (254, ACCESS_DENIED)}))
        self.assertEqual(state, "denied")
        self.assertIn("AccessDeniedException", detail)

    def test_other_errors_fail(self) -> None:
        """It raises on any other error, naming the function and the error."""
        with self.assertRaisesRegex(subject.PresenceError, "app-api.*ThrottlingException"):
            subject.lookup_function("app-api", "us-west-2", FakeAws({"app-api": (254, THROTTLED)}))

    def test_a_failure_with_no_stderr_fails(self) -> None:
        """It raises with the exit code when the CLI fails silently."""
        with self.assertRaisesRegex(subject.PresenceError, "exit code 255"):
            subject.lookup_function("app-api", "us-west-2", FakeAws({"app-api": (255, "")}))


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
        """It raises on the first lookup that fails for another reason, access denied included by default."""
        fake = FakeAws({"a-api": (254, NOT_FOUND), "a-worker": (254, ACCESS_DENIED)})
        with self.assertRaisesRegex(subject.PresenceError, "Could not check whether a-worker exists"):
            subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake)

    def test_allow_unprovisioned_skips_denied_functions(self) -> None:
        """With allow_unprovisioned it skips denied functions as not provisioned, with their own notice."""
        fake = FakeAws({"a-api": (254, ACCESS_DENIED), "a-worker": (254, NOT_FOUND)})
        plan = subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake, allow_unprovisioned=True)
        self.assertEqual(plan.outputs()["skipped-functions"], '["a-api","a-worker"]')
        self.assertEqual(plan.outputs()["any-present"], "false")
        notices = plan.notices("us-west-2", "production")
        self.assertIn("AccessDeniedException", notices[0])
        self.assertIn("does not exist", notices[1])

    def test_allow_unprovisioned_still_fails_a_role_that_reads_a_sibling(self) -> None:
        """It fails when one target is denied while another can be read: the role is broken."""
        fake = FakeAws({"a-api": (0, ""), "a-worker": (254, ACCESS_DENIED)})
        with self.assertRaisesRegex(subject.PresenceError, "refused GetFunction on a-worker but can read a-api"):
            subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake, allow_unprovisioned=True)

    def test_allow_unprovisioned_still_fails_other_errors(self) -> None:
        """It still raises on errors other than not found and access denied."""
        with self.assertRaises(subject.PresenceError):
            subject.plan_presence(
                ["a-api"], "us-west-2", FakeAws({"a-api": (254, THROTTLED)}), allow_unprovisioned=True
            )


class PresenceCommandTests(unittest.TestCase):
    """The presence command."""

    def run_command(self, targets: object, fake: FakeAws, *extra: str) -> tuple[int, Path, str]:
        """Run presence against a targets file in a scratch directory.

        Args:
            targets: The JSON written to the targets file.
            fake: The AWS CLI stand-in.
            *extra: More presence arguments.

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
                        *extra,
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

    def test_require_deploy_fails_on_a_missing_function(self) -> None:
        """With --require-deploy it exits non-zero, naming the function, and leaves the targets file alone."""
        targets = {"a-api": ["live"], "a-worker": ["live"]}
        fake = FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND)})
        code, scratch, _ = self.run_command(targets, fake, "--require-deploy")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), targets)
        self.assertFalse((scratch / "output").exists())

    def test_allow_unprovisioned_passes_on_access_denied(self) -> None:
        """With --allow-unprovisioned a denied lookup is a notice and a green, empty plan."""
        code, scratch, stdout = self.run_command(
            {"a-api": ["live"]}, FakeAws({"a-api": (254, ACCESS_DENIED)}), "--allow-unprovisioned"
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {})
        self.assertIn("any-present=false", (scratch / "output").read_text().splitlines())
        self.assertIn("::notice::The deploy role may not read function a-api", stdout)

    def test_allow_unprovisioned_overrides_require_deploy_for_unprovisioned_targets(self) -> None:
        """With both switches a missing function is skipped with a notice, not failed."""
        code, scratch, _ = self.run_command(
            {"a-api": ["live"], "a-worker": ["live"]},
            FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND)}),
            "--require-deploy",
            "--allow-unprovisioned",
        )
        self.assertEqual(code, 0)
        self.assertIn('skipped-functions=["a-worker"]', (scratch / "output").read_text().splitlines())

    def test_require_deploy_passes_when_every_function_exists(self) -> None:
        """With --require-deploy it behaves as before when nothing is skipped."""
        code, scratch, _ = self.run_command({"a-api": ["live"]}, FakeAws({"a-api": (0, "")}), "--require-deploy")
        self.assertEqual(code, 0)
        self.assertIn("any-present=true", (scratch / "output").read_text().splitlines())


SHA_NEW = "bmV3LWNvZGUtc2hhMjU2LWJhc2U2NC1lbmNvZGVkLXZhbHVlMTI="
SHA_OLD = "b2xkLWNvZGUtc2hhMjU2LWJhc2U2NC1lbmNvZGVkLXZhbHVlMTI="


class FakeLambda:
    """Answers get-alias and get-function-configuration calls from tables of alias versions and code hashes."""

    def __init__(
        self,
        aliases: dict[tuple[str, str], str],
        hashes: dict[tuple[str, str], str],
        failures: dict[str, str] | None = None,
    ) -> None:
        """Store the answers.

        Args:
            aliases: (function, alias) mapped to the version the alias points at.
            hashes: (function, version) mapped to that version's CodeSha256.
            failures: AWS CLI operation mapped to the stderr it fails with.
        """
        self.aliases = aliases
        self.hashes = hashes
        self.failures = failures or {}
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result.
        """
        arguments = list(command)
        self.calls.append(arguments)
        operation = arguments[2]
        if operation in self.failures:
            return subprocess.CompletedProcess(arguments, 254, stdout="", stderr=self.failures[operation])
        function = arguments[arguments.index("--function-name") + 1]
        if operation == "get-alias":
            answer = self.aliases[(function, arguments[arguments.index("--name") + 1])]
        else:
            answer = self.hashes[(function, arguments[arguments.index("--qualifier") + 1])]
        return subprocess.CompletedProcess(arguments, 0, stdout=answer + "\n", stderr="")


class VerifyAliasesTests(unittest.TestCase):
    """verify_aliases."""

    published = {"a-api": subject.Published(version="7", code_sha256=SHA_NEW)}

    def verify(self, fake: FakeLambda, source_code_hash: str = SHA_NEW) -> list[str]:
        """Verify a single api:live target against the fake.

        Args:
            fake: The AWS CLI stand-in.
            source_code_hash: The expected CodeSha256.

        Returns:
            The problems found.
        """
        with contextlib.redirect_stdout(io.StringIO()):
            return subject.verify_aliases({"a-api": ["live"]}, self.published, source_code_hash, "us-west-2", fake)

    def test_alias_on_the_published_version_with_the_expected_hash(self) -> None:
        """It finds nothing wrong, reading the alias and then the configuration of its version."""
        fake = FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_NEW})
        self.assertEqual(self.verify(fake), [])
        self.assertEqual([call[2] for call in fake.calls], ["get-alias", "get-function-configuration"])
        self.assertIn("7", fake.calls[1])

    def test_alias_on_another_version(self) -> None:
        """It reports an alias that is not on the version this run published."""
        fake = FakeLambda({("a-api", "live"): "6"}, {("a-api", "6"): SHA_NEW})
        problems = self.verify(fake)
        self.assertEqual(len(problems), 1)
        self.assertIn("a-api:live is on version 6, not version 7", problems[0])

    def test_hash_mismatch(self) -> None:
        """It reports a version whose CodeSha256 is not source-code-hash."""
        fake = FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_OLD})
        problems = self.verify(fake)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"CodeSha256 {SHA_OLD}, not the expected {SHA_NEW}", problems[0])

    def test_without_source_code_hash_checks_the_published_hash(self) -> None:
        """It compares against the CodeSha256 recorded at publish when source-code-hash is empty."""
        self.assertEqual(self.verify(FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_NEW}), ""), [])
        self.assertEqual(len(self.verify(FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_OLD}), "")), 1)

    def test_reports_every_wrong_alias(self) -> None:
        """It checks every alias of every function and reports each wrong one."""
        fake = FakeLambda(
            {("a-api", "live"): "6", ("a-api", "canary"): "7", ("a-worker", "live"): "3"},
            {("a-api", "7"): SHA_NEW, ("a-worker", "3"): SHA_OLD},
        )
        published = {**self.published, "a-worker": subject.Published(version="3", code_sha256=SHA_NEW)}
        with contextlib.redirect_stdout(io.StringIO()):
            problems = subject.verify_aliases(
                {"a-api": ["live", "canary"], "a-worker": ["live"]}, published, SHA_NEW, "us-west-2", fake
            )
        self.assertEqual(len(problems), 2)
        self.assertIn("a-api:live", problems[0])
        self.assertIn("a-worker:live", problems[1])

    def test_a_failed_read_raises(self) -> None:
        """It raises when GetAlias fails."""
        fake = FakeLambda({}, {}, {"get-alias": "An error occurred (AccessDeniedException) when calling GetAlias"})
        with self.assertRaisesRegex(subject.VerifyError, "alias live of a-api.*AccessDeniedException"):
            self.verify(fake)

    def test_an_unpublished_target_raises(self) -> None:
        """It raises when a deployed function has no published version."""
        with self.assertRaisesRegex(subject.VerifyError, "a-worker"):
            subject.verify_aliases({"a-worker": ["live"]}, self.published, SHA_NEW, "us-west-2", FakeLambda({}, {}))


class VerifyCommandTests(unittest.TestCase):
    """The verify command."""

    def run_command(self, published: object, fake: FakeLambda) -> int:
        """Run verify against files in a scratch directory.

        Args:
            published: The JSON written to the published file.
            fake: The AWS CLI stand-in.

        Returns:
            The exit code.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (scratch / "targets.json").write_text(json.dumps({"a-api": ["live"]}))
        (scratch / "published.json").write_text(json.dumps(published))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return subject.main(
                [
                    "verify",
                    "--targets",
                    str(scratch / "targets.json"),
                    "--published",
                    str(scratch / "published.json"),
                    "--region",
                    "us-west-2",
                    "--source-code-hash",
                    SHA_NEW,
                ],
                runner=fake,
            )

    def test_passes_when_the_alias_is_right(self) -> None:
        """It exits zero when the alias serves what was published."""
        fake = FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_NEW})
        self.assertEqual(self.run_command({"a-api": {"version": "7", "code_sha256": SHA_NEW}}, fake), 0)

    def test_fails_when_the_alias_is_wrong(self) -> None:
        """It exits non-zero when the alias is on another version."""
        fake = FakeLambda({("a-api", "live"): "6"}, {("a-api", "6"): SHA_NEW})
        self.assertEqual(self.run_command({"a-api": {"version": "7", "code_sha256": SHA_NEW}}, fake), 1)

    def test_fails_on_a_malformed_published_file(self) -> None:
        """It exits non-zero when the published file is not a map of version records."""
        self.assertEqual(self.run_command({"a-api": "7"}, FakeLambda({}, {})), 1)


if __name__ == "__main__":
    unittest.main()
