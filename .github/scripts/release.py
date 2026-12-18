"""Validate a manual Capado candidate and publish its existing draft last."""

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from publication import (
    COMPONENTS,
    DIGEST,
    Registry,
    matching,
    release_tag,
    validate,
    version,
)


def command(*args):
    return subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=90
    ).stdout


@dataclass(frozen=True)
class Candidate:
    tag: str
    sha: str
    release_id: str

    def __post_init__(self):
        if validate("release", self.tag, self.sha) != self.tag:
            raise ValueError("Use a canonical release tag with a v prefix.")
        if not re.fullmatch(r"[1-9][0-9]{0,18}", self.release_id):
            raise ValueError("Use the numeric ID of the existing GitHub draft.")


class Git:
    def require_main_history(self, sha):
        command(
            "git",
            "fetch",
            "--no-tags",
            "origin",
            "+refs/heads/main:refs/remotes/origin/main",
        )
        if command("git", "cat-file", "-t", sha).strip() != "commit":
            raise ValueError("Candidate is not a commit.")
        command("git", "merge-base", "--is-ancestor", sha, "refs/remotes/origin/main")

    def main_sha(self):
        return command("git", "rev-parse", "refs/remotes/origin/main").strip()

    def tag(self, tag):
        # --exit-code is deliberately omitted: an empty *successful* response
        # means the tag does not exist; auth and transport errors must propagate.
        ref = f"refs/tags/{tag}"
        refs = {
            name: sha
            for sha, name in (
                line.split("\t")
                for line in command(
                    "git", "ls-remote", "origin", ref, ref + "^{}"
                ).splitlines()
            )
        }
        return refs.get(ref + "^{}", refs.get(ref))


class GitHub:
    def __init__(self, repository):
        self.repository = repository

    def api(self, path, *flags):
        return json.loads(
            command("gh", "api", *flags, f"repos/{self.repository}/{path}")
        )

    def runs(self, sha):
        pages = self.api(
            "actions/workflows/ci.yml/runs?"
            f"head_sha={sha}&event=workflow_dispatch&status=success&per_page=100",
            "--paginate",
            "--slurp",
        )
        return [run for page in pages for run in page["workflow_runs"]]

    def jobs(self, run_id, attempt):
        pages = self.api(
            f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
            "--paginate",
            "--slurp",
        )
        return [job for page in pages for job in page["jobs"]]

    def releases(self):
        pages = self.api("releases?per_page=100", "--paginate", "--slurp")
        return [release for page in pages for release in page]

    def release(self, release_id):
        return self.api(f"releases/{release_id}")

    def create_tag(self, candidate):
        self.api(
            "git/refs",
            "--method",
            "POST",
            "-f",
            f"ref=refs/tags/{candidate.tag}",
            "-f",
            f"sha={candidate.sha}",
        )

    def publish(self, candidate):
        return self.api(
            f"releases/{candidate.release_id}",
            "--method",
            "PATCH",
            "-F",
            "draft=false",
            "-F",
            f"prerelease={str(version(candidate.tag)[2]).lower()}",
            "-f",
            f"tag_name={candidate.tag}",
            "-f",
            f"target_commitish={candidate.sha}",
        )


def require_ci(github, candidate, repo_id):
    for run in github.runs(candidate.sha):
        if (
            run["head_sha"] != candidate.sha
            or run["event"] != "workflow_dispatch"
            or run["status"] != "completed"
            or run["conclusion"] != "success"
            or (run.get("head_repository") or {}).get("id") != repo_id
        ):
            continue
        if any(
            job["name"] == "CI passed"
            and job["status"] == "completed"
            and job["conclusion"] == "success"
            for job in github.jobs(run["id"], run["run_attempt"])
        ):
            return run["id"]
    raise ValueError(
        "No matching successful manual CI with CI passed on the exact candidate."
    )


def draft_fingerprint(draft):
    fields = ("name", "body", "tag_name", "target_commitish", "prerelease")
    snapshot = json.dumps([draft.get(field) for field in fields], ensure_ascii=True)
    return hashlib.sha256(snapshot.encode()).hexdigest()


def release_state(candidate, github, git, expected_fingerprint=None):
    version_matches = {
        release["id"]
        for release in github.releases()
        if release["tag_name"] in {candidate.tag, candidate.tag.removeprefix("v")}
    }
    draft = github.release(candidate.release_id)
    release_id = int(candidate.release_id)
    if (
        version_matches != {release_id}
        or draft["id"] != release_id
        or draft["tag_name"] != candidate.tag
        or draft["target_commitish"] not in {"main", candidate.sha}
        or draft["prerelease"] != version(candidate.tag)[2]
    ):
        raise ValueError(
            "The chosen draft does not match the candidate, or the release version is already taken."
        )
    if (
        expected_fingerprint is not None
        and draft_fingerprint(draft) != expected_fingerprint
    ):
        raise ValueError(
            "The release draft changed after validation; review it and rerun all jobs."
        )
    tag_sha = git.tag(candidate.tag)
    if tag_sha not in {None, candidate.sha} or (not draft["draft"] and tag_sha is None):
        raise ValueError(
            "The Git tag does not point to the approved release candidate."
        )
    return draft, tag_sha


def preflight(candidate, github, git, repo_id):
    draft, _ = release_state(candidate, github, git)
    if not draft["draft"]:
        raise ValueError(
            "This GitHub release is already published; no images will be written."
        )
    if draft["target_commitish"] == "main" and candidate.sha != git.main_sha():
        raise ValueError(
            "Pin the draft target to the approved SHA for a historical candidate."
        )
    return require_ci(github, candidate, repo_id), draft_fingerprint(draft)


def finish(candidate, github, git, registry, receipt, run_id, attempt, fingerprint):
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("Missing or invalid preflight draft fingerprint.")
    digests = receipt.get("digests", {})
    if (
        receipt.get("channel") != "release"
        or receipt.get("source_sha") != candidate.sha
        or receipt.get("version") != candidate.tag
        or receipt.get("run_id") != run_id
        or receipt.get("run_attempt") != attempt
        or set(digests) != set(COMPONENTS)
        or not all(
            isinstance(digest, str) and DIGEST.fullmatch(digest)
            for digest in digests.values()
        )
    ):
        raise ValueError("No verified publication receipt for this release attempt.")
    for component in COMPONENTS:
        exact = registry.get(component, release_tag(candidate.tag))
        if exact is None or exact.digest != digests[component]:
            raise ValueError(
                f"{component}: exact version tag does not match the verified image."
            )
        matching(registry, component, exact, candidate.sha, candidate.tag)
    draft, tag_sha = release_state(candidate, github, git, fingerprint)
    if not draft["draft"]:
        return
    if tag_sha is None:
        # Never move an existing ref. If a concurrent writer creates it or the
        # API loses the response, a fresh full retry rechecks it.
        github.create_tag(candidate)
    draft, tag_sha = release_state(candidate, github, git, fingerprint)
    if tag_sha != candidate.sha:
        raise ValueError("Cannot publish until the exact Git tag is present.")
    if draft["draft"]:
        github.publish(candidate)
    published, current_sha = release_state(candidate, github, git)
    if published["draft"] or current_sha != candidate.sha:
        raise ValueError(
            "Could not verify publication. Check the release before retrying."
        )


def main():
    repository = os.environ["GITHUB_REPOSITORY"]
    if (
        repository.lower() != "tyron2k/capado"
        or os.environ["GITHUB_REF"] != "refs/heads/main"
    ):
        raise ValueError("Dispatch from Tyron2k/Capado main only.")
    candidate = Candidate(
        os.environ["RELEASE_VERSION"], os.environ["SOURCE_SHA"], os.environ["DRAFT_ID"]
    )
    git = Git()
    github = GitHub(repository)
    git.require_main_history(candidate.sha)
    if sys.argv[1] == "validate":
        run_id, fingerprint = preflight(
            candidate, github, git, int(os.environ["GITHUB_REPOSITORY_ID"])
        )
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            print(f"draft-fingerprint={fingerprint}", file=output)
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            print(
                f"Full CI: https://github.com/{repository}/actions/runs/{run_id}",
                file=summary,
            )
            print(
                f"Release: {candidate.tag} at {candidate.sha} (draft ID {candidate.release_id})",
                file=summary,
            )
    elif sys.argv[1] == "publish":
        finish(
            candidate,
            github,
            git,
            Registry(repository.lower()),
            json.loads(Path("receipt/publication.json").read_text()),
            os.environ["GITHUB_RUN_ID"],
            os.environ["GITHUB_RUN_ATTEMPT"],
            os.environ["DRAFT_FINGERPRINT"],
        )
    else:
        raise ValueError("Expected validate or publish.")


if __name__ == "__main__":
    main()
