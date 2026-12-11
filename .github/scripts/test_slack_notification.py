import json
from pathlib import Path
import tempfile
import unittest

from slack_notification import REPORT_LABEL, build_payload, findings, totals


def trivy_report(severities=(), fixed=(), arch="amd64"):
    vulnerabilities = [{"Severity": s, "Status": "affected"} for s in severities]
    vulnerabilities += [{"Severity": s, "Status": "fixed", "FixedVersion": "1.2.3"} for s in fixed]
    return {
        "SchemaVersion": 2,
        "Metadata": {"ImageConfig": {"architecture": arch}},
        "Results": [{"Vulnerabilities": vulnerabilities}],
    }


class SlackNotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = {
            "id": 123,
            "name": "Sandbox image",
            "head_branch": "main",
            "conclusion": "success",
        }

    def report(self, label, severities=(), fixed=()):
        directory = self.root / f"reports-{label}"
        directory.mkdir()
        arch = REPORT_LABEL.fullmatch(label)["arch"]
        (directory / "vulnerabilities.json").write_text(json.dumps(trivy_report(severities, fixed, arch=arch)))

    def publication(self, version):
        directory = self.root / "publication"
        directory.mkdir()
        (directory / "image.json").write_text(json.dumps({
            "image": "ghcr.io/harboria-ai/sandbox",
            "version": version,
            "digest": "sha256:" + "a" * 64,
        }))

    # Failures

    def test_failed_runs_are_reported_even_without_reports(self):
        self.run["conclusion"] = "failure"
        payload = build_payload(self.run, self.root, {
            "lockfiles": {"result": "failure"},
            "workflows": {"result": "success"},
            "images": {"result": "failure"},
        })
        self.assertIn("❌ Sandbox image: controlli falliti (images, lockfiles)", payload["text"])
        self.assertIn("/actions/runs/123", json.dumps(payload))

    def test_a_failed_unpublished_build_reports_the_findings_of_either_architecture(self):
        self.run["conclusion"] = "failure"
        self.report("amd64", fixed=["CRITICAL", "HIGH", "HIGH"])
        self.report("arm64", ["LOW", "UNKNOWN"])
        payload = build_payload(self.run, self.root)
        self.assertIn("amd64 — con correzione: CRITICAL 1, HIGH 2", payload["text"])
        self.assertIn("arm64 — senza correzione: LOW 1, UNKNOWN 1", payload["text"])
        self.assertIn("Esito pipeline: failure", payload["text"])
        self.assertNotIn("in aumento", payload["text"])
        self.assertIn("/actions/runs/123", json.dumps(payload))

    def test_fixable_findings_are_separated_from_those_without_a_vendor_fix(self):
        self.run["conclusion"] = "failure"
        self.report("amd64", ["MEDIUM", "MEDIUM", "LOW"], fixed=["HIGH", "MEDIUM"])
        payload = build_payload(self.run, self.root)
        self.assertIn("⚠️ Vulnerabilità con correzione disponibile", payload["text"])
        self.assertIn("amd64 — con correzione: HIGH 1, MEDIUM 1 · senza correzione: MEDIUM 2, LOW 1", payload["text"])

    def test_a_fixed_version_without_status_counts_as_fixable(self):
        self.run["conclusion"] = "failure"
        directory = self.root / "reports-arm64"
        directory.mkdir()
        (directory / "vulnerabilities.json").write_text(json.dumps({
            "SchemaVersion": 2,
            "Metadata": {"ImageConfig": {"architecture": "arm64"}},
            "Results": [{"Vulnerabilities": [{"Severity": "HIGH", "FixedVersion": "1.27.2"}]}],
        }))
        self.assertIn("arm64 — con correzione: HIGH 1", build_payload(self.run, self.root)["text"])

    def test_findings_without_any_vendor_fix_are_reported_as_such(self):
        self.run["conclusion"] = "failure"
        self.report("amd64", ["MEDIUM", "LOW"])
        self.report("arm64", ["MEDIUM"])
        payload = build_payload(self.run, self.root)
        self.assertIn("ℹ️ Solo vulnerabilità senza correzione del fornitore", payload["text"])
        self.assertNotIn("con correzione:", payload["text"])
        self.assertIn("arm64 — senza correzione: MEDIUM 1", payload["text"])

    def test_trivy_null_vulnerability_lists_are_supported(self):
        self.run["conclusion"] = "failure"
        directory = self.root / "reports-arm64"
        directory.mkdir()
        (directory / "vulnerabilities.json").write_text(json.dumps({
            "SchemaVersion": 2,
            "Metadata": {"ImageConfig": {"architecture": "arm64"}},
            "Results": [{"Vulnerabilities": None}],
        }))
        payload = build_payload(self.run, self.root, baselines={"arm64": {"CRITICAL": 0, "HIGH": 0}})
        self.assertNotIn("Vulnerabilità", payload["text"])

    def test_a_notifier_that_cannot_read_every_report_alerts(self):
        payload = build_payload(self.run, self.root, incomplete=True)
        self.assertIn("non è stato possibile leggere tutti i report", payload["text"])

    def test_an_unpublished_green_build_does_not_alert_on_incomplete_metadata(self):
        job_results = {
            "prepare": {"result": "success"},
            "build": {"result": "success"},
            "publish": {"result": "skipped"},
        }
        self.assertIsNone(build_payload(self.run, self.root, job_results=job_results, incomplete=True))

    def test_a_failed_run_still_alerts_with_truncated_report_or_publication(self):
        self.run["conclusion"] = "failure"
        bad_report = self.root / "reports-amd64"
        bad_report.mkdir()
        (bad_report / "vulnerabilities.json").write_text('{"SchemaVersion": 2, "Results": [')
        self.report("arm64", ["HIGH"])
        bad_pub = self.root / "publication"
        bad_pub.mkdir()
        (bad_pub / "image.json").write_text('{"image": ')
        payload = build_payload(self.run, self.root, {"build": {"result": "failure"}})
        self.assertIn("❌ Sandbox image: controlli falliti (build)", payload["text"])
        self.assertIn("non è stato possibile leggere tutti i report", payload["text"])
        self.assertIn("arm64 — senza correzione: HIGH 1", payload["text"])
        self.assertNotIn("amd64 —", payload["text"])

    # Builds

    def test_a_green_unpublished_build_sends_nothing_whatever_it_finds(self):
        self.report("amd64", ["CRITICAL", "HIGH"], fixed=["HIGH"])
        self.report("arm64", ["HIGH"])
        self.assertIsNone(build_payload(self.run, self.root))

    def test_a_publication_without_more_findings_sends_nothing(self):
        for version in ("0.3.1", "execd-1.0.22", "0.3.1-rebuild.20261127.46012662310.1"):
            with self.subTest(version=version):
                self.root = Path(self.temp.name) / version
                self.root.mkdir()
                self.publication(version)
                self.report("amd64", ["HIGH", "MEDIUM"])
                self.report("arm64", ["MEDIUM"])
                baselines = {
                    "amd64": {"CRITICAL": 0, "HIGH": 1, "release": "v0.3.0"},
                    "arm64": {"CRITICAL": 0, "HIGH": 2, "release": "v0.3.0"},
                }
                self.assertIsNone(build_payload(self.run, self.root, baselines=baselines))

    def test_a_publication_with_more_high_findings_alerts(self):
        self.publication("0.3.1")
        self.report("amd64", ["HIGH", "HIGH", "MEDIUM"])
        self.report("arm64", ["HIGH"])
        baselines = {
            "amd64": {"CRITICAL": 0, "HIGH": 1, "release": "v0.3.1-rebuild.20261127.46012662310.1"},
            "arm64": {"CRITICAL": 0, "HIGH": 1, "release": "v0.3.1-rebuild.20261127.46012662310.1"},
        }
        payload = build_payload(self.run, self.root, baselines=baselines)
        self.assertIn("⚠️ Sandbox image: vulnerabilità CRITICAL o HIGH in aumento", payload["text"])
        self.assertIn(
            "amd64: CRITICAL 0 -> 0, HIGH 1 -> 2 (rispetto alla release v0.3.1-rebuild.20261127.46012662310.1)",
            payload["text"],
        )
        self.assertNotIn("arm64: CRITICAL", payload["text"])
        self.assertIn("✅ Nuova versione pubblicata: 0.3.1", payload["text"])
        self.assertIn("/releases/tag/v0.3.1|", json.dumps(payload))
        self.assertIn("/actions/runs/123|", json.dumps(payload))

    def test_a_publication_with_more_critical_findings_alerts(self):
        self.publication("execd-1.0.22")
        self.report("amd64", ["CRITICAL"])
        self.report("arm64", [])
        baselines = {
            "amd64": {"CRITICAL": 0, "HIGH": 0, "release": "execd-v1.0.21"},
            "arm64": {"CRITICAL": 0, "HIGH": 0, "release": "execd-v1.0.21"},
        }
        payload = build_payload(self.run, self.root, baselines=baselines)
        self.assertIn("amd64: CRITICAL 0 -> 1, HIGH 0 -> 0 (rispetto alla release execd-v1.0.21)", payload["text"])
        self.assertIn("/releases/tag/execd-v1.0.22|", json.dumps(payload))

    def test_one_severity_that_grows_alerts_even_when_the_other_falls(self):
        self.publication("0.3.1")
        self.report("amd64", ["HIGH", "HIGH", "HIGH"])
        payload = build_payload(self.run, self.root, baselines={"amd64": {"CRITICAL": 1, "HIGH": 2, "release": "v0.3.0"}})
        self.assertIn("amd64: CRITICAL 1 -> 0, HIGH 2 -> 3", payload["text"])

    def test_the_first_release_of_a_line_alerts_only_on_critical(self):
        self.publication("0.1.0")
        self.report("amd64", ["HIGH", "HIGH"])
        self.report("arm64", ["HIGH"])
        self.assertIsNone(build_payload(self.run, self.root, baselines={"amd64": None, "arm64": None}))
        (self.root / "reports-arm64/vulnerabilities.json").write_text(json.dumps(trivy_report(["CRITICAL", "HIGH"], arch="arm64")))
        payload = build_payload(self.run, self.root, baselines={"amd64": None, "arm64": None})
        self.assertIn("arm64: CRITICAL 1, HIGH 1 (nessun report precedente)", payload["text"])
        self.assertNotIn("amd64: CRITICAL", payload["text"])

    def test_a_finding_that_gains_a_vendor_fix_is_not_an_increase(self):
        self.publication("0.3.1")
        self.report("amd64", ["HIGH"], fixed=["HIGH", "CRITICAL"])
        baseline = totals(trivy_report(["HIGH", "HIGH", "CRITICAL"]))
        self.assertIsNone(build_payload(self.run, self.root, baselines={"amd64": {**baseline, "release": "v0.3.0"}}))

    # Nightly scan

    def test_a_green_nightly_with_more_high_findings_alerts(self):
        self.run["name"] = "Security"
        self.report("0.3.1-amd64", ["HIGH"] * 18)
        self.report("0.3.1-arm64", ["HIGH"] * 17)
        self.report("execd-1.0.22-amd64", [])
        baselines = {
            "0.3.1-amd64": {"CRITICAL": 0, "HIGH": 17},
            "0.3.1-arm64": {"CRITICAL": 0, "HIGH": 17},
            "execd-1.0.22-amd64": {"CRITICAL": 0, "HIGH": 0, "release": "execd-v1.0.22"},
        }
        payload = build_payload(self.run, self.root, baselines=baselines)
        self.assertIn("⚠️ Security: vulnerabilità CRITICAL o HIGH in aumento", payload["text"])
        self.assertIn("0.3.1-amd64: CRITICAL 0 -> 0, HIGH 17 -> 18 (rispetto alla scansione precedente)", payload["text"])
        self.assertNotIn("0.3.1-arm64: CRITICAL", payload["text"])
        self.assertNotIn("execd-1.0.22-amd64: CRITICAL", payload["text"])
        self.assertNotIn("/releases/", json.dumps(payload))

    def test_a_green_nightly_without_more_findings_sends_nothing(self):
        self.report("0.3.1-amd64", ["HIGH"] * 17, fixed=["MEDIUM"])
        baselines = {"0.3.1-amd64": {"CRITICAL": 0, "HIGH": 17}}
        self.assertIsNone(build_payload(self.run, self.root, baselines=baselines))

    def test_a_failed_nightly_alerts_with_its_increases(self):
        self.run["conclusion"] = "failure"
        self.report("0.3.1-amd64", ["CRITICAL"])
        payload = build_payload(self.run, self.root, {"images": {"result": "failure"}}, {"0.3.1-amd64": {"CRITICAL": 0, "HIGH": 0}})
        self.assertIn("❌ Sandbox image: controlli falliti (images)", payload["text"])
        self.assertIn("0.3.1-amd64: CRITICAL 0 -> 1, HIGH 0 -> 0", payload["text"])

    # Untrusted data

    def test_unexpected_report_names_are_rejected(self):
        directory = self.root / "reports-<!channel>"
        directory.mkdir()
        (directory / "vulnerabilities.json").write_text(json.dumps({"Results": []}))
        with self.assertRaisesRegex(ValueError, "Invalid report name"):
            build_payload(self.run, self.root)

    def test_a_green_run_with_truncated_publication_emits_incomplete_warning(self):
        bad_pub = self.root / "publication"
        bad_pub.mkdir()
        (bad_pub / "image.json").write_text('{"image": ')
        payload = build_payload(self.run, self.root)
        self.assertIn("non è stato possibile leggere tutti i report", payload["text"])

    def test_reports_that_are_not_trivy_reports_are_rejected(self):
        for bad in (
            {},
            {"SchemaVersion": -1, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": []},
            {"SchemaVersion": 2, "Results": []},
            {"SchemaVersion": 2, "Metadata": {"ImageConfig": {"architecture": "arm64"}}, "Results": []},
            {"SchemaVersion": 2, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": {"Vulnerabilities": []}},
            {"SchemaVersion": 2, "Metadata": {"ImageConfig": {"architecture": "amd64"}}, "Results": [{"Vulnerabilities": [{"Severity": []}]}]},
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "Invalid report"):
                    findings(bad, arch="amd64")
        # On a failed run, an invalid report is skipped and marks the alert incomplete instead of dropping it.
        self.run["conclusion"] = "failure"
        directory = self.root / "reports-amd64"
        directory.mkdir()
        (directory / "vulnerabilities.json").write_text(json.dumps({"Results": {"Vulnerabilities": []}}))
        payload = build_payload(self.run, self.root)
        self.assertIn("❌ Sandbox image: controlli falliti", payload["text"])
        self.assertIn("non è stato possibile leggere tutti i report", payload["text"])

    def test_ref_names_are_plain_text_and_cannot_mention_the_channel(self):
        self.run["head_branch"] = "<!channel> $(touch /tmp/untrusted)"
        self.run["conclusion"] = "failure"
        self.report("amd64", ["MEDIUM"])
        payload = build_payload(self.run, self.root)
        self.assertEqual(payload["blocks"][0]["text"]["type"], "plain_text")
        self.assertFalse(payload["mrkdwn"])
        self.assertFalse(payload["unfurl_links"])

    def test_publication_metadata_cannot_inject_external_links(self):
        self.publication("0.1.1")
        path = self.root / "publication/image.json"
        image = json.loads(path.read_text())
        image["version"] = "0.1.1|<!channel>"
        path.write_text(json.dumps(image))
        with self.assertRaisesRegex(ValueError, "Invalid publication metadata"):
            build_payload(self.run, self.root)

    def test_baseline_releases_cannot_inject_text(self):
        self.report("amd64", ["HIGH"])
        with self.assertRaisesRegex(ValueError, "Invalid baseline release"):
            build_payload(self.run, self.root, baselines={"amd64": {"CRITICAL": 0, "HIGH": 0, "release": "<!channel>"}})


if __name__ == "__main__":
    unittest.main()
