"""Execute the real release gate with isolated Actions API responses."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SHA = "1" * 40


@pytest.mark.parametrize(
    "event,sha,status,conclusion,gate,accepted",
    [
        ("workflow_dispatch", SHA, "completed", "success", "success", True),
        ("push", SHA, "completed", "success", "success", False),
        ("pull_request", SHA, "completed", "success", "success", False),
        ("workflow_dispatch", "2" * 40, "completed", "success", "success", False),
        ("workflow_dispatch", SHA, "completed", "failure", "success", False),
        ("workflow_dispatch", SHA, "completed", "cancelled", "success", False),
        ("workflow_dispatch", SHA, "in_progress", None, "success", False),
        ("workflow_dispatch", SHA, "completed", "success", "skipped", False),
        ("workflow_dispatch", SHA, "completed", "success", "failure", False),
        ("workflow_dispatch", SHA, "completed", "success", None, False),
    ],
)
def test_release_requires_full_success_on_exact_sha(
    tmp_path, event, sha, status, conclusion, gate, accepted
):
    root = Path(__file__).resolve().parents[2]
    fixture = {
        "runs": [
            {
                "workflow_runs": [
                    {
                        "id": 123,
                        "run_attempt": 2,
                        "event": event,
                        "head_sha": sha,
                        "status": status,
                        "conclusion": conclusion,
                        "head_repository": {"id": 42},
                    }
                ]
            }
        ],
        # The second page holds the actual gate, if there is one.
        "jobs": [
            {
                "jobs": [
                    {
                        "name": "Unrelated job",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            },
            {
                "jobs": [
                    {"name": "CI passed", "status": "completed", "conclusion": gate}
                ]
                if gate
                else []
            },
        ],
        "draft": {
            "id": 99,
            "tag_name": "v0.3.3",
            "target_commitish": SHA,
            "prerelease": False,
            "draft": True,
        },
    }
    fixture_file = tmp_path / "responses.json"
    fixture_file.write_text(json.dumps(fixture))
    fake_tool = tmp_path / "fake_tool.py"
    fake_tool.write_text(
        f"#!{sys.executable}\n"
        """import json, os, sys
from pathlib import Path

args = sys.argv[1:]
data = json.loads(Path(os.environ["API_FIXTURE"]).read_text())
if Path(sys.argv[0]).name == "git":
    if args[0] == "cat-file":
        print("commit")
    elif args[0] not in {"fetch", "merge-base", "ls-remote"}:
        sys.exit(f"Unexpected git command: {args}")
    sys.exit(0)

assert args[0] == "api"
endpoint = args[-1]
with Path(os.environ["API_CALLS"]).open("a") as calls:
    calls.write(endpoint + "\\n")
if endpoint.endswith("/releases/99"):
    assert args[1:-1] == []
    response = data["draft"]
else:
    assert args[1:-1] == ["--paginate", "--slurp"]
    if endpoint.endswith("/releases?per_page=100"):
        response = [[data["draft"]]]
    elif "/actions/workflows/ci.yml/runs?" in endpoint:
        response = data["runs"]
    elif endpoint.endswith("/actions/runs/123/attempts/2/jobs?per_page=100"):
        response = data["jobs"]
    else:
        sys.exit(f"Unexpected gh endpoint: {endpoint}")
print(json.dumps(response))
"""
    )
    fake_tool.chmod(0o700)
    for tool in ("git", "gh"):
        (tmp_path / tool).symlink_to(fake_tool)
    summary = tmp_path / "summary"
    output = tmp_path / "output"
    calls = tmp_path / "calls"
    env = os.environ | {
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "API_FIXTURE": str(fixture_file),
        "API_CALLS": str(calls),
        "GITHUB_REPOSITORY": "Tyron2k/Capado",
        "GITHUB_REPOSITORY_ID": "42",
        "GITHUB_REF": "refs/heads/main",
        "RELEASE_VERSION": "v0.3.3",
        "DRAFT_ID": "99",
        "SOURCE_SHA": SHA,
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_OUTPUT": str(output),
        "GH_TOKEN": "synthetic-offline-only",
    }
    result = subprocess.run(
        [sys.executable, ".github/scripts/release.py", "validate"],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    requests = calls.read_text().splitlines()
    runs = f"repos/Tyron2k/Capado/actions/workflows/ci.yml/runs?head_sha={SHA}"
    assert runs + "&event=workflow_dispatch&status=success&per_page=100" in requests
    assert (result.returncode == 0) == accepted, result.stdout + result.stderr
    if accepted:
        assert requests[-1].endswith("/runs/123/attempts/2/jobs?per_page=100")
        assert f"Release: v0.3.3 at {SHA} (draft ID 99)" in summary.read_text()
        assert output.read_text().startswith("draft-fingerprint=")
    else:
        assert "No matching successful manual CI with CI passed" in result.stderr
        assert not summary.exists()
        assert not output.exists()


def test_release_workflow_gates_image_publisher_and_draft():
    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/release.yml"
    jobs = workflow.read_text().split("\njobs:\n", 1)[1]
    validate, downstream = jobs.split("\n  publish-images:\n", 1)
    images, draft = downstream.split("\n  publish-release:\n", 1)
    assert "run: python3 .github/scripts/release.py validate" in validate
    assert "needs: validate" in images
    assert "uses: $/.github/workflows/publish-images.yml" in images
    assert "needs: [validate, publish-images]" in draft
    assert "run: python3 .github/scripts/release.py publish" in draft
