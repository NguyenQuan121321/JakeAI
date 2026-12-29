"""Security workflow guards ensuring strict pip-audit and zero vendored ONNX/FastEmbed."""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def audit_jobs():
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        for name, job in workflow.get("jobs", {}).items():
            if any("pip-audit " in step.get("run", "") for step in job["steps"]):
                yield path.name, name, job["steps"]


class SecurityWorkflowGuardTests(unittest.TestCase):
    def test_pip_audit_job_runs_strict_without_ignore_exceptions(self):
        jobs = list(audit_jobs())
        self.assertTrue(jobs, "No dependency audit jobs discovered")
        self.assertIn(
            ("ci.yml", "backend-unit-security"),
            {(workflow, job) for workflow, job, _ in jobs},
            "Main CI security job must retain pip-audit",
        )
        for workflow, job, steps in jobs:
            with self.subTest(workflow=workflow, job=job):
                audit_steps = [
                    step for step in steps if "pip-audit " in step.get("run", "")
                ]
                self.assertEqual(len(audit_steps), 1)
                step = audit_steps[0]
                self.assertNotIn("if", step, "pip-audit cannot be conditional")
                self.assertEqual(step.get("continue-on-error", "false"), "false")
                run_cmd = step.get("run", "")
                self.assertIn("pip-audit -r requirements.txt", run_cmd)
                self.assertNotIn("--ignore-vuln", run_cmd)

    def test_fastembed_onnx_and_vendor_removed_from_repo(self):
        self.assertFalse(
            (ROOT / "backend" / "vendor").exists(),
            "backend/vendor directory must remain deleted",
        )
        requirements = (ROOT / "backend" / "requirements.txt").read_text(
            encoding="utf-8"
        ).lower()
        for forbidden in ("fastembed", "onnxruntime", "pillow", "--find-links"):
            self.assertNotIn(forbidden, requirements)
        dockerfile = (ROOT / "backend" / "Dockerfile").read_text(
            encoding="utf-8"
        ).lower()
        self.assertNotIn("vendor", dockerfile)
        self.assertNotIn("verify_fastembed", dockerfile)


if __name__ == "__main__":
    unittest.main()
