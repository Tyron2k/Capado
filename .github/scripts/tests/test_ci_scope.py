"""Exercise the change classifier on real local Git merges."""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

CLASSIFIER = Path(__file__).resolve().parents[1] / "ci_docs_only.py"
WORKFLOW = CLASSIFIER.parents[1] / "workflows/ci.yml"
CLASSIFIER_REL = ".github/scripts/ci_docs_only.py"


class CiScopeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        (self.root / "README.md").write_text("baseline")
        self.git("add", ".")
        self.git("commit", "-m", "baseline")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "feature")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    def merge(self, files):
        for name, contents in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if contents is None:
                path.symlink_to("../README.md")
            else:
                path.write_text(contents)
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", "feature")
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "main")
        self.git("merge", "--no-ff", "feature", "-m", "pull request merge")
        return head

    def classify(self, base, head):
        return subprocess.check_output(
            [sys.executable, str(CLASSIFIER), base, head],
            cwd=self.root,
            text=True,
        ).strip()

    def seed_trusted_classifier(self):
        self.git("checkout", "main")
        script = self.root / CLASSIFIER_REL
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_bytes(CLASSIFIER.read_bytes())
        self.git("add", CLASSIFIER_REL)
        self.git("commit", "-m", "trusted classifier")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "feature")
        self.git("rebase", "main")

    def workflow_classify(self, head):
        step = WORKFLOW.read_text().split("        id: scope\n", 1)[1]
        step = step.split("        run: |\n", 1)[1].split("\n      - ", 1)[0]
        output = self.root / "step-output"
        subprocess.run(
            ["bash", "-c", textwrap.dedent(step)],
            cwd=self.root,
            check=True,
            capture_output=True,
            env=os.environ
            | {
                "BASE_SHA": self.base,
                "HEAD_SHA": head,
                "GITHUB_OUTPUT": str(output),
            },
        )
        return output.read_text().strip()

    def test_workflow_uses_real_trusted_base_classifier(self):
        self.seed_trusted_classifier()
        head = self.merge({"docs/README.md": "one"})
        self.assertEqual(self.workflow_classify(head), "docs-only=true")

    def test_changed_classifier_in_pr_cannot_skip(self):
        self.seed_trusted_classifier()
        head = self.merge({CLASSIFIER_REL: 'print("true")\n', "docs/README.md": "one"})
        self.assertEqual(self.workflow_classify(head), "docs-only=false")

    def test_missing_trusted_classifier_never_skips(self):
        head = self.merge({CLASSIFIER_REL: 'print("true")\n', "docs/README.md": "one"})
        self.assertEqual(self.workflow_classify(head), "docs-only=false")

    def test_only_regular_markdown_in_docs(self):
        head = self.merge({"docs/README.md": "one", "docs/de/übung.md": "zwei"})
        self.assertEqual(self.classify(self.base, head), "true")

    def test_workflow_shallow_checkout_proves_only_available_parents(self):
        head = self.merge({"docs/README.md": "one"})
        with tempfile.TemporaryDirectory() as directory:
            for depth, expected in ((1, "false"), (2, "true")):
                clone = Path(directory) / str(depth)
                subprocess.run(
                    [
                        "git",
                        "clone",
                        "--quiet",
                        f"--depth={depth}",
                        self.root.as_uri(),
                        str(clone),
                    ],
                    check=True,
                    capture_output=True,
                )
                actual = subprocess.check_output(
                    [sys.executable, str(CLASSIFIER), self.base, head],
                    cwd=clone,
                    text=True,
                ).strip()
                self.assertEqual(actual, expected)

    def test_mixed_code_never_skips(self):
        head = self.merge({"docs/README.md": "one", "frontend/a.ts": "const a = 1"})
        self.assertEqual(self.classify(self.base, head), "false")

    def test_symlink_never_skips(self):
        head = self.merge({"docs/example.md": None})
        self.assertEqual(self.classify(self.base, head), "false")

    def test_non_markdown_under_docs_never_skips(self):
        head = self.merge({"docs/build.py": "pass"})
        self.assertEqual(self.classify(self.base, head), "false")

    def test_empty_or_wrong_parent_never_skips(self):
        head = self.merge({})
        self.assertEqual(self.classify(self.base, head), "false")
        self.assertEqual(self.classify("0" * 40, head), "false")

    def test_real_markdown_with_wrong_head_never_skips(self):
        self.merge({"docs/README.md": "one"})
        self.assertEqual(self.classify(self.base, "0" * 40), "false")
