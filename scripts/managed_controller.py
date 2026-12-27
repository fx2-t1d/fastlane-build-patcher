#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Derived from Scripts/master_build.py in T1MFS/LoopFollow.
"""Drive the shared LoopFollow builder with machine-aware local fallback."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile

import master_build


VERSION = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}$")
HOSTED_RUNNERS = {"xcode-27", "macos-26", "macos-26-intel"}
_original_safety_result = master_build.safety_result


def safety_result(phase, jobs, cancelled_for_queue=False):
    if phase in ("identifiers", "certificates") and (
        not cancelled_for_queue or any(job.get("runner_id") for job in jobs)
    ):
        raise master_build.BuildError(
            f"{phase} may have changed Apple signing resources; inspect the worker before retrying."
        )
    return _original_safety_result(phase, jobs, cancelled_for_queue)


def report_local_xcode(run_id):
    """Return locally selected versions published by this worker, or None."""
    with tempfile.TemporaryDirectory(prefix="local-xcode-report-") as directory:
        try:
            result = subprocess.run(
                ["gh", "run", "download", str(run_id), "--repo", os.environ["GITHUB_REPOSITORY"],
                 "--pattern", "local-xcode-*", "--dir", directory],
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"::warning::Could not retrieve local Xcode details: {error}", flush=True)
            return None
        if result.returncode:
            return None
        reports = []
        for path in Path(directory).rglob("local-xcode.json"):
            try:
                if path.is_symlink() or path.stat().st_size > 4096:
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            version = data.get("xcode") if isinstance(data, dict) else None
            if isinstance(version, str) and VERSION.fullmatch(version):
                reports.append(version)
        return sorted(set(reports)) or None


def summarize(message):
    print(message, flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(message + "\n\n")


def same_version(left, right):
    a = tuple(int(part) for part in left.split("."))
    b = tuple(int(part) for part in right.split("."))
    return (a + (0,) * (3 - len(a))) == (b + (0,) * (3 - len(b)))


class Controller(master_build.Controller):
    def run_phase(self, phase):
        for runner, xcode in self.runners:
            attempts = 1 if runner == "local" else master_build.ATTEMPTS_PER_RUNNER
            for attempt in range(1, attempts + 1):
                print(f"{phase}: {runner}, requested Xcode {xcode}, attempt {attempt}/{attempts}", flush=True)
                run_id = self.api.dispatch(self.ref, phase, runner, xcode)
                self.active_run = run_id
                print(f"Worker: {os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                      f"{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}", flush=True)
                result = None
                error = None
                try:
                    result = self.monitor(run_id, phase)
                except master_build.BuildError as caught:
                    error = caught
                mismatch = False
                if runner == "local" and result != "success":
                    versions = report_local_xcode(run_id)
                    if versions:
                        actual = ", ".join(versions)
                        mismatch = any(not same_version(version, xcode) for version in versions)
                        if mismatch:
                            summarize(
                                f"**Local Xcode mismatch:** {phase} requested Xcode {xcode}; "
                                f"the Mac used {actual}. An Xcode update may be needed. "
                                f"Inspect worker {run_id} for the actual failure."
                            )
                    else:
                        summarize(
                            f"**Local Xcode unavailable:** could not determine the Mac's Xcode "
                            f"for {phase} (worker {run_id}); inspect that worker's logs."
                        )
                if error is not None:
                    if (runner == "local" and phase == "validate" and mismatch
                            and "reported a configuration error" in str(error)):
                        print("Local validation failed with an Xcode mismatch; trying hosted validation.",
                              flush=True)
                        result = "retry"
                    else:
                        raise error
                self.active_run = None
                if result == "success":
                    return
                self.sleep(15 * attempt)
        raise master_build.BuildError(f"{phase} failed or remained queued on every configured runner.")


def main():
    xcode = os.environ["INITIAL_XCODE"]
    if not VERSION.fullmatch(xcode):
        raise master_build.BuildError("Requested Xcode must be a version such as 26.3.")
    if "." not in xcode:
        xcode += ".0"
    initial_runner = os.environ["INITIAL_RUNNER"]
    if initial_runner == "local":
        print("::warning::The initial runner must be hosted; using xcode-27.", flush=True)
        initial_runner = "xcode-27"
    if initial_runner not in HOSTED_RUNNERS or any(
        runner not in HOSTED_RUNNERS for runner, _ in master_build.FALLBACKS
    ):
        raise master_build.BuildError("The configured fallback list contains an unsupported hosted runner.")
    initial = (initial_runner, xcode)
    runners = list(dict.fromkeys((initial, *master_build.FALLBACKS)))
    if os.environ["LOCAL_ALLOWED"].lower() == "true":
        runners.insert(0, ("local", xcode))
    phases = [
        phase for phase, flag in (
            ("validate", "DO_VALIDATE"), ("identifiers", "DO_IDENTIFIERS"),
            ("certificates", "DO_CERTIFICATES"), ("build", "DO_BUILD"),
        ) if os.environ[flag].lower() == "true"
    ]
    if not phases:
        raise master_build.BuildError("Select at least one build phase.")
    master_build.safety_result = safety_result
    api = master_build.GitHub(os.environ["GH_TOKEN"], os.environ["GITHUB_REPOSITORY"],
                             os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    controller = Controller(api, os.environ["BUILD_REF"], runners)

    def interrupted(signum, _frame):
        raise InterruptedError(f"Received signal {signum}")

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        for phase in phases:
            controller.run_phase(phase)
    finally:
        if controller.active_run is not None:
            try:
                controller.cancel_and_wait(controller.active_run)
            except master_build.BuildError as error:
                print(f"::error::{error}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    try:
        main()
    except (master_build.BuildError, InterruptedError, KeyError) as error:
        print(f"::error::{error}", file=sys.stderr)
        sys.exit(1)
