import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile

from baselines import GitHub, earlier_releases, find_baselines, image_line, report_in_zip, usable_totals
from slack_notification import build_payload


def trivy_report(critical=0, high=0, medium=0, arch="amd64"):
    severities = ["CRITICAL"] * critical + ["HIGH"] * high + ["MEDIUM"] * medium
    return {
        "SchemaVersion": 2,
        "Metadata": {"ImageConfig": {"architecture": arch}},
        "Results": [{"Vulnerabilities": [{"Severity": s} for s in severities]}],
    }


def encoded(report):
    return json.dumps(report).encode()


class FakeGitHub:
    """Serves releases, nightly runs, artifacts and their files from memory."""

    def __init__(self):
        self.release_list = []
        self.runs = []
        self.artifact_list = []
        self.files = {}
        self.calls = []

    def add_release(self, tag, published_at, reports=None, draft=False):
        assets = []
        for arch, data in (reports or {}).items():
            asset_id = len(self.files) + 1
            self.files[("asset", asset_id)] = data
            assets.append({"id": asset_id, "name": f"vulnerabilities-{arch}.json"})
        self.release_list.append({
            "tag_name": tag,
            "draft": draft,
            "prerelease": "-rebuild." in tag,
            "published_at": published_at,
            "assets": assets,
        })

    def add_run(self, run_id, created_at, event="schedule", head_branch="main", status="completed"):
        self.runs.append({"id": run_id, "created_at": created_at, "event": event, "head_branch": head_branch, "status": status})

    def add_artifact(self, run_id, name, data, expired=False, created_at=None):
        artifact_id = 1000 + len(self.artifact_list)
        run = next(run for run in self.runs if run["id"] == run_id)
        self.artifact_list.append({
            "id": artifact_id,
            "name": name,
            "expired": expired,
            "created_at": created_at or run["created_at"],
            "workflow_run": {"id": run_id, "head_branch": run["head_branch"]},
        })
        self.files[("artifact", artifact_id)] = data

    def run_created_at(self, run_id):
        self.calls.append(("run", run_id))
        run = next((run for run in self.runs if run["id"] == run_id), None)
        return run["created_at"] if run is not None else None

    def releases(self):
        self.calls.append("releases")
        return self.release_list

    def nightly_runs(self):
        self.calls.append("runs")
        return self.runs

    def artifacts(self, name):
        self.calls.append(("artifacts", name))
        return [artifact for artifact in self.artifact_list if artifact["name"] == name]

    def artifact_report(self, artifact_id):
        self.calls.append(("artifact", artifact_id))
        return self.files[("artifact", artifact_id)]

    def asset(self, asset_id):
        self.calls.append(("asset", asset_id))
        return self.files[("asset", asset_id)]


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.github = FakeGitHub()

    def report(self, label, report):
        directory = self.root / f"reports-{label}"
        directory.mkdir()
        (directory / "vulnerabilities.json").write_text(json.dumps(report))

    def publication(self, version):
        directory = self.root / "publication"
        directory.mkdir()
        (directory / "image.json").write_text(json.dumps({
            "image": "ghcr.io/harboria-ai/sandbox",
            "version": version,
            "digest": "sha256:" + "b" * 64,
        }))

    def build_reports(self):
        self.report("amd64", trivy_report(high=2, arch="amd64"))
        self.report("arm64", trivy_report(high=2, arch="arm64"))

    # Builds

    def test_an_unpublished_build_compares_with_nothing(self):
        self.build_reports()
        self.assertIsNone(find_baselines(self.github, self.root, 10))
        self.assertEqual(self.github.calls, [])

    def test_a_publication_compares_with_the_latest_earlier_release_of_its_line(self):
        self.publication("0.3.2")
        self.build_reports()
        both = {"amd64": encoded(trivy_report(high=1, arch="amd64")), "arm64": encoded(trivy_report(high=4, arch="arm64"))}
        # The listing already holds the release that this run published.
        self.github.add_release("v0.3.2", "2026-12-11T10:00:00Z", both)
        self.github.add_release("v0.3.3", None, both, draft=True)
        self.github.add_release("execd-v1.0.23", "2026-12-01T10:00:00Z", both)
        self.github.add_release("v0.3.1-rebuild.20261127.46012662310.1", "2026-11-27T14:11:57Z", both)
        self.github.add_release("v0.3.1", "2026-10-22T09:20:39Z", {"amd64": encoded(trivy_report(arch="amd64"))})
        baselines = find_baselines(self.github, self.root, 10)
        rebuild = "v0.3.1-rebuild.20261127.46012662310.1"
        self.assertEqual(baselines, {
            "amd64": {"CRITICAL": 0, "HIGH": 1, "release": rebuild},
            "arm64": {"CRITICAL": 0, "HIGH": 4, "release": rebuild},
        })
        payload = build_payload({"id": 10, "name": "Sandbox image", "head_branch": "v0.3.2", "conclusion": "success"}, self.root, {}, baselines)
        self.assertIn(f"amd64: CRITICAL 0 -> 0, HIGH 1 -> 2 (rispetto alla release {rebuild})", payload["text"])
        self.assertNotIn("arm64: CRITICAL", payload["text"])

    def test_rerunning_an_older_publication_ignores_later_releases(self):
        self.publication("0.3.2")
        self.report("amd64", trivy_report(high=3, arch="amd64"))
        self.github.add_release("v0.3.3", "2026-12-12T10:00:00Z", {"amd64": encoded(trivy_report(high=5, arch="amd64"))})
        self.github.add_release("v0.3.2", "2026-12-11T10:00:00Z", {"amd64": encoded(trivy_report(high=3, arch="amd64"))})
        self.github.add_release("v0.3.1", "2026-10-22T09:20:39Z", {"amd64": encoded(trivy_report(high=1, arch="amd64"))})
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines, {"amd64": {"CRITICAL": 0, "HIGH": 1, "release": "v0.3.1"}})
        payload = build_payload({"id": 10, "name": "Sandbox image", "head_branch": "v0.3.2", "conclusion": "success"}, self.root, {}, baselines)
        self.assertIn("amd64: CRITICAL 0 -> 0, HIGH 1 -> 3 (rispetto alla release v0.3.1)", payload["text"])

    def test_rerunning_an_older_publication_ignores_later_releases_even_when_missing_from_list(self):
        self.publication("0.3.2")
        self.report("amd64", trivy_report(high=3, arch="amd64"))
        self.github.add_run(10, "2026-12-11T09:50:00Z")
        self.github.add_release("v0.3.3", "2026-12-12T10:00:00Z", {"amd64": encoded(trivy_report(high=5, arch="amd64"))})
        self.github.add_release("v0.3.1", "2026-10-22T09:20:39Z", {"amd64": encoded(trivy_report(high=1, arch="amd64"))})
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines, {"amd64": {"CRITICAL": 0, "HIGH": 1, "release": "v0.3.1"}})

    def test_a_rebuild_compares_with_the_release_before_it(self):
        current = "0.3.1-rebuild.20261211.48715312974.1"
        self.publication(current)
        self.build_reports()
        self.github.add_release("v" + current, "2026-12-11T10:00:00Z", {"amd64": encoded(trivy_report(high=9, arch="amd64"))})
        self.github.add_release("v0.3.1", "2026-10-22T09:20:39Z", {"amd64": encoded(trivy_report(high=2, arch="amd64")), "arm64": encoded(trivy_report(high=2, arch="arm64"))})
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines["amd64"], {"CRITICAL": 0, "HIGH": 2, "release": "v0.3.1"})

    def test_execd_compares_only_with_execd_releases(self):
        self.publication("execd-1.0.23")
        self.build_reports()
        self.github.add_release("v0.3.1", "2026-12-01T10:00:00Z", {"amd64": encoded(trivy_report(high=9, arch="amd64")), "arm64": encoded(trivy_report(high=9, arch="arm64"))})
        self.github.add_release("execd-v1.0.22", "2026-10-22T12:38:47Z", {"amd64": encoded(trivy_report(arch="amd64")), "arm64": encoded(trivy_report(arch="arm64"))})
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines["arm64"], {"CRITICAL": 0, "HIGH": 0, "release": "execd-v1.0.22"})

    def test_a_release_without_a_usable_report_is_skipped(self):
        self.publication("0.3.2")
        self.build_reports()
        self.github.add_release("v0.3.1", "2026-10-22T09:20:39Z", {"amd64": b'{"Results": [tr', "arm64": encoded(trivy_report(high=9, arch="amd64"))})
        self.github.add_release("v0.3.0", "2026-10-21T11:24:44Z", {"amd64": encoded(trivy_report(high=3, arch="amd64")), "arm64": encoded(trivy_report(high=5, arch="arm64"))})
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines, {
            "amd64": {"CRITICAL": 0, "HIGH": 3, "release": "v0.3.0"},
            "arm64": {"CRITICAL": 0, "HIGH": 5, "release": "v0.3.0"},
        })

    def test_the_first_release_of_a_line_has_no_baseline(self):
        self.publication("execd-1.0.0")
        self.build_reports()
        self.github.add_release("execd-v1.0.0", "2026-12-11T10:00:00Z", {"amd64": encoded(trivy_report(arch="amd64"))})
        self.github.add_release("v0.3.1", "2026-10-22T09:20:39Z", {"amd64": encoded(trivy_report(arch="amd64"))})
        self.assertEqual(find_baselines(self.github, self.root, 10), {"amd64": None, "arm64": None})

    def test_releases_are_ordered_by_publication_not_by_commit_date(self):
        releases = [
            {"tag_name": "v0.1.0", "draft": False, "published_at": "2026-10-13T10:37:43Z"},
            {"tag_name": "v0.1.0-rebuild.20261019.39200439455.1", "draft": False, "published_at": "2026-10-19T04:41:50Z"},
            {"tag_name": "v0.2.0", "draft": False, "published_at": "2026-10-19T10:28:16Z"},
        ]
        self.assertEqual(
            [release["tag_name"] for release in earlier_releases(releases, "v0.2.0")],
            ["v0.1.0-rebuild.20261019.39200439455.1", "v0.1.0"],
        )

    def test_image_lines(self):
        self.assertEqual(image_line("v0.3.1"), "sandbox")
        self.assertEqual(image_line("v0.3.1-rebuild.20261127.46012662310.1"), "sandbox")
        self.assertEqual(image_line("execd-v1.0.22"), "execd")
        self.assertEqual(image_line("execd-v1.0.20-rebuild.20261019.39200580830.1"), "execd")
        self.assertIsNone(image_line("v8.1.12-harboria.3"))

    # Nightly scan

    def test_the_nightly_uses_the_latest_usable_report_of_an_earlier_nightly_run(self):
        label = "0.3.1-arm64"
        name = f"reports-{label}"
        self.report(label, trivy_report(high=4, arch="arm64"))
        github = self.github
        github.add_run(14, "2026-12-12T04:43:00Z")
        github.add_run(13, "2026-12-11T06:00:00Z", status="in_progress")
        github.add_run(12, "2026-12-11T05:00:00Z", event="workflow_dispatch", head_branch="task-PLT-1")
        github.add_run(11, "2026-12-11T04:50:00Z", event="pull_request")
        github.add_run(10, "2026-12-11T04:43:00Z")
        github.add_run(9, "2026-12-10T04:43:00Z")
        github.add_run(8, "2026-12-09T04:43:00Z")
        github.add_run(7, "2026-12-08T04:43:00Z", event="workflow_dispatch")
        github.add_run(6, "2026-12-07T04:43:00Z")
        github.add_run(5, "2026-12-06T04:43:00Z")
        # Run 14 is a later completed nightly run and must never be chosen as baseline.
        github.add_artifact(14, name, encoded(trivy_report(high=9, arch="arm64")))
        for run_id in (13, 12, 11, 10):
            github.add_artifact(run_id, name, encoded(trivy_report(arch="arm64")))
        # Run 9 failed its arm64 scan and kept no report.
        github.add_artifact(8, name, encoded(trivy_report(arch="arm64")), expired=True)
        github.add_artifact(7, name, b'{"Results": [')
        github.add_artifact(6, name, encoded(trivy_report(high=3, arch="arm64")))
        github.add_artifact(5, name, encoded(trivy_report(high=1, arch="arm64")))
        baselines = find_baselines(github, self.root, 10)
        self.assertEqual(baselines, {label: {"CRITICAL": 0, "HIGH": 3}})
        # Only the truncated report of run 7 and the report of run 6 are downloaded.
        downloads = [call[1] for call in github.calls if call[0] == "artifact"]
        self.assertEqual(downloads, [1006, 1007])
        self.assertNotIn("releases", github.calls)

        payload = build_payload({"id": 10, "name": "Security", "head_branch": "main", "conclusion": "success"}, self.root, {}, baselines)
        self.assertIn("0.3.1-arm64: CRITICAL 0 -> 0, HIGH 3 -> 4 (rispetto alla scansione precedente)", payload["text"])

    def test_unusable_or_wrong_arch_nightly_artifacts_do_not_replace_a_valid_baseline(self):
        label = "0.3.1-arm64"
        name = f"reports-{label}"
        self.report(label, trivy_report(high=3, arch="arm64"))
        self.github.add_run(10, "2026-12-11T04:43:00Z")
        self.github.add_run(9, "2026-12-10T04:43:00Z")
        self.github.add_run(8, "2026-12-09T04:43:00Z")
        self.github.add_run(7, "2026-12-08T04:43:00Z")
        # Run 9 wrote bare {}, run 8 wrote an amd64 report under arm64; run 7 is valid.
        # A later rerun attempt of run 7 uploaded after run 10 must be ignored.
        self.github.add_artifact(9, name, b"{}")
        self.github.add_artifact(8, name, encoded(trivy_report(high=0, arch="amd64")))
        self.github.add_artifact(7, name, encoded(trivy_report(high=9, arch="arm64")), created_at="2026-12-12T06:00:00Z")
        self.github.add_artifact(7, name, encoded(trivy_report(high=4, arch="arm64")))
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines, {label: {"CRITICAL": 0, "HIGH": 4}})
        self.assertIsNone(build_payload({"id": 10, "name": "Security", "head_branch": "main", "conclusion": "success"}, self.root, {}, baselines))

    def test_the_nightly_falls_back_to_the_report_of_the_release(self):
        self.report("execd-1.0.22-amd64", trivy_report(high=1, arch="amd64"))
        self.report("execd-1.0.22-arm64", trivy_report(high=1, arch="arm64"))
        self.github.add_run(9, "2026-12-10T04:43:00Z")
        self.github.add_artifact(9, "reports-0.3.1-amd64", encoded(trivy_report(arch="amd64")))
        self.github.add_release("execd-v1.0.22", "2026-10-22T12:38:47Z", {"amd64": encoded(trivy_report(high=1, arch="amd64"))})
        baselines = find_baselines(self.github, self.root, 10)
        self.assertEqual(baselines, {
            "execd-1.0.22-amd64": {"CRITICAL": 0, "HIGH": 1, "release": "execd-v1.0.22"},
            "execd-1.0.22-arm64": None,
        })
        self.assertEqual(self.github.calls.count("releases"), 1)

    def test_a_nightly_report_of_another_version_is_never_a_baseline(self):
        self.report("0.3.2-amd64", trivy_report(high=1, arch="amd64"))
        self.github.add_run(9, "2026-12-10T04:43:00Z")
        self.github.add_artifact(9, "reports-0.3.1-amd64", encoded(trivy_report(high=5, arch="amd64")))
        self.github.add_release("v0.3.2", "2026-12-10T10:00:00Z", {"amd64": encoded(trivy_report(arch="amd64"))})
        self.assertEqual(find_baselines(self.github, self.root, 10), {"0.3.2-amd64": {"CRITICAL": 0, "HIGH": 0, "release": "v0.3.2"}})

    # Downloads

    def test_downloaded_reports_must_be_trivy_reports(self):
        self.assertEqual(usable_totals(encoded(trivy_report(critical=1, high=2, medium=3, arch="amd64")), arch="amd64"), {"CRITICAL": 1, "HIGH": 2})
        self.assertIsNone(usable_totals(encoded(trivy_report(critical=1, high=2, arch="amd64")), arch="arm64"))
        for data in (
            None,
            b"",
            b"{",
            b"{}",
            b"[]",
            b'{"SchemaVersion": 2, "Results": []}',
            b'{"SchemaVersion": -1, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": []}',
            b'{"SchemaVersion": true, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": []}',
            b'{"SchemaVersion": 2, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": {}}',
            b'{"SchemaVersion": 2, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": [{"Vulnerabilities": [1]}]}',
            b'{"SchemaVersion": 2, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": [{"Vulnerabilities": [{"Severity": []}]}]}',
            b"\xff",
        ):
            with self.subTest(data=data):
                self.assertIsNone(usable_totals(data, arch="amd64"))

    def test_the_report_is_read_from_the_artifact_zip(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("vulnerabilities.json", "{}")
        self.assertEqual(report_in_zip(buffer.getvalue()), b"{}")
        empty = io.BytesIO()
        with zipfile.ZipFile(empty, "w") as archive:
            archive.writestr("sbom.spdx.json", "{}")
        self.assertIsNone(report_in_zip(empty.getvalue()))
        self.assertIsNone(report_in_zip(b"not a zip"))

    def test_github_reads_every_page_of_releases(self):
        github = GitHub("Harboria-ai/sandbox-image")
        pages = [[{"tag_name": f"v0.0.{n}"} for n in range(100)], [{"tag_name": "v0.1.0"}]]
        with mock.patch.object(GitHub, "api", side_effect=[encoded(page) for page in pages]) as api:
            self.assertEqual(len(github.releases()), 101)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["releases?per_page=100&page=1", "releases?per_page=100&page=2"])

    def test_github_paginates_nightly_runs_and_unexpired_artifacts(self):
        github = GitHub("Harboria-ai/sandbox-image")
        run_pages = [
            {"workflow_runs": [{"id": n} for n in range(100)]},
            {"workflow_runs": [{"id": 100}]},
        ]
        with mock.patch.object(GitHub, "api", side_effect=[encoded(page) for page in run_pages]) as api:
            self.assertEqual(len(github.nightly_runs()), 101)
        self.assertEqual(
            [call.args[0] for call in api.call_args_list],
            [
                "actions/workflows/security.yml/runs?branch=main&status=completed&per_page=100&page=1",
                "actions/workflows/security.yml/runs?branch=main&status=completed&per_page=100&page=2",
            ],
        )
        artifact_pages = [
            {"artifacts": [{"id": n, "expired": False} for n in range(100)]},
            {"artifacts": [{"id": 100, "expired": True} for _ in range(100)]},
        ]
        with mock.patch.object(GitHub, "api", side_effect=[encoded(page) for page in artifact_pages]) as api:
            self.assertEqual(len(github.artifacts("reports-0.3.1-amd64")), 200)
        self.assertEqual(
            [call.args[0] for call in api.call_args_list],
            [
                "actions/artifacts?name=reports-0.3.1-amd64&per_page=100&page=1",
                "actions/artifacts?name=reports-0.3.1-amd64&per_page=100&page=2",
            ],
        )

    def test_github_calls_gh_api_on_this_repository_only(self):
        with mock.patch("baselines.subprocess.run") as run:
            run.return_value.stdout = b"data"
            self.assertEqual(GitHub("Harboria-ai/sandbox-image").asset(42), b"data")
        run.assert_called_once_with(
            ["gh", "api", "repos/Harboria-ai/sandbox-image/releases/assets/42", "--header", "Accept: application/octet-stream"],
            check=True,
            stdout=subprocess.PIPE,
        )

    def test_an_artifact_that_cannot_be_downloaded_is_skipped(self):
        failure = subprocess.CalledProcessError(1, ["gh"])
        with mock.patch.object(GitHub, "api", side_effect=failure), mock.patch("sys.stderr", io.StringIO()):
            self.assertIsNone(GitHub("Harboria-ai/sandbox-image").artifact_report(1))


if __name__ == "__main__":
    unittest.main()
