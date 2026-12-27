#!/usr/bin/env python3
"""Open pull requests that sync LoopFollow's master builder to compatible apps."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import builder_overlay


SOURCE_REPOSITORY = "T1MFS/LoopFollow"
BUILDER_WORKFLOW = ".github/workflows/build_LoopFollow.yml"
WORKER_WORKFLOW = ".github/workflows/master_build_worker.yml"
COPY_FILES = (
    WORKER_WORKFLOW,
    "Scripts/master_build.py",
    "Scripts/test_master_build.py",
)
MANAGED_FILES = (
    "Scripts/patcher_master_build.py",
    *builder_overlay.SIGNING_JOBS,
)
REQUIRED_WORKFLOWS = (
    ".github/workflows/validate_secrets.yml",
    ".github/workflows/add_identifiers.yml",
    ".github/workflows/create_certs.yml",
)
REQUIRED_LANES = (
    "build_LoopFollow",
    "release",
    "identifiers",
    "certs",
    "validate_secrets",
    "nuke_certs",
    "check_and_renew_certificates",
)
FASTFILE_MARKERS = (
    'APP_IDENTIFIER = "com.#{TEAMID}.LoopFollow#{APP_SUFFIX}"',
    'path = File.join(root, "LoopFollowDisplayNameConfig.xcconfig")',
    'path: "#{GITHUB_WORKSPACE}/LoopFollow.xcodeproj"',
    'scheme: "LoopFollow"',
)
BUILDER_BRANCH_PREFIX = "patcher/loopfollow-master-builder-"
PULL_REQUEST_TITLE = "Update LoopFollow master builder"
SYNC_BRANCH_PREFIX = "patcher/upstream-sync-"
SYNC_PULL_REQUEST_TITLE = "Sync upstream changes"
JOB_HEADING = re.compile(r"(?m)^  build:[ \t]*$")
TOP_LEVEL_JOB_HEADING = re.compile(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$")
REPOSITORY_NAME = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")


class PatcherError(Exception):
    """A repository cannot be patched safely or a GitHub operation failed."""


def parse_targets(value):
    targets = []
    seen = set()
    for line in value.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not REPOSITORY_NAME.fullmatch(line):
            raise PatcherError(f"Invalid repository '{line}'; use owner/repository.")
        key = line.casefold()
        if key in seen:
            raise PatcherError(f"Repository '{line}' was listed more than once.")
        seen.add(key)
        targets.append(line)
    if not targets:
        raise PatcherError("Enter at least one target repository, one owner/repository per line.")
    return targets


def parse_command(value):
    match = re.fullmatch(r"patch:([A-Za-z0-9-]+/[A-Za-z0-9._-]+)", value.strip())
    if not match:
        raise PatcherError("Enter a command in the form patch:owner/repository.")
    return match.group(1)


def parse_operation(value):
    match = re.fullmatch(r"(sync|patch):([A-Za-z0-9-]+/[A-Za-z0-9._-]+)", value.strip())
    if not match:
        raise PatcherError("Enter a command in the form sync:owner/repository or patch:owner/repository.")
    return match.group(1), match.group(2)


def validate_profile(repository, require_reusable=False):
    """Return compatibility errors for the LoopFollow browser-build footprint."""
    errors = []
    fastfile_path = repository / "fastlane/Fastfile"
    if not fastfile_path.is_file():
        return ["fastlane/Fastfile is missing."]

    fastfile = fastfile_path.read_text(encoding="utf-8")
    for marker in FASTFILE_MARKERS:
        if marker not in fastfile:
            errors.append(f"Fastfile is missing the LoopFollow profile marker: {marker}")
    for lane in REQUIRED_LANES:
        if not re.search(rf"\blane\s+:{re.escape(lane)}\s+do\b", fastfile):
            errors.append(f"Fastfile is missing lane :{lane}.")

    for path in ("Gemfile", "Gemfile.lock", "LoopFollow.xcodeproj"):
        if not (repository / path).exists():
            errors.append(f"{path} is missing.")

    for workflow in REQUIRED_WORKFLOWS:
        path = repository / workflow
        if not path.is_file():
            errors.append(f"{workflow} is missing.")
        elif require_reusable and "workflow_call:" not in path.read_text(encoding="utf-8"):
            errors.append(f"{workflow} does not expose workflow_call.")

    workflow_path = repository / BUILDER_WORKFLOW
    if not workflow_path.is_file():
        errors.append(f"{BUILDER_WORKFLOW} is missing.")
    elif "jobs:" not in workflow_path.read_text(encoding="utf-8"):
        errors.append(f"{BUILDER_WORKFLOW} has no jobs section.")

    return errors


def final_build_job_start(workflow_text, path):
    matches = list(JOB_HEADING.finditer(workflow_text))
    if len(matches) != 1:
        raise PatcherError(f"{path} must contain exactly one top-level 'build' job.")

    match = matches[0]
    if TOP_LEVEL_JOB_HEADING.search(workflow_text, match.end()):
        raise PatcherError(f"The 'build' job in {path} must be the final job.")
    return match.start()


def replace_final_build_job(target_workflow, source_workflow):
    source_start = final_build_job_start(source_workflow, "LoopFollow's build workflow")
    target_start = final_build_job_start(target_workflow, BUILDER_WORKFLOW)
    return target_workflow[:target_start] + source_workflow[source_start:]


def validate_source(source):
    errors = validate_profile(source, require_reusable=True)
    for path in COPY_FILES:
        if not (source / path).is_file():
            errors.append(f"LoopFollow source file {path} is missing.")
    if not (source / BUILDER_WORKFLOW).is_file():
        errors.append(f"LoopFollow source file {BUILDER_WORKFLOW} is missing.")
    if errors:
        raise PatcherError("LoopFollow source is not a complete builder profile:\n- " + "\n- ".join(errors))


def synchronize_files(source, target):
    """Apply the shared builder files without replacing app-specific settings."""
    errors = validate_profile(target)
    if errors:
        raise PatcherError("Repository does not match the LoopFollow profile:\n- " + "\n- ".join(errors))

    target_workflow_path = target / BUILDER_WORKFLOW
    source_workflow_path = source / BUILDER_WORKFLOW
    new_workflow = replace_final_build_job(
        target_workflow_path.read_text(encoding="utf-8"),
        source_workflow_path.read_text(encoding="utf-8"),
    )

    for relative_path in COPY_FILES:
        source_path = source / relative_path
        target_path = target / relative_path
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target_path)
    target_workflow_path.write_text(new_workflow, encoding="utf-8")
    try:
        builder_overlay.apply(source, target)
    except builder_overlay.OverlayError as error:
        raise PatcherError(str(error)) from error


def run(command, cwd=None, allow_failure=False):
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False)
    if result.returncode and not allow_failure:
        details = result.stderr.strip() or result.stdout.strip()
        raise PatcherError(f"Command failed ({' '.join(command)}): {details}")
    return result


def run_sync(repository):
    metadata = json.loads(run(["gh", "api", f"repos/{repository}"]).stdout)
    upstream = metadata.get("source") or {}
    source_repository = upstream.get("full_name")
    source_branch = upstream.get("default_branch")
    default_branch = metadata.get("default_branch")
    if not source_repository or not REPOSITORY_NAME.fullmatch(source_repository):
        raise PatcherError(f"{repository} is not a fork with an accessible upstream source.")
    if not source_branch or not default_branch:
        raise PatcherError("Could not determine the target or upstream default branch.")

    pull_requests = json.loads(run([
        "gh", "pr", "list", "--repo", repository, "--state", "open",
        "--limit", "1000", "--json", "url,headRefName,title",
    ]).stdout)
    existing = next((pr["url"] for pr in pull_requests
                     if pr["headRefName"].startswith(SYNC_BRANCH_PREFIX)
                     and pr["title"] == SYNC_PULL_REQUEST_TITLE), None)
    if existing:
        print(f"{repository}: existing upstream sync PR {existing}; skipping.")
        return

    with tempfile.TemporaryDirectory(prefix="loopfollow-sync-") as directory:
        target = Path(directory) / "target"
        run(["git", "clone", "--filter=blob:none", "--branch", default_branch,
             f"https://github.com/{repository}.git", str(target)])
        run(["git", "remote", "add", "upstream", f"https://github.com/{source_repository}.git"], cwd=target)
        run(["git", "fetch", "--no-tags", "upstream", source_branch], cwd=target)
        contained = run(["git", "merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD"],
                        cwd=target, allow_failure=True)
        if contained.returncode == 0:
            print(f"{repository}: already includes the upstream default branch.")
            return
        if contained.returncode != 1:
            raise PatcherError(f"Could not compare {repository} with its upstream.")
        upstream_sha = run(["git", "rev-parse", "--short=8", "FETCH_HEAD"], cwd=target).stdout.strip()
        branch = f"{SYNC_BRANCH_PREFIX}{upstream_sha}-{uuid.uuid4().hex[:8]}"
        run(["git", "checkout", "-b", branch], cwd=target)
        run(["git", "config", "user.name", "github-actions[bot]"], cwd=target)
        run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=target)
        merge = run(["git", "merge", "--no-ff", "--no-commit", "FETCH_HEAD"],
                    cwd=target, allow_failure=True)
        if merge.returncode:
            raise PatcherError(
                f"Upstream merge could not be completed automatically for {repository}; "
                "resolve the conflicts in a reviewed sync branch before reapplying the builder."
            )
        run(["git", "commit", "-m", "Merge upstream changes for review"], cwd=target)
        run(["git", "push", "--set-upstream", "origin", branch], cwd=target)
        body = (
            f"Merges `{source_repository}:{source_branch}` into `{repository}:{default_branch}` "
            "for review. After merging this PR, run the patcher again to restore the custom builder."
        )
        url = run([
            "gh", "pr", "create", "--repo", repository, "--base", default_branch,
            "--head", branch, "--title", SYNC_PULL_REQUEST_TITLE, "--body", body,
        ]).stdout.strip()
        print(f"{repository}: opened {url}")


def run_target(source, repository):
    if repository.casefold() == SOURCE_REPOSITORY.casefold():
        raise PatcherError(f"{repository} is the source repository, not a propagation target.")

    metadata = json.loads(run(["gh", "api", f"repos/{repository}"]).stdout)
    default_branch = metadata.get("default_branch")
    if not default_branch:
        raise PatcherError(f"Could not determine the default branch for {repository}.")
    upstream = metadata.get("source") or {}
    if metadata.get("fork") and not upstream:
        raise PatcherError(f"Could not determine the upstream source for {repository}.")

    pull_requests = json.loads(
        run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repository,
                "--state",
                "open",
                "--limit",
                "1000",
                "--json",
                "url,headRefName,title",
            ]
        ).stdout
    )
    pending_sync = next(
        (pr["url"] for pr in pull_requests
         if pr["headRefName"].startswith(SYNC_BRANCH_PREFIX)
         and pr["title"] == SYNC_PULL_REQUEST_TITLE),
        None,
    )
    if pending_sync:
        raise PatcherError(f"Merge the upstream sync PR before applying the builder: {pending_sync}")
    existing = next(
        (
            pr["url"]
            for pr in pull_requests
            if pr["headRefName"].startswith(BUILDER_BRANCH_PREFIX)
            and pr["title"] == PULL_REQUEST_TITLE
        ),
        None,
    )
    if existing:
        print(f"{repository}: existing builder PR {existing}; skipping to avoid a duplicate.")
        return

    with tempfile.TemporaryDirectory(prefix="loopfollow-builder-") as temporary_directory:
        target = Path(temporary_directory) / "target"
        run(
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--branch",
                default_branch,
                f"https://github.com/{repository}.git",
                str(target),
            ]
        )

        if upstream:
            upstream_repository = upstream.get("full_name")
            upstream_branch = upstream.get("default_branch")
            if not upstream_repository or not REPOSITORY_NAME.fullmatch(upstream_repository) or not upstream_branch:
                raise PatcherError(f"Could not determine the upstream default branch for {repository}.")
            run(["git", "remote", "add", "upstream", f"https://github.com/{upstream_repository}.git"],
                cwd=target)
            run(["git", "fetch", "--no-tags", "upstream", upstream_branch], cwd=target)
            contained = run(["git", "merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD"],
                            cwd=target, allow_failure=True)
            if contained.returncode == 1:
                raise PatcherError(
                    f"{repository} does not include the current upstream default branch; "
                    "open and merge a sync PR before applying the builder."
                )
            if contained.returncode != 0:
                raise PatcherError(f"Could not compare {repository} with its upstream.")

        synchronize_files(source, target)
        run(["git", "add", *COPY_FILES, *MANAGED_FILES, BUILDER_WORKFLOW], cwd=target)
        diff = run(["git", "diff", "--cached", "--quiet"], cwd=target, allow_failure=True)
        if diff.returncode == 0:
            print(f"{repository}: already up to date.")
            return
        if diff.returncode != 1:
            raise PatcherError(f"Could not inspect staged changes for {repository}.")

        source_sha = run(["git", "-C", str(source), "rev-parse", "--short=8", "HEAD"]).stdout.strip()
        target_sha = run(["git", "rev-parse", "--short=8", "HEAD"], cwd=target).stdout.strip()
        branch = f"{BUILDER_BRANCH_PREFIX}{source_sha}-{target_sha}-{uuid.uuid4().hex[:8]}"
        run(["git", "checkout", "-b", branch], cwd=target)
        run(["git", "config", "user.name", "github-actions[bot]"], cwd=target)
        run(
            [
                "git",
                "config",
                "user.email",
                "41898282+github-actions[bot]@users.noreply.github.com",
            ],
            cwd=target,
        )
        run(
            ["git", "commit", "-m", "Update LoopFollow master builder"],
            cwd=target,
        )

        run(["git", "push", "--set-upstream", "origin", branch], cwd=target)

        body = (
            f"Syncs the shared LoopFollow master-builder implementation from "
            f"[{SOURCE_REPOSITORY}](https://github.com/{SOURCE_REPOSITORY}).\n\n"
            "Manual builds prefer the local Mac, then fall back to hosted runners; scheduled "
            "builds use hosted runners. Validation and build are selected by default; identifier "
            "and certificate changes are opt-in. The builder reports local Xcode mismatches "
            "after failed attempts. Automatic upstream sync is disabled: use the patcher's "
            "reviewable sync PR before reapplying these changes. Review all workflow changes "
            "and the Mac runner's trust boundary before merging."
        )
        url = run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                repository,
                "--base",
                default_branch,
                "--head",
                branch,
                "--title",
                PULL_REQUEST_TITLE,
                "--body",
                body,
            ]
        ).stdout.strip()
        print(f"{repository}: opened {url}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Checkout of T1MFS/LoopFollow.")
    parser.add_argument(
        "--command",
        help="Target command, sync:owner/repository or patch:owner/repository (defaults to PATCH_COMMAND).",
    )
    parser.add_argument(
        "--targets",
        default="",
        help="Newline-separated owner/repository targets (defaults to TARGET_REPOSITORIES).",
    )
    args = parser.parse_args()

    try:
        command = args.command or os.environ.get("PATCH_COMMAND", "")
        targets_value = args.targets or os.environ.get("TARGET_REPOSITORIES", "")
        if command and targets_value:
            raise PatcherError("Supply either a patch command or target repositories, not both.")
        operation, repository = parse_operation(command) if command else ("patch", None)
        targets = [repository] if command else parse_targets(targets_value)
        if operation == "patch":
            validate_source(args.source)
        failures = []
        for repository in targets:
            try:
                if operation == "sync":
                    run_sync(repository)
                else:
                    run_target(args.source, repository)
            except PatcherError as error:
                print(f"::error::{repository}: {error}", file=sys.stderr)
                failures.append(repository)
        if failures:
            print(
                f"Propagation failed for {len(failures)} of {len(targets)} target(s): "
                + ", ".join(failures),
                file=sys.stderr,
            )
            return 1
        return 0
    except PatcherError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
