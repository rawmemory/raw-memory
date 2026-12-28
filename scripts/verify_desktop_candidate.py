"""Exercise offline desktop journeys and save a machine-readable candidate report."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path, help="Local Chromium executable. Defaults to Playwright Chromium.")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Python assertions must be enabled")
    report_dir = Path(tempfile.mkdtemp(prefix="raw-memory-candidate-"))
    print(report_dir, flush=True)
    report = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
        "scope": "offline synthetic journeys",
        "requires_separate_checks": ["full regression", "signed install", "device permissions", "owner trial"],
        "checks": {},
    }
    checks = {
        "desktop": ["-m", "pytest", "-q", "tests/test_installer_recovery.py", "tests/test_desktop_setup.py",
                    "tests/test_workbench_capture_controls.py", "tests/test_capture_to_agent_acceptance.py",
                    "tests/test_codex_resume.py", "tests/test_capture_bookmark_receipts.py",
                    "tests/test_wave4d_project_search_fts_lock.py", "-k", "not test_live_ro_db",
                    f"--junitxml={report_dir / 'desktop.xml'}", "-o",
                    f"cache_dir={report_dir / 'cache'}"],
        "routes": ["scripts/smoke_workbench_routes.py", "--screenshots", str(report_dir / "screens")],
        "inventory": ["scripts/evaluate_work_inventory.py"],
        "continuation": ["scripts/smoke_codex_continuation.py"],
    }
    if args.browser:
        checks["routes"].extend(["--browser", str(args.browser.resolve(strict=True))])
    with tempfile.TemporaryDirectory() as home:
        env = {key: os.environ[key] for key in ("PATH", "LANG", "PLAYWRIGHT_BROWSERS_PATH") if key in os.environ}
        env.update(HOME=home, CFFIXED_USER_HOME=home, TMPDIR=home, PYTHONNOUSERSITE="1",
                   NODE_PATH=str(ROOT / "extensions/browser/node_modules"), HF_HUB_OFFLINE="1")
        for name, argv in checks.items():
            started = time.monotonic()
            with (report_dir / f"{name}.log").open("w") as output:
                try:
                    result = subprocess.run([sys.executable, *argv], cwd=ROOT, env=env, timeout=360,
                                            stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                    passed = result.returncode == 0
                except subprocess.TimeoutExpired:
                    passed = False
            if name == "desktop" and passed:
                cases = ET.parse(report_dir / "desktop.xml").findall(".//testcase")
                skipped = sum(case.find("skipped") is not None for case in cases)
                report["desktop"] = {"total": len(cases), "skipped": skipped}
                passed = bool(cases) and not skipped
            if passed and name == "inventory":
                data = json.loads((report_dir / "inventory.log").read_text())
                passed = not data["issues"] and len(data["counts"]) == 4 and all(
                    row["truth"] and row["truth"] == row["hit"] for row in data["counts"].values()
                )
            report["checks"][name] = dict(passed=passed, seconds=round(time.monotonic() - started, 2))
            print(name, "PASS" if passed else "FAILED", flush=True)
    report["passed"] = all(item["passed"] for item in report["checks"].values())
    (report_dir / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
