"""Run Alpha's offline regression checks and capture reproducible evidence."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

WORKSPACE = Path(__file__).resolve().parents[2]


def workspace_path(relative):
    """Path under WORKSPACE; a repo folder may be lowercase (fresh clone after the rename)."""
    first, *rest = Path(relative).parts
    root = WORKSPACE / first
    if not root.is_dir() and (WORKSPACE / first.lower()).is_dir():
        root = WORKSPACE / first.lower()
    return root.joinpath(*rest)


ANCHORS = {
    "AlphaLab": (
        "backend/alphalab/api/routes.py",
        "backend/strategy_schema.py",
        "frontend/package.json",
        "frontend/vite.config.ts",
        "frontend/vitest.config.ts",
        "frontend/src/services/api.ts",
        "frontend/src/services/api.test.ts",
    ),
    "AlphaLive": (
        "alphalive/config.py",
        "alphalive/strategy_schema.py",
        "alphalive/services/alphasignal_client.py",
    ),
    "AlphaSignal": (
        "alphasignal/api/app.py",
        "alphasignal/api/routes/sentiment.py",
        "alphasignal/generation/sentiment.py",
    ),
}
PRODUCT_ROOTS = {
    "alphalab": "AlphaLab/backend/alphalab",
    "alphalive": "AlphaLive/alphalive",
    "alphasignal": "AlphaSignal/alphasignal",
}
MODULE_FILES = {
    "alphalab.api.routes": "AlphaLab/backend/alphalab/api/routes.py",
    "strategy_schema": "AlphaLab/backend/strategy_schema.py",
    "alphalive.config": "AlphaLive/alphalive/config.py",
    "alphalive.strategy_schema": "AlphaLive/alphalive/strategy_schema.py",
    "alphalive.services.alphasignal_client": (
        "AlphaLive/alphalive/services/alphasignal_client.py"
    ),
    "alphasignal.api.app": "AlphaSignal/alphasignal/api/app.py",
    "alphasignal.api.routes.sentiment": "AlphaSignal/alphasignal/api/routes/sentiment.py",
    "alphasignal.generation.sentiment": "AlphaSignal/alphasignal/generation/sentiment.py",
}
REQUIRED_IMPORTS = {
    "strategy-export": ("alphalab.api.routes", "strategy_schema", "alphalive.config"),
    "sentiment-gate": (
        "alphalive.services.alphasignal_client",
        "alphasignal.api.app",
        "alphasignal.api.routes.sentiment",
        "alphasignal.generation.sentiment",
    ),
    "lab-backend": (
        "alphalab.api.routes",
        "strategy_schema",
        "alphalive.strategy_schema",
    ),
    "live": (
        "alphalive.strategy_schema",
        "alphalive.services.alphasignal_client",
        "strategy_schema",
    ),
    "signal": ("alphasignal.api.routes.sentiment", "alphasignal.generation.sentiment"),
}
PYTEST_SUITES = {
    "lab-backend": (
        "AlphaLab/backend",
        (
            "tests/test_frontend_integration.py",
            "tests/test_strategies.py",
            "tests/test_schema_contract.py",
            "tests/test_intrabar_stops.py",
        ),
    ),
    "live": (
        "AlphaLive",
        (
            "tests/test_schema_contract.py",
            "tests/test_ma_reentry.py",
            "tests/test_alphasignal_contract.py",
            "tests/test_alphasignal_auth_errors.py",
        ),
    ),
    "signal": ("AlphaSignal", ("alphasignal/tests/test_sentiment_api.py",)),
}
REQUIRED_CASES = {
    "lab-backend": {
        "tests/test_schema_contract.py": (
            "test_no_new_strategy_types_silently_added_without_a_parity_test",
        ),
    },
    "live": {
        "tests/test_schema_contract.py": (
            "test_rsi_mean_reversion_alphalab_export_value_reaches_signal_param",
            "test_no_new_strategy_types_silently_added_without_a_parity_test",
        ),
        "tests/test_alphasignal_contract.py": ("test_genuine_negative_blocks_long",),
        "tests/test_alphasignal_auth_errors.py": (
            "test_rejected_key_blocks_entry_whatever_the_policy",
        ),
    },
    "signal": {
        "alphasignal/tests/test_sentiment_api.py": (
            "test_only_company_attributed_evidence_and_no_future_documents",
            "test_simultaneous_cold_requests_share_one_model_result",
        ),
    },
}
SMOKE_SCRIPTS = {
    "strategy-export": "scripts/verify_strategy_export.py",
    "sentiment-gate": "scripts/verify_sentiment_gate.py",
}


def checks(profile):
    frontend = "AlphaLab/frontend"
    for name, script in SMOKE_SCRIPTS.items():
        yield name, "AlphaLive", (sys.executable, "-s", "-B", script)
    yield "lab-black", "AlphaLab/backend", (
        sys.executable,
        "-s",
        "-B",
        "-m",
        "black",
        "--check",
        "alphalab/",
        "tests/",
    )
    for name, (directory, quick_files) in PYTEST_SUITES.items():
        files = (
            quick_files if profile == "quick" else (str(Path(quick_files[0]).parent),)
        )
        yield name, directory, ("-q", "--tb=short", *files)
    npm = ("npm", "--prefix", str(workspace_path(frontend)))
    if profile == "full":
        yield "frontend-lint", frontend, (*npm, "run", "lint")
        yield "frontend-types", frontend, (*npm, "run", "typecheck")
        yield "frontend-build", frontend, (*npm, "run", "build")
    yield "frontend-tests", frontend, (*npm, "test")


def tool_environment():
    return {"PATH": os.environ.get("PATH", os.defpath)}


def git_read(directory, *args):
    env = {
        **tool_environment(),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
    }

    return subprocess.check_output(
        ("git", "-c", "core.fsmonitor=false", *args),
        cwd=directory,
        env=env,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def require_git_root(directory, root):
    if directory.resolve() != directory:
        raise ValueError(f"checkout path traverses a symlink: {directory}")
    actual = Path(git_read(directory, "rev-parse", "--show-toplevel")).resolve()
    if actual != root:
        raise ValueError(
            f"{directory} belongs to Git root {actual}, expected checkout root {root}"
        )


def git_metadata(repo):
    root = workspace_path(repo)
    require_git_root(root, root)
    anchors = ANCHORS[repo]
    index = set(git_read(root, "ls-files", "--", *anchors).splitlines())
    head = set(
        git_read(
            root, "ls-tree", "-r", "--name-only", "HEAD", "--", *anchors
        ).splitlines()
    )
    for anchor in anchors:
        path = root / anchor
        if (
            anchor not in index
            or anchor not in head
            or not path.is_file()
            or path.resolve() != path
        ):
            raise ValueError(f"{repo} is missing a tracked checkout file: {anchor}")
    return {
        "commit": git_read(root, "rev-parse", "HEAD"),
        "branch": git_read(root, "rev-parse", "--abbrev-ref", "HEAD"),
        "worktree": str(root),
        "anchors": anchors,
        "worktree_changes": git_read(
            root, "status", "--porcelain", "--untracked-files=normal"
        ),
    }


def child_environment(name, scratch):
    home = scratch / "home"
    temp = scratch / "tmp"
    home.mkdir()
    temp.mkdir()
    env = {
        **tool_environment(),
        "HOME": str(home),
        "TMPDIR": str(temp),
        "TMP": str(temp),
        "TEMP": str(temp),
        "PYTHONNOUSERSITE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "npm_config_userconfig": str(home / ".npmrc"),
        "npm_config_globalconfig": os.devnull,
    }
    if name in ("sentiment-gate", "signal"):
        # Only these checks can need the explicitly supplied tokenizer assets.
        cache = os.environ.get("TIKTOKEN_CACHE_DIR")
        if cache:
            env["TIKTOKEN_CACHE_DIR"] = str(Path(cache).expanduser().resolve())
    if name == "live":
        env.update(
            DRY_RUN="true",
            ALPACA_PAPER="true",
            ALPACA_API_KEY="test-key",
            ALPACA_SECRET_KEY="test-secret",
            TELEGRAM_BOT_TOKEN="test-token",
            TELEGRAM_CHAT_ID="0",
        )
    elif name == "signal":
        env["OPENAI_API_KEY"] = "sk-test-dummy"
    return env


def is_product_module(name):
    return name in MODULE_FILES or name.split(".", 1)[0] in PRODUCT_ROOTS


def validate_imports(name, modules, *, required=True):
    if not isinstance(modules, dict):
        raise ValueError("missing Python import origins")
    if required and (missing := set(REQUIRED_IMPORTS[name]) - modules.keys()):
        raise ValueError(f"missing Python imports: {', '.join(sorted(missing))}")
    for module, origin in modules.items():
        if not is_product_module(module):
            raise ValueError(f"missing checkout file for module {module}")
        exact = MODULE_FILES.get(module)
        if exact:
            expected = workspace_path(exact)
            matches = origin == str(expected) and expected.is_file()
            paths = [expected]
        else:
            expected = workspace_path(PRODUCT_ROOTS[module.split(".", 1)[0]])
            namespace = isinstance(origin, list)
            entries = origin if namespace else [origin]
            paths = [Path(entry) for entry in entries]
            matches = bool(paths) and all(
                path.is_relative_to(expected)
                and (path.is_dir() if namespace else path.is_file())
                for path in paths
            )
        if not matches or any(path.resolve() != path for path in paths):
            raise ValueError(f"{module} loaded from {origin}; expected {expected}")


def project_module_origins():
    modules = {}
    for module, obj in sys.modules.copy().items():
        if obj is not None and is_product_module(module):
            origin = getattr(obj, "__file__", None)
            modules[module] = (
                str(Path(origin).resolve())
                if origin
                else [
                    str(Path(path).resolve()) for path in getattr(obj, "__path__", ())
                ]
            )
    return modules


def write_python_evidence(name, path, *, required=True, **details):
    modules = project_module_origins()
    evidence = {"check": name, "modules": modules, **details}
    if path is not None:
        Path(path).write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    validate_imports(name, modules, required=required)


def run_pytest(name, evidence, *args):
    # Match python -m pytest's local imports and check anything already loaded
    # by the interpreter before tests get a chance to use it.
    sys.path.insert(0, str(Path.cwd()))
    validate_imports(name, project_module_origins(), required=False)
    import pytest

    deselected = []

    class EvidencePlugin:
        def pytest_deselected(self, items):
            deselected.extend(item.nodeid for item in items)

    exit_code = pytest.main(list(args), plugins=[EvidencePlugin()])
    write_python_evidence(
        name, evidence, required=exit_code == 0, deselected=deselected
    )
    return exit_code


def pytest_counts(report_path):
    root = ElementTree.parse(report_path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites or root.tag not in {"testsuite", "testsuites"}:
        raise ValueError("expected a JUnit test suite")
    counts = dict(tests=0, skipped=0, failures=0, errors=0)
    cases = []
    for suite in suites:
        suite_cases = suite.findall("testcase")
        actual = {
            "tests": len(suite_cases),
            "skipped": sum(case.find("skipped") is not None for case in suite_cases),
            "failures": sum(case.find("failure") is not None for case in suite_cases),
            "errors": sum(case.find("error") is not None for case in suite_cases),
        }
        for field, count in actual.items():
            if int(suite.attrib[field]) != count:
                raise ValueError(f"inconsistent JUnit {field} count")
            counts[field] += count
        cases.extend(suite_cases)

    return counts, cases


def validate_pytest_cases(name, cases):
    directory, required_files = PYTEST_SUITES[name]
    repo = workspace_path(Path(directory).parts[0])
    cwd = workspace_path(directory)
    executed = {}
    for case in cases:
        path = repo / case.attrib["file"]
        if path.resolve() != path or not path.is_relative_to(cwd) or not path.is_file():
            raise ValueError(f"JUnit test file is outside the checked suite: {path}")
        executed.setdefault(path.relative_to(cwd).as_posix(), set()).add(
            case.attrib["name"].split("[", 1)[0]
        )
    for file in required_files:
        if file not in executed:
            raise ValueError(f"JUnit report is missing required test file {file}")
        for case in REQUIRED_CASES[name].get(file, ()):
            if case not in executed[file]:
                raise ValueError(
                    f"JUnit report is missing required test {file}::{case}"
                )


def frontend_counts(report_path, directory):
    result = json.loads(report_path.read_text(encoding="utf-8"))
    fields = (
        "numTotalTests",
        "numPendingTests",
        "numTodoTests",
        "numFailedTests",
        "numPassedTests",
        "numTotalTestSuites",
        "numFailedTestSuites",
        "numPendingTestSuites",
        "numPassedTestSuites",
    )
    totals = {field: result[field] for field in fields}
    if any(type(count) is not int or count < 0 for count in totals.values()):
        raise ValueError("invalid Vitest totals")
    counts = {
        "tests": totals["numTotalTests"],
        "skipped": totals["numPendingTests"] + totals["numTodoTests"],
        "failures": totals["numFailedTests"],
    }
    if (
        counts["tests"]
        != counts["skipped"] + counts["failures"] + totals["numPassedTests"]
    ):
        raise ValueError("inconsistent Vitest totals")
    if totals["numTotalTestSuites"] != (
        totals["numFailedTestSuites"]
        + totals["numPendingTestSuites"]
        + totals["numPassedTestSuites"]
    ):
        raise ValueError("inconsistent Vitest suite totals")
    if totals["numFailedTestSuites"] or totals["numPendingTestSuites"]:
        raise ValueError("Vitest reported failed or skipped suites")
    if result["success"] is not True or counts["skipped"] or counts["failures"]:
        if result["success"] is not True and not counts["failures"]:
            raise ValueError("Vitest reported an unsuccessful run")
        return counts

    files = set()
    passed = 0
    for suite in result["testResults"]:
        reported = Path(suite["name"])
        path = reported.resolve()
        if (
            reported != path
            or not path.is_relative_to(directory / "src")
            or not path.is_file()
        ):
            raise ValueError(
                f"Vitest reported a file outside the checked frontend: {reported}"
            )
        assertions = suite["assertionResults"]
        if (
            path in files
            or suite["status"] != "passed"
            or not isinstance(assertions, list)
            or not assertions
            or any(
                test["status"] != "passed" or not test["fullName"]
                for test in assertions
            )
        ):
            raise ValueError(
                f"Vitest reported invalid or incomplete results for {path}"
            )
        files.add(path)
        passed += len(assertions)
    if passed != counts["tests"] or directory / "src/services/api.test.ts" not in files:
        raise ValueError("Vitest report is missing completed tests for this checkout")

    # Mirror src/**/*.{test,spec}.{ts,tsx} without using Vitest's configuration.
    expected_files = {
        path
        for pattern in ("*.test.ts", "*.test.tsx", "*.spec.ts", "*.spec.tsx")
        for path in (directory / "src").rglob(pattern)
        if path.is_file()
    }
    if missing := expected_files - files:
        paths = ", ".join(
            path.relative_to(directory).as_posix() for path in sorted(missing)
        )
        raise ValueError(f"Vitest report is missing test files: {paths}")
    if unexpected := files - expected_files:
        paths = ", ".join(
            path.relative_to(directory).as_posix() for path in sorted(unexpected)
        )
        raise ValueError(f"Vitest report contains unexpected test files: {paths}")
    return counts


def validate_python_evidence(name, evidence):
    if evidence["check"] != name:
        raise ValueError("evidence is for a different check")
    validate_imports(name, evidence["modules"])
    if name in PYTEST_SUITES:
        if evidence["deselected"] != []:
            raise ValueError(f"pytest deselected tests: {evidence['deselected']}")
    elif name == "strategy-export":
        if (
            type(evidence["completed_trades"]) is not int
            or evidence["completed_trades"] <= 0
            or evidence["volume_confirmation"] is not False
            or evidence["drawdown_halt_enabled"] is not False
            or evidence["settings"]
            != ["AAPL", "1Week", "ma_crossover", 11, 31, 5, 2.5, 25.0]
        ):
            raise ValueError("missing successful backtest and export/load evidence")
    elif name == "sentiment-gate":
        if (
            evidence["initial_requests"] != 8
            or evidence["concurrent_requests"] != 32
            or evidence["model_calls"] != 3
            or evidence["persisted_scores"] != 3
            or evidence["restart_model_calls"] != 0
            or evidence["invalid_key_blocked"] is not True
            or evidence["outage_allowed"] != {"open": True, "closed": False}
        ):
            raise ValueError("missing successful sentiment gate scenarios")


def run_check(name, relative_dir, command, out_dir, timeout):
    directory = workspace_path(relative_dir)
    result_path = None
    evidence_path = None
    if name in PYTEST_SUITES or name in SMOKE_SCRIPTS:
        evidence_path = out_dir / f"{name}-evidence.json"
    if name in PYTEST_SUITES:
        result_path = out_dir / f"{name}.xml"
        command = (
            sys.executable,
            "-s",
            "-B",
            str(Path(__file__).resolve()),
            "--run-pytest",
            name,
            str(evidence_path),
            *command,
            f"--rootdir={workspace_path(Path(relative_dir).parts[0])}",
            "-o",
            "junit_family=xunit1",
            f"--junitxml={result_path}",
        )
    elif name in SMOKE_SCRIPTS:
        command = (*command, str(evidence_path))
    elif name == "frontend-tests":
        result_path = out_dir / f"{name}.json"
        command = (
            *command,
            "--",
            f"--root={directory}",
            f"--config={directory / 'vitest.config.ts'}",
            "--reporter=default",
            "--reporter=json",
            f"--outputFile={result_path}",
        )
    log = out_dir / f"{name}.log"
    print(f"Running {name} -> {log}", flush=True)
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix=f"{name}-", dir=out_dir) as folder:
        scratch = Path(folder)
        if name == "frontend-build":
            command = (
                *command,
                "--",
                str(directory),
                f"--config={directory / 'vite.config.ts'}",
                f"--outDir={scratch / 'dist'}",
            )
        env = child_environment(name, scratch)
        with log.open("w", encoding="utf-8") as output:
            try:
                with subprocess.Popen(
                    command,
                    cwd=directory,
                    env=env,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                ) as process:
                    try:
                        exit_code = process.wait(timeout=timeout)
                        status = "passed" if exit_code == 0 else "failed"
                    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        if isinstance(exc, KeyboardInterrupt):
                            raise
                        status, exit_code = "timed_out", None
                        output.write(f"\nTimed out after {timeout} seconds.\n")
            except OSError as exc:
                status, exit_code = "could_not_start", None
                output.write(f"\n{exc}\n")

    counts = evidence = evidence_error = None
    if status in ("passed", "failed"):
        try:
            if result_path is not None:
                if name in PYTEST_SUITES:
                    counts, cases = pytest_counts(result_path)
                else:
                    counts = frontend_counts(result_path, directory)
                if not counts["tests"] or any(
                    count for field, count in counts.items() if field != "tests"
                ):
                    raise ValueError(
                        "report must show completed tests with zero skips or failures"
                    )
                if name in PYTEST_SUITES:
                    validate_pytest_cases(name, cases)
        except (
            OSError,
            ElementTree.ParseError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            if status == "passed":
                status = "incomplete"
            evidence_error = str(exc)
            print(f"{name}: {evidence_error}", file=sys.stderr)
    if evidence_path is not None and (status == "passed" or evidence_path.is_file()):
        try:
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            if status == "passed":
                validate_python_evidence(name, evidence)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if status == "passed":
                status = "incomplete"
            evidence_error = evidence_error or str(exc)
            print(f"{name}: {exc}", file=sys.stderr)
    elapsed = round(time.monotonic() - started, 2)
    print(f"{name}: {status} ({elapsed}s)", flush=True)
    return {
        "name": name,
        "status": status,
        "exit_code": exit_code,
        "seconds": elapsed,
        "command": command,
        "directory": relative_dir,
        "cwd": str(directory),
        "log": log.name,
        "test_counts": counts,
        "test_report": result_path.name if result_path else None,
        "evidence_report": evidence_path.name if evidence_path else None,
        "evidence": evidence,
        "evidence_error": evidence_error,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "profile", choices=("quick", "full"), nargs="?", default="quick"
    )
    parser.add_argument(
        "--reports-dir",
        type=Path,
        default=None,
        help="parent directory for a new run directory (default: system temp)",
    )
    parser.add_argument(
        "--timeout", type=int, default=600, help="seconds allowed per check"
    )
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    try:
        revisions = {repo: git_metadata(repo) for repo in ANCHORS}
        planned_checks = tuple(checks(args.profile))
        for directory in dict.fromkeys(directory for _, directory, _ in planned_checks):
            if directory not in ANCHORS:
                require_git_root(
                    workspace_path(directory), workspace_path(Path(directory).parts[0])
                )
        for script in SMOKE_SCRIPTS.values():
            path = workspace_path("AlphaLive") / script
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"expected a local smoke script at {path}")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(f"expected the three Git checkouts in {WORKSPACE}: {exc}")
    if args.reports_dir:
        args.reports_dir.mkdir(parents=True, exist_ok=True)
    out = Path(
        tempfile.mkdtemp(prefix="alpha-verification-", dir=args.reports_dir)
    ).resolve()
    summary_file = out / "summary.json"
    report = {
        "profile": args.profile,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.executable,
        "revisions": revisions,
        "status": "running",
        "checks": [],
    }

    def save_report():
        summary_file.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    save_report()
    try:
        for name, directory, command in planned_checks:
            report["checks"].append(
                run_check(name, directory, command, out, args.timeout)
            )
            save_report()
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        save_report()
        print(
            f"Verification interrupted. Partial results: {summary_file}",
            file=sys.stderr,
        )
        return 130
    passed = all(check["status"] == "passed" for check in report["checks"])
    report["status"] = "passed" if passed else "failed"
    save_report()
    print(f"Verification {report['status']}. Results: {summary_file}", flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run-pytest"]:
        sys.exit(run_pytest(*sys.argv[2:]))
    sys.exit(main())
