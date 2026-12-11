"""Compose the Slack alert of a pipeline from its Trivy JSON reports.

A message goes out only when the pipeline fails, or when the total of CRITICAL
or HIGH findings grows on one target compared with its baseline. baselines.py
finds the baselines; a run without baselines compares nothing.
"""

from collections import Counter
import json
import os
from pathlib import Path
import re

IMAGE = "ghcr.io/harboria-ai/sandbox"
REPOSITORY = "Harboria-ai/sandbox-image"
# A sandbox or execd release, and the suffix of its rebuilds.
VERSION = r"(?:execd-)?\d+\.\d+\.\d+"
REBUILD = r"-rebuild\.\d{8}\.\d+\.\d+"
TAG = r"(?:execd-)?v\d+\.\d+\.\d+(?:" + REBUILD + r")?"
# reports-<arch> from the build workflows, reports-<version>-<arch> from the
# nightly scan of published releases.
REPORT_LABEL = re.compile(r"(?:(?P<version>" + VERSION + r")-)?(?P<arch>amd64|arm64)")
ARCHES = ("amd64", "arm64")
COMPARED = ("CRITICAL", "HIGH")


def release_tag(version):
    """The Git tag of a version: v0.3.1 for 0.3.1, execd-v1.0.22 for execd-1.0.22."""
    return "execd-v" + version.removeprefix("execd-") if version.startswith("execd-") else "v" + version


def summarise(counts):
    return ", ".join(f"{severity} {counts[severity]}" for severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN") if counts[severity])


def read_publication(artifact_directory):
    """The image that this run published, or None."""
    path = Path(artifact_directory) / "publication" / "image.json"
    if not path.is_file():
        return None
    image = json.loads(path.read_text())
    if (
        not isinstance(image, dict)
        or image.get("image") != IMAGE
        or not isinstance(image.get("version"), str)
        or not re.fullmatch(VERSION + "(?:" + REBUILD + ")?", image["version"])
        or not isinstance(image.get("digest"), str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", image["digest"])
    ):
        raise ValueError("Invalid publication metadata")
    return image


def read_report_labels(artifact_directory):
    """The matched report labels present under `artifact_directory`."""
    labels = {}
    for path in sorted(Path(artifact_directory).glob("reports-*/vulnerabilities.json")):
        label = path.parent.name.removeprefix("reports-")
        match = REPORT_LABEL.fullmatch(label)
        if not match:
            raise ValueError("Invalid report name")
        labels[label] = match
    return labels


def read_reports(artifact_directory):
    """The valid Trivy reports of this run by label, plus unreadable labels."""
    reports = {}
    unreadable = []
    for label, match in read_report_labels(artifact_directory).items():
        path = Path(artifact_directory) / f"reports-{label}" / "vulnerabilities.json"
        try:
            report = json.loads(path.read_text())
            findings(report, arch=match["arch"])
        except (OSError, ValueError):
            unreadable.append(label)
            continue
        reports[label] = report
    return reports, unreadable


def findings(report, arch=None):
    """Every finding of a Trivy image JSON report. Raise ValueError if the data is not one."""
    schema_version = report.get("SchemaVersion") if isinstance(report, dict) else None
    if (
        not isinstance(report, dict)
        or not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version < 2
        or not isinstance(report.get("Results", []), (list, type(None)))
    ):
        raise ValueError("Invalid report")
    metadata = report.get("Metadata")
    image_config = metadata.get("ImageConfig") if isinstance(metadata, dict) else None
    report_arch = image_config.get("architecture") if isinstance(image_config, dict) else None
    if report_arch not in ARCHES or (arch is not None and report_arch != arch):
        raise ValueError("Invalid report")
    found = []
    for result in report.get("Results") or []:
        if not isinstance(result, dict) or not isinstance(result.get("Vulnerabilities", []), (list, type(None))):
            raise ValueError("Invalid report")
        found.extend(result.get("Vulnerabilities") or [])
    for vulnerability in found:
        if (
            not isinstance(vulnerability, dict)
            or not isinstance(vulnerability.get("Severity"), (str, type(None)))
            or not isinstance(vulnerability.get("Status"), (str, type(None)))
            or not isinstance(vulnerability.get("FixedVersion"), (str, type(None)))
        ):
            raise ValueError("Invalid report")
    return found


def totals(report, arch=None):
    """The CRITICAL and HIGH findings of a report, with or without a vendor fix."""
    counts = Counter(vulnerability.get("Severity") for vulnerability in findings(report, arch=arch))
    return {severity: counts[severity] for severity in COMPARED}


def increases(reports, baselines):
    """A line for each report whose CRITICAL or HIGH total grew since its baseline.

    A report without a baseline (the first release of an image line) grows
    only with a CRITICAL finding.
    """
    lines = []
    for label, report in reports.items():
        if label not in baselines:
            continue
        match = REPORT_LABEL.fullmatch(label)
        if not match:
            raise ValueError("Invalid report name")
        now = totals(report, arch=match["arch"])
        baseline = baselines[label]
        if baseline is None:
            if now["CRITICAL"]:
                lines.append(f'{label}: CRITICAL {now["CRITICAL"]}, HIGH {now["HIGH"]} (nessun report precedente)')
            continue
        before = {severity: int(baseline[severity]) for severity in COMPARED}
        if not any(now[severity] > before[severity] for severity in COMPARED):
            continue
        release = baseline.get("release")
        if release is not None and not re.fullmatch(TAG, release):
            raise ValueError("Invalid baseline release")
        source = f"rispetto alla release {release}" if release else "rispetto alla scansione precedente"
        changes = ", ".join(f"{severity} {before[severity]} -> {now[severity]}" for severity in COMPARED)
        lines.append(f"{label}: {changes} ({source})")
    return lines


def build_payload(run, artifact_directory, job_results=None, baselines=None, incomplete=False):
    """The Slack payload, or None when nothing calls for a message.

    `baselines` maps a report label to its baseline totals, or to None when the
    report has no earlier one. Without `baselines`, nothing is compared: an
    unpublished build reports only a failure. `incomplete` says that the
    notifier could not read every report or baseline.
    """
    lines = []
    links = []
    alert = False
    is_failure = run["conclusion"] == "failure"
    unpublished_green = (
        not is_failure
        and isinstance(job_results, dict)
        and isinstance(job_results.get("publish"), dict)
        and job_results["publish"].get("result") == "skipped"
    )
    if is_failure:
        alert = True
        failed = sorted(job for job, need in (job_results or {}).items() if isinstance(need, dict) and need.get("result") == "failure")
        lines.append(f'❌ {run["name"]}: controlli falliti' + (f' ({", ".join(failed)})' if failed else ""))

    if is_failure:
        try:
            image = read_publication(artifact_directory)
        except (OSError, ValueError):
            image = None
            incomplete = True
    else:
        try:
            image = read_publication(artifact_directory)
        except (OSError, json.JSONDecodeError):
            image = None
            incomplete = True

    reports, unreadable = read_reports(artifact_directory)
    if unreadable:
        incomplete = True

    if incomplete and not unpublished_green:
        alert = True
        lines.append(f'⚠️ {run["name"]}: non è stato possibile leggere tutti i report da confrontare')
    if image:
        version = image["version"]
        lines.extend([f"✅ Nuova versione pubblicata: {version}", f'{image["image"]}:{version}', image["digest"]])
        links.append(f"<https://github.com/{REPOSITORY}/releases/tag/{release_tag(version)}|Release e report>")

    grown = increases(reports, baselines) if baselines is not None else []
    if grown:
        alert = True
        lines.extend([f'⚠️ {run["name"]}: vulnerabilità CRITICAL o HIGH in aumento', *grown])
    if not alert:
        return None

    breakdown = []
    any_fixable = False
    for label, report in reports.items():
        match = REPORT_LABEL.fullmatch(label)
        counts = {True: Counter(), False: Counter()}
        for vulnerability in findings(report, arch=match["arch"]):
            fixable = vulnerability.get("Status") == "fixed" or bool(vulnerability.get("FixedVersion"))
            counts[fixable][vulnerability.get("Severity", "UNKNOWN")] += 1
        groups = [
            f"{name}: {summarise(counts[fixable])}"
            for fixable, name in ((True, "con correzione"), (False, "senza correzione"))
            if counts[fixable]
        ]
        if groups:
            any_fixable = any_fixable or bool(counts[True])
            breakdown.append(f"{label} — " + " · ".join(groups))
    if breakdown:
        title = (
            "⚠️ Vulnerabilità con correzione disponibile"
            if any_fixable
            else "ℹ️ Solo vulnerabilità senza correzione del fornitore"
        )
        lines.extend([f'{title} — {run["name"]}', *breakdown])
        lines.append("CRITICAL blocca la pubblicazione; HIGH è segnalato quando il totale cresce.")

    lines.append(f'Ref: {run["head_branch"]} · Esito pipeline: {run["conclusion"]}')
    run_id = int(run["id"])
    links.append(f"<https://github.com/{REPOSITORY}/actions/runs/{run_id}|Pipeline e artefatti>")
    text = "\n".join(lines)
    return {
        "text": text,
        "mrkdwn": False,
        "unfurl_links": False,
        "unfurl_media": False,
        "blocks": [
            {"type": "section", "text": {"type": "plain_text", "text": text}},
            {"type": "section", "text": {"type": "mrkdwn", "text": " · ".join(links)}},
        ],
    }


if __name__ == "__main__":
    run = {
        "id": os.environ["GITHUB_RUN_ID"],
        "name": os.environ["GITHUB_WORKFLOW"],
        "head_branch": os.environ["GITHUB_REF_NAME"],
        "conclusion": os.environ["PIPELINE_RESULT"],
    }
    incomplete = os.environ.get("JOB_STATUS") == "failure"
    try:
        job_results = json.loads(os.environ.get("JOB_RESULTS") or "{}")
        if not isinstance(job_results, dict):
            job_results = {}
    except ValueError:
        job_results = {}
    baselines_path = Path(os.environ["BASELINES_PATH"])
    baselines = None
    if baselines_path.is_file():
        try:
            baselines = json.loads(baselines_path.read_text())
            if not isinstance(baselines, dict):
                baselines = None
                incomplete = True
        except (OSError, ValueError):
            incomplete = True
    payload = build_payload(
        run,
        os.environ["ARTIFACT_DIRECTORY"],
        job_results,
        baselines,
        # A failed step before this one: the reports or the baselines are missing.
        incomplete=incomplete,
    )
    if payload:
        Path(os.environ["PAYLOAD_PATH"]).write_text(json.dumps(payload))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"notify={'true' if payload else 'false'}\n")
