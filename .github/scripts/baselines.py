"""Find the baseline of each Trivy report of this run, for slack_notification.py.

A published build compares with the latest earlier release of the same image
line, rebuilds included. The nightly scan compares each release with its most
recent usable report from an earlier nightly run, and with the report of the
release only when no such report is left. An unpublished build compares with
nothing, so this script writes no baselines for it.

Every download is read as JSON data and never executed.
"""

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

from slack_notification import REPOSITORY, TAG, read_publication, read_report_labels, release_tag, totals

# The runs of security.yml that scan the published releases on main.
NIGHTLY_EVENTS = ("schedule", "workflow_dispatch")
MAX_HISTORY_PAGES = 10


def image_line(tag):
    """The image line of a release tag (sandbox or execd), or None for another tag."""
    if not re.fullmatch(TAG, tag):
        return None
    return "execd" if tag.startswith("execd-") else "sandbox"


def earlier_releases(releases, tag, before=None):
    """The published releases of the image line of `tag` before `tag`, newest first."""
    line = image_line(tag)
    current = next(
        (release for release in releases if release["tag_name"] == tag and not release["draft"] and release["published_at"]),
        None,
    )
    cutoff = current["published_at"] if current is not None else before

    def is_before_current(release):
        if cutoff is None:
            return True
        if release["published_at"] < cutoff:
            return True
        return (
            current is not None
            and release["published_at"] == cutoff
            and "id" in release
            and "id" in current
            and release["id"] < current["id"]
        )

    same_line = [
        release
        for release in releases
        if not release["draft"]
        and release["published_at"]
        and release["tag_name"] != tag
        and image_line(release["tag_name"]) == line
        and is_before_current(release)
    ]
    # created_at is the date of the commit, which a rebuild of an old commit keeps.
    return sorted(same_line, key=lambda release: release["published_at"], reverse=True)


def earlier_scans(runs, artifacts, run_id, before=None):
    """The unexpired artifacts of the earlier nightly runs on main, newest run first."""
    current = next((run for run in runs if run["id"] == run_id), None)
    own_artifact_times = [artifact["created_at"] for artifact in artifacts if artifact["workflow_run"]["id"] == run_id]
    cutoffs = [t for t in (before, current["created_at"] if current is not None else None, min(own_artifact_times) if own_artifact_times else None) if t is not None]
    cutoff = min(cutoffs) if cutoffs else None
    nightly = {
        run["id"]: run["created_at"]
        for run in runs
        if run["id"] < run_id
        and run["status"] == "completed"
        and run["event"] in NIGHTLY_EVENTS
        and run["head_branch"] == "main"
        and (cutoff is None or run["created_at"] <= cutoff)
    }
    usable = [
        artifact
        for artifact in artifacts
        if not artifact["expired"]
        and artifact["workflow_run"]["id"] in nightly
        and (cutoff is None or artifact["created_at"] < cutoff)
    ]
    return sorted(usable, key=lambda artifact: (nightly[artifact["workflow_run"]["id"]], artifact["created_at"]), reverse=True)


def usable_totals(data, arch=None):
    """The CRITICAL and HIGH totals of a downloaded report, or None if it is not a valid one."""
    if data is None:
        return None
    try:
        return totals(json.loads(data), arch=arch)
    except ValueError:
        return None


def report_in_zip(data):
    """The vulnerabilities.json of an artifact zip, or None if the zip does not hold it."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return archive.read("vulnerabilities.json")
    except (zipfile.BadZipFile, KeyError):
        return None


def release_baseline(github, releases, arch):
    """The totals of the first release with a usable report for `arch`, or None."""
    for release in releases:
        for asset in release["assets"]:
            if asset["name"] == f"vulnerabilities-{arch}.json":
                found = usable_totals(github.asset(asset["id"]), arch=arch)
                if found is not None:
                    return {**found, "release": release["tag_name"]}
    return None


def find_baselines(github, artifact_directory, run_id):
    """The baseline of each report of this run by label, or None when nothing compares."""
    labels = read_report_labels(artifact_directory)
    publication = read_publication(artifact_directory)
    if publication is not None:
        all_releases = github.releases()
        tag = release_tag(publication["version"])
        before = None
        if not any(release["tag_name"] == tag and not release["draft"] and release["published_at"] for release in all_releases):
            before = github.run_created_at(run_id) if hasattr(github, "run_created_at") else None
        releases = earlier_releases(all_releases, tag, before=before)
        return {label: release_baseline(github, releases, match["arch"]) for label, match in labels.items()}

    nightly = {label: match for label, match in labels.items() if match["version"]}
    if not nightly:
        return None
    runs = github.nightly_runs()
    before = next((run["created_at"] for run in runs if run["id"] == run_id), None)
    if before is None and hasattr(github, "run_created_at"):
        before = github.run_created_at(run_id)
    releases = None
    baselines = {}
    for label, match in nightly.items():
        baselines[label] = None
        for artifact in earlier_scans(runs, github.artifacts(f"reports-{label}"), run_id, before=before):
            found = usable_totals(github.artifact_report(artifact["id"]), arch=match["arch"])
            if found is not None:
                baselines[label] = found
                break
        if baselines[label] is None:
            # No nightly report left: the first scan after a release, or every
            # earlier one expired. Compare with the report of the release.
            if releases is None:
                releases = github.releases()
            tag = release_tag(match["version"])
            published = [release for release in releases if release["tag_name"] == tag and not release["draft"]]
            baselines[label] = release_baseline(github, published, match["arch"])
    return baselines


class GitHub:
    """The read-only GitHub API calls, through the gh CLI and GH_TOKEN."""

    def __init__(self, repository):
        self.repository = repository

    def api(self, path, accept=None):
        command = ["gh", "api", f"repos/{self.repository}/{path}"]
        if accept:
            command += ["--header", f"Accept: {accept}"]
        return subprocess.run(command, check=True, stdout=subprocess.PIPE).stdout

    def releases(self):
        releases = []
        page = 1
        while True:
            batch = json.loads(self.api(f"releases?per_page=100&page={page}"))
            releases += batch
            if len(batch) < 100:
                return releases
            page += 1

    def nightly_runs(self):
        runs = []
        for page in range(1, MAX_HISTORY_PAGES + 1):
            batch = json.loads(self.api(f"actions/workflows/security.yml/runs?branch=main&status=completed&per_page=100&page={page}"))["workflow_runs"]
            runs += batch
            if len(batch) < 100:
                break
        return runs

    def artifacts(self, name):
        artifacts = []
        for page in range(1, MAX_HISTORY_PAGES + 1):
            batch = json.loads(self.api(f"actions/artifacts?name={name}&per_page=100&page={page}"))["artifacts"]
            artifacts += batch
            if len(batch) < 100 or all(artifact["expired"] for artifact in batch):
                break
        return artifacts

    def artifact_report(self, artifact_id):
        try:
            return report_in_zip(self.api(f"actions/artifacts/{int(artifact_id)}/zip"))
        except subprocess.CalledProcessError:
            # The artifact can expire between the list and the download.
            print(f"::warning::Artifact {int(artifact_id)} could not be downloaded.", file=sys.stderr)
            return None

    def asset(self, asset_id):
        return self.api(f"releases/assets/{int(asset_id)}", accept="application/octet-stream")

    def run_created_at(self, run_id):
        return json.loads(self.api(f"actions/runs/{int(run_id)}")).get("created_at")


if __name__ == "__main__":
    found = find_baselines(GitHub(REPOSITORY), os.environ["ARTIFACT_DIRECTORY"], int(os.environ["GITHUB_RUN_ID"]))
    if found is not None:
        Path(os.environ["BASELINES_PATH"]).write_text(json.dumps(found))
