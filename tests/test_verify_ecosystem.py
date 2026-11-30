"""Regression checks for verifier report and checkout integrity."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


def verifier_module():
    source = Path(__file__).resolve().parents[1] / "scripts" / "verify_ecosystem.py"
    spec = importlib.util.spec_from_file_location("verify_ecosystem", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_checkout_cannot_inherit_parent_git_revision(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "parent",
        ],
        check=True,
    )
    (tmp_path / "AlphaLab").mkdir()
    verifier = verifier_module()
    monkeypatch.setattr(verifier, "WORKSPACE", tmp_path.resolve())

    with pytest.raises(ValueError, match="checkout root"):
        verifier.git_metadata("AlphaLab")


def test_child_environment_omits_inherited_service_and_import_settings(
    tmp_path, monkeypatch
):
    names = (
        "ALPHASIGNAL_URL",
        "ALPACA_DATA_URL",
        "OPENAI_BASE_URL",
        "VITE_API_URL",
        "HTTPS_PROXY",
        "PYTHONPATH",
        "PYTEST_ADDOPTS",
        "NODE_OPTIONS",
    )
    for name in names:
        monkeypatch.setenv(name, "test-sentinel")
    monkeypatch.setenv("ALPACA_API_KEY", "test-inherited-key")
    env = verifier_module().child_environment("live", tmp_path)

    assert set(names).isdisjoint(env)
    assert env["ALPACA_API_KEY"] != "test-inherited-key"
    assert Path(env["HOME"]).is_relative_to(tmp_path)


@pytest.mark.parametrize(
    "report",
    [
        "<other><testsuite tests='1'><testcase/></testsuite></other>",
        "<testsuite tests='1' skipped='0' failures='0' errors='1'><testcase/></testsuite>",
    ],
)
def test_junit_rejects_impossible_success_reports(tmp_path, report):
    path = tmp_path / "report.xml"
    path.write_text(report, encoding="utf-8")
    with pytest.raises(ValueError, match="JUnit"):
        verifier_module().pytest_counts(path)


def test_vitest_requires_all_frontend_test_files(tmp_path):
    frontend = tmp_path / "frontend"
    api_test = frontend / "src/services/api.test.ts"
    saved_research_test = frontend / "src/pages/SavedResearch.test.tsx"
    spec = frontend / "src/pages/Compare.spec.ts"
    for path in (api_test, saved_research_test, spec):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    report = tmp_path / "vitest.json"

    def write_report(files):
        suites = [
            {
                "name": str(path),
                "status": "passed",
                "assertionResults": [
                    {"status": "passed", "fullName": f"case {case}"}
                    for case in range(case_count)
                ],
            }
            for path, case_count in files
        ]
        test_count = sum(case_count for _, case_count in files)
        report.write_text(
            json.dumps(
                {
                    "success": True,
                    "numTotalTests": test_count,
                    "numPendingTests": 0,
                    "numTodoTests": 0,
                    "numFailedTests": 0,
                    "numPassedTests": test_count,
                    "numTotalTestSuites": len(suites),
                    "numFailedTestSuites": 0,
                    "numPendingTestSuites": 0,
                    "numPassedTestSuites": len(suites),
                    "testResults": suites,
                }
            ),
            encoding="utf-8",
        )

    verifier = verifier_module()
    reported_files = [(api_test, 1), (spec, 1)]
    write_report(reported_files)
    with pytest.raises(ValueError, match=r"src/pages/SavedResearch\.test\.tsx"):
        verifier.frontend_counts(report, frontend)

    write_report([*reported_files, (saved_research_test, 3)])
    assert verifier.frontend_counts(report, frontend) == {
        "tests": 5,
        "skipped": 0,
        "failures": 0,
    }
