"""Offline release contract: no GitHub/GHCR writes."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from publication import Manifest  # noqa: E402
from release import Candidate, GitHub, draft_fingerprint, finish, preflight, require_ci  # noqa: E402

SHA = "1" * 40
VERSION = "v0.3.3"
DIGESTS = {"backend": "sha256:" + "a" * 64, "frontend": "sha256:" + "b" * 64}


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.candidate = Candidate(VERSION, SHA, "31")
        self.git = Mock()
        self.git.tag.return_value = None
        self.git.main_sha.return_value = SHA
        self.github = Mock()
        self.draft = {
            "id": 31,
            "tag_name": VERSION,
            "draft": True,
            "target_commitish": "main",
            "prerelease": False,
        }
        self.github.release.return_value = self.draft
        self.fingerprint = draft_fingerprint(self.draft)
        self.github.releases.return_value = [self.draft]
        self.github.create_tag.side_effect = lambda _: setattr(
            self.git.tag, "return_value", SHA
        )
        self.github.publish.side_effect = lambda _: self.draft.update(draft=False)
        self.registry = Mock()
        self.registry.get.side_effect = lambda c, _: Manifest(
            DIGESTS[c], (SHA, VERSION)
        )
        self.registry.identity.side_effect = lambda _, manifest: manifest.identity
        self.receipt = {
            "source_sha": SHA,
            "version": VERSION,
            "channel": "release",
            "run_id": "71",
            "run_attempt": "2",
            "digests": DIGESTS.copy(),
        }

    def finalize(self):
        return finish(
            self.candidate,
            self.github,
            self.git,
            self.registry,
            self.receipt,
            "71",
            "2",
            self.fingerprint,
        )

    def untouched(self):
        self.github.create_tag.assert_not_called()
        self.github.publish.assert_not_called()

    def test_already_published_release_never_reenters_promotion(self):
        self.draft["draft"] = False
        self.git.tag.return_value = SHA
        with self.assertRaisesRegex(ValueError, "already published"):
            preflight(self.candidate, self.github, self.git, 42)
        self.github.runs.assert_not_called()
        self.untouched()

    def test_missing_draft_or_tag_write_failure_never_publishes(self):
        self.github.release.side_effect = RuntimeError("no draft access")
        with self.assertRaisesRegex(RuntimeError, "no draft access"):
            self.finalize()
        self.untouched()
        self.github.release.side_effect = None
        self.github.create_tag.side_effect = RuntimeError("GitHub ref conflict")
        with self.assertRaisesRegex(RuntimeError, "GitHub ref conflict"):
            self.finalize()
        self.github.publish.assert_not_called()

    def test_publish_binds_tag_and_prerelease_in_the_patch(self):
        github = GitHub("Tyron2k/Capado")
        with patch.object(github, "api") as api:
            github.publish(self.candidate)
        path, *args = api.call_args.args
        self.assertEqual(path, "releases/31")
        self.assertIn("tag_name=v0.3.3", args)
        self.assertIn("prerelease=false", args)
        self.assertIn("draft=false", args)
        self.assertIn(f"target_commitish={SHA}", args)

    def test_accepts_the_same_legacy_image_labels_as_the_publisher(self):
        self.registry.get.side_effect = lambda c, _: Manifest(
            DIGESTS[c], (SHA, "0.3.3")
        )
        self.registry.identity.side_effect = lambda _, manifest: manifest.identity
        self.finalize()
        self.github.publish.assert_called_once_with(self.candidate)

    def test_draft_changes_block_both_writes(self):
        for key in ("name", "body", "target_commitish"):
            with (
                patch.dict(self.draft, {key: SHA}),
                self.assertRaisesRegex(ValueError, "changed"),
            ):
                self.finalize()
        self.untouched()

    def test_historical_candidate_cannot_use_unpinned_draft(self):
        self.git.main_sha.return_value = "2" * 40
        with self.assertRaisesRegex(ValueError, "historical"):
            preflight(self.candidate, self.github, self.git, 42)
        self.github.runs.assert_not_called()
        self.untouched()

    def test_bad_inputs(self):
        for version, sha, release_id in [
            ("0.3.3", SHA, "31"),
            (VERSION, SHA[:7], "31"),
            (VERSION, SHA, "31?foo"),
            ("v0.03.3", SHA, "31"),
        ]:
            with self.assertRaises(ValueError):
                Candidate(version, sha, release_id)

    def test_exact_manual_ci_and_gate_required(self):
        run = dict(
            id=19,
            run_attempt=2,
            head_sha=SHA,
            event="workflow_dispatch",
            status="completed",
            conclusion="success",
            head_repository={"id": 42},
        )
        self.github.runs.return_value = [run]
        gate = dict(name="CI passed", status="completed", conclusion="success")
        self.github.jobs.return_value = [gate]
        self.assertEqual(require_ci(self.github, self.candidate, 42), 19)
        self.github.jobs.assert_called_once_with(19, 2)
        for key, wrong in [
            ("head_sha", "2" * 40),
            ("event", "push"),
            ("conclusion", "failure"),
            ("head_repository", {"id": 7}),
        ]:
            with patch.dict(run, {key: wrong}), self.assertRaises(ValueError):
                require_ci(self.github, self.candidate, 42)
        gate["conclusion"] = "skipped"
        with self.assertRaises(ValueError):
            require_ci(self.github, self.candidate, 42)

    def test_receipt_must_be_current_exact_release(self):
        for key, wrong in [
            ("source_sha", "2" * 40),
            ("version", "v0.3.2"),
            ("channel", "edge"),
            ("run_id", "72"),
            ("run_attempt", "1"),
            ("digests", {"backend": DIGESTS["backend"]}),
        ]:
            with patch.dict(self.receipt, {key: wrong}), self.assertRaises(ValueError):
                self.finalize()
        self.untouched()

    def test_mismatched_registry_leaves_draft_private(self):
        self.registry.get.return_value = None
        self.registry.get.side_effect = None
        with self.assertRaises(ValueError):
            self.finalize()
        self.untouched()

    def test_draft_tag_and_collision_are_checked(self):
        for key, wrong in [
            ("tag_name", "v0.3.2"),
            ("id", 18),
            ("prerelease", True),
            ("target_commitish", "other"),
        ]:
            with patch.dict(self.draft, {key: wrong}), self.assertRaises(ValueError):
                self.finalize()
        self.github.releases.return_value.append(dict(self.draft, id=99))
        with self.assertRaises(ValueError):
            self.finalize()
        self.github.releases.return_value.pop()
        self.git.tag.return_value = "2" * 40
        with self.assertRaises(ValueError):
            self.finalize()
        self.untouched()

    def test_publishes_only_after_registry_and_is_idempotent(self):
        self.finalize()
        self.assertEqual(self.registry.get.call_count, 2)
        self.github.create_tag.assert_called_once_with(self.candidate)
        self.github.publish.assert_called_once_with(self.candidate)
        self.finalize()
        self.github.create_tag.assert_called_once()
        self.github.publish.assert_called_once()

    def test_rechecks_tag_and_draft_after_tag_create(self):
        self.github.create_tag.side_effect = lambda _: setattr(
            self.git.tag, "return_value", "2" * 40
        )
        with self.assertRaises(ValueError):
            self.finalize()
        self.github.publish.assert_not_called()
