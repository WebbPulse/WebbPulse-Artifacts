import hashlib
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

import build_lambda_zip as subject

UV_LOCK = """
version = 1

[[package]]
name = "demo"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{deps}]

[package.metadata]
requires-dist = [{requires}]

[[package]]
name = "boto3"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
"""


def write_uv_lock(directory: Path, requires: list[str]) -> Path:
    """Write a minimal uv.lock whose root package declares the given names.

    Args:
        directory: Where the lock is written.
        requires: Distribution names the root package declares.

    Returns:
        The lock path.
    """
    lock = directory / "uv.lock"
    entries = ", ".join(f'{{ name = "{name}" }}' for name in requires)
    lock.write_text(UV_LOCK.format(deps=entries, requires=entries))
    return lock


def make_tree(root: Path, files: dict[str, bytes]) -> None:
    """Create files under a root.

    Args:
        root: The directory files are created under.
        files: Relative paths mapped to their contents.
    """
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class HandlerTests(unittest.TestCase):
    """split_handler."""
    def test_splits_module_and_attribute(self):
        """It splits module and attribute."""
        self.assertEqual(subject.split_handler("app.main.handler"), ("app.main", "handler"))

    def test_rejects_a_bare_name(self):
        """It rejects a bare name."""
        with self.assertRaises(subject.BuildError):
            subject.split_handler("handler")

    def test_rejects_a_colon_form(self):
        """It rejects a colon form."""
        with self.assertRaises(subject.BuildError):
            subject.split_handler("app.main:handler")


class ExpandLinesTests(unittest.TestCase):
    """expand_lines."""

    def test_splits_multi_line_and_repeated_values(self):
        """It splits multi line and repeated values."""
        self.assertEqual(subject.expand_lines(["backend/app\n  \n shared \n", "extra"]), ["backend/app", "shared", "extra"])


class AwsSdkTests(unittest.TestCase):
    """resolve_keep_aws_sdk."""
    def test_auto_keeps_a_declared_boto3_in_uv_lock(self):
        """It auto keeps a declared boto3 in uv lock."""
        with tempfile.TemporaryDirectory() as scratch:
            lock = write_uv_lock(Path(scratch), ["boto3", "fastapi"])
            self.assertTrue(subject.resolve_keep_aws_sdk("auto", lock))

    def test_auto_strips_a_transitive_boto3_in_uv_lock(self):
        """It auto strips a transitive boto3 in uv lock."""
        with tempfile.TemporaryDirectory() as scratch:
            lock = write_uv_lock(Path(scratch), ["fastapi"])
            self.assertFalse(subject.resolve_keep_aws_sdk("auto", lock))

    def test_auto_reads_requirements(self):
        """It auto reads requirements."""
        with tempfile.TemporaryDirectory() as scratch:
            requirements = Path(scratch) / "requirements.txt"
            requirements.write_text("--index-url https://example\nBotocore==1.2.3 \\\n    --hash=sha256:00\nfastapi==1\n")
            self.assertTrue(subject.resolve_keep_aws_sdk("auto", requirements))
            requirements.write_text("fastapi==1\n")
            self.assertFalse(subject.resolve_keep_aws_sdk("auto", requirements))

    def test_explicit_modes_win(self):
        """It explicit modes win."""
        with tempfile.TemporaryDirectory() as scratch:
            lock = write_uv_lock(Path(scratch), ["boto3"])
            self.assertFalse(subject.resolve_keep_aws_sdk("false", lock))
            self.assertTrue(subject.resolve_keep_aws_sdk("true", lock))


class StripTests(unittest.TestCase):
    """strip_tree."""
    def tree(self, root: Path) -> None:
        """Populate a package with every kind of entry strip_tree handles.

        Args:
            root: The package directory.
        """
        make_tree(
            root,
            {
                "boto3/__init__.py": b"",
                "boto3-1.0.0.dist-info/METADATA": b"",
                "botocore/__init__.py": b"",
                "s3transfer/__init__.py": b"",
                "pkg/__init__.py": b"",
                "pkg/tests/test_pkg.py": b"",
                "pkg/__pycache__/x.cpython-313.pyc": b"",
                "pkg/stray.pyc": b"",
                "pkg/data/keep.txt": b"",
                "app/main.py": b"",
                "app/docs/readme.md": b"",
            },
        )

    def test_strips_tests_caches_and_aws_sdk(self):
        """It strips tests caches and aws sdk."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.tree(root)
            subject.strip_tree(root, keep_aws_sdk=False, exclude_patterns=["app/docs"])
            remaining = sorted(name for name, _ in subject.collect_files(root))
            self.assertEqual(remaining, ["app/main.py", "pkg/__init__.py", "pkg/data/keep.txt"])

    def test_keeps_aws_sdk_when_asked(self):
        """It keeps aws sdk when asked."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.tree(root)
            subject.strip_tree(root, keep_aws_sdk=True, exclude_patterns=[])
            remaining = {name for name, _ in subject.collect_files(root)}
            self.assertIn("boto3/__init__.py", remaining)
            self.assertIn("botocore/__init__.py", remaining)


class ZipTests(unittest.TestCase):
    """write_deterministic_zip."""
    def build_zip(self, root: Path, files: dict[str, bytes], zip_name: str) -> tuple[str, bytes]:
        """Create a tree with an executable bin/run and zip it.

        Args:
            root: The tree directory.
            files: Relative paths mapped to their contents.
            zip_name: File name of the zip, written beside the tree.

        Returns:
            The content hash and the zip bytes.
        """
        make_tree(root, files)
        script = root / "bin/run"
        script.chmod(0o755)
        zip_path = root.parent / zip_name
        content_hash, _ = subject.write_deterministic_zip(subject.collect_files(root), zip_path)
        return content_hash, zip_path.read_bytes()

    def test_identical_trees_give_identical_bytes_whatever_the_mtime(self):
        """It identical trees give identical bytes whatever the mtime."""
        files = {"b.py": b"b", "a/__init__.py": b"a", "bin/run": b"#!/bin/sh\n"}
        with tempfile.TemporaryDirectory() as scratch:
            first_root = Path(scratch) / "one" / "tree"
            second_root = Path(scratch) / "two" / "tree"
            first_hash, first_bytes = self.build_zip(first_root, files, "one.zip")
            second_hash, second_bytes = self.build_zip(second_root, dict(reversed(files.items())), "two.zip")
            os.utime(second_root / "b.py", (1, 1))
            third_hash, _ = subject.write_deterministic_zip(subject.collect_files(second_root), Path(scratch) / "three.zip")
            self.assertEqual(first_hash, second_hash)
            self.assertEqual(first_hash, third_hash)
            self.assertEqual(hashlib.sha256(first_bytes).digest(), hashlib.sha256(second_bytes).digest())

    def test_entries_are_sorted_with_fixed_time_and_modes(self):
        """It entries are sorted with fixed time and modes."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "tree"
            self.build_zip(root, {"z.py": b"", "a.py": b"", "bin/run": b""}, "out.zip")
            with zipfile.ZipFile(Path(scratch) / "out.zip") as archive:
                infos = archive.infolist()
            self.assertEqual([info.filename for info in infos], ["a.py", "bin/run", "z.py"])
            self.assertTrue(all(info.date_time == subject.ZIP_EPOCH for info in infos))
            modes = {info.filename: stat.S_IMODE(info.external_attr >> 16) for info in infos}
            self.assertEqual(modes, {"a.py": 0o644, "bin/run": 0o755, "z.py": 0o644})

    def test_content_change_changes_the_hash(self):
        """It content change changes the hash."""
        with tempfile.TemporaryDirectory() as scratch:
            first, _ = self.build_zip(Path(scratch) / "one" / "tree", {"a.py": b"1", "bin/run": b""}, "one.zip")
            second, _ = self.build_zip(Path(scratch) / "two" / "tree", {"a.py": b"2", "bin/run": b""}, "two.zip")
            self.assertNotEqual(first, second)


class ImporttimeTests(unittest.TestCase):
    """The importtime parsing, rendering and probe."""
    def test_parses_and_ranks(self):
        """It parses and ranks."""
        stderr = "\n".join(
            [
                "import time: self [us] | cumulative | imported package",
                "import time:       100 |        100 |   json.decoder",
                "import time:       200 |        300 | json",
                "import time:      1000 |       5000 | app.main",
                "Traceback: unrelated",
            ]
        )
        rows = subject.parse_importtime(stderr)
        self.assertEqual([row[3] for row in rows], ["json.decoder", "json", "app.main"])
        summary = subject.render_summary("app.main.handler", rows, 2, 0, "")
        self.assertIn("**5.0 ms**", summary)
        self.assertIn("`app.main`", summary)
        self.assertNotIn("json.decoder", summary)

    def test_runs_a_real_probe(self):
        """It runs a real probe."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch)
            make_tree(stage, {"app/__init__.py": b"", "app/main.py": b"import json\n\ndef handler(event, context):\n    return event\n"})
            args = subject.parse_args(["importtime", "--stage-dir", str(stage), "--handler", "app.main.handler", "--top", "5"])
            summary_path = stage / "summary.md"
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary_path)
            try:
                self.assertEqual(subject.importtime(args), 0)
            finally:
                del os.environ["GITHUB_STEP_SUMMARY"]
            self.assertIn("Handler module cumulative import", summary_path.read_text())
            missing = subject.parse_args(["importtime", "--stage-dir", str(stage), "--handler", "app.main.nope"])
            self.assertNotEqual(subject.importtime(missing), 0)


if __name__ == "__main__":
    unittest.main()
