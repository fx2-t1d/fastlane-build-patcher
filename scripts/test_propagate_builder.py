# SPDX-License-Identifier: AGPL-3.0-only
# Contains workflow fixtures derived from T1MFS/LoopFollow.
import tempfile
import unittest
from pathlib import Path
import json
import os
import shlex
import subprocess
from unittest import mock
from types import SimpleNamespace

import builder_overlay
import propagate_builder

from propagate_builder import (
    BUILDER_WORKFLOW,
    COPY_FILES,
    MANAGED_FILES,
    REQUIRED_LANES,
    REQUIRED_WORKFLOWS,
    PatcherError,
    parse_command,
    parse_operation,
    parse_targets,
    replace_final_build_job,
    run_sync,
    run_target,
    synchronize_files,
    validate_profile,
)


FASTFILE = """
APP_IDENTIFIER = "com.#{TEAMID}.LoopFollow#{APP_SUFFIX}"
path = File.join(root, "LoopFollowDisplayNameConfig.xcconfig")
path: "#{GITHUB_WORKSPACE}/LoopFollow.xcodeproj"
scheme: "LoopFollow"
""" + "\n".join(f"lane :{lane} do" for lane in REQUIRED_LANES)

SOURCE_WORKFLOW = """name: 4. Build LoopFollow
env:
  UPSTREAM_REPO: loopandlearn/LoopFollow
jobs:
  check_status:
    runs-on: ubuntu-latest
  build:
    name: Master builder
    steps:
      - run: python3 Scripts/master_build.py
"""

TARGET_WORKFLOW = """name: 4. Build App
on:
  workflow_dispatch:
  schedule:
    - cron: "0 0 * * 0"
env:
  UPSTREAM_REPO: example/App
  APP_SETTING: keep-me
jobs:
  check_status:
    runs-on: ubuntu-latest
    steps:
      - name: Sync upstream changes
        if: |
          vars.SCHEDULED_SYNC != 'false' && github.repository_owner != 'loopandlearn'
        id: sync
        uses: example/sync@v1
  build:
    name: Existing builder
    steps:
      - run: bundle exec fastlane old_build
"""

WORKER = """on:
  workflow_dispatch:
    inputs:
      runner:
        type: choice
        options: [xcode-27, macos-26, macos-26-intel]
      xcode-version:
        type: choice
        options: ["27.0", "26.6", "26.3"]
jobs:
  build:
    runs-on: ${{ inputs.runner }}
    steps:
      - name: Select Xcode version
        env:
          XCODE_VERSION: ${{ inputs.xcode-version }}
        run: echo selecting
      - name: Sync clock
        run: sudo sntp -sS time.windows.com
"""


def make_profile(root, workflow_text):
    (root / "fastlane").mkdir(parents=True)
    (root / ".github/workflows").mkdir(parents=True)
    (root / "Scripts").mkdir()
    (root / "LoopFollow.xcodeproj").mkdir()
    (root / "fastlane/Fastfile").write_text(FASTFILE, encoding="utf-8")
    (root / "Gemfile").write_text("source 'https://rubygems.org'\n", encoding="utf-8")
    (root / "Gemfile.lock").write_text("GEM\n", encoding="utf-8")
    (root / BUILDER_WORKFLOW).write_text(workflow_text, encoding="utf-8")
    for workflow in REQUIRED_WORKFLOWS:
        path = root / workflow
        path.parent.mkdir(parents=True, exist_ok=True)
        jobs = {
            "validate_secrets.yml": ("validate-fastlane-secrets",),
            "add_identifiers.yml": ("identifiers",),
            "create_certs.yml": ("create_certs", "nuke_certs"),
        }[path.name]
        body = ("on:\n  workflow_dispatch:\n" if path.name == "add_identifiers.yml"
                else "on: [workflow_call, workflow_dispatch]\n")
        body += "jobs:\n"
        if path.name != "validate_secrets.yml":
            body += ("  validate:\n    name: Validate\n"
                     "    uses: ./.github/workflows/validate_secrets.yml\n"
                     "    secrets: inherit\n")
        for job in jobs:
            body += f"  {job}:\n"
            if job in ("identifiers", "create_certs"):
                body += "    needs: validate\n"
            body += "    runs-on: xcode-27\n"
            if job == "nuke_certs":
                body += ("    if: ${{ (needs.create_certs.outputs.new_certificate_needed == 'true' "
                         "&& vars.ENABLE_NUKE_CERTS == 'true') || vars.FORCE_NUKE_CERTS == 'true' }}\n")
            body += "    steps:\n      - run: echo test\n"
        path.write_text(body, encoding="utf-8")


class ParseTargetsTests(unittest.TestCase):
    def test_accepts_single_patch_command(self):
        self.assertEqual(parse_command(" patch:fx2-t1d/Loop_Follow "), "fx2-t1d/Loop_Follow")

    def test_accepts_sync_and_patch_operations(self):
        self.assertEqual(parse_operation("sync:fx2-t1d/LoopFollow"), ("sync", "fx2-t1d/LoopFollow"))
        self.assertEqual(parse_operation("patch:fx2-t1d/LoopFollow"), ("patch", "fx2-t1d/LoopFollow"))
        for value in ("sync:../app", "delete:fx2-t1d/LoopFollow", "sync:fx2-t1d/LoopFollow\nsync:x/y"):
            with self.subTest(value=value), self.assertRaises(PatcherError):
                parse_operation(value)

    def test_rejects_malformed_or_multiple_patch_commands(self):
        for value in ("fx2-t1d/LoopFollow", "patch:fx2-t1d/LoopFollow\npatch:other/app", "patch:../app"):
            with self.subTest(value=value), self.assertRaises(PatcherError):
                parse_command(value)

    def test_accepts_unique_repository_lines(self):
        self.assertEqual(
            parse_targets("T1MFS/LoopFollow_Second\n\n# ignored\nT1MFS/LoopFollow_Third"),
            ["T1MFS/LoopFollow_Second", "T1MFS/LoopFollow_Third"],
        )

    def test_rejects_invalid_or_duplicate_repositories(self):
        with self.assertRaises(PatcherError):
            parse_targets("not-a-repository")
        with self.assertRaises(PatcherError):
            parse_targets("T1MFS/LoopFollow\n t1mfs/loopfollow")


class ProfileTests(unittest.TestCase):
    def test_accepts_matching_profile_and_support_workflows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_profile(root, TARGET_WORKFLOW)
            self.assertEqual(validate_profile(root), [])

    def test_rejects_fastfile_with_different_lane(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_profile(root, TARGET_WORKFLOW)
            fastfile = root / "fastlane/Fastfile"
            fastfile.write_text(FASTFILE.replace("lane :build_LoopFollow do", "lane :build_other do"))
            self.assertTrue(any("lane :build_LoopFollow" in issue for issue in validate_profile(root)))

    def test_replaces_only_final_build_job(self):
        result = replace_final_build_job(TARGET_WORKFLOW, SOURCE_WORKFLOW)
        self.assertIn("UPSTREAM_REPO: example/App", result)
        self.assertIn("APP_SETTING: keep-me", result)
        self.assertIn("name: Master builder", result)
        self.assertNotIn("fastlane old_build", result)

    def test_rejects_non_final_build_job(self):
        target = TARGET_WORKFLOW + "  after_build:\n    runs-on: ubuntu-latest\n"
        with self.assertRaises(PatcherError):
            replace_final_build_job(target, SOURCE_WORKFLOW)

    def test_sync_copies_builder_and_preserves_app_workflow_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            make_profile(source, SOURCE_WORKFLOW)
            make_profile(target, TARGET_WORKFLOW)
            for path in COPY_FILES:
                source_file = source / path
                source_file.parent.mkdir(parents=True, exist_ok=True)
                source_file.write_text(WORKER if path.endswith("master_build_worker.yml")
                                       else f"source: {path}\n", encoding="utf-8")

            synchronize_files(source, target)

            for path in COPY_FILES[1:]:
                self.assertEqual((target / path).read_text(), f"source: {path}\n")
            workflow = (target / BUILDER_WORKFLOW).read_text()
            self.assertIn("UPSTREAM_REPO: example/App", workflow)
            self.assertIn("name: Master builder", workflow)
            self.assertNotIn("vars.SCHEDULED_SYNC != 'false' && github.repository_owner", workflow)
            self.assertIn("github.event_name == 'workflow_dispatch'", workflow)
            self.assertIn("github.ref_name == github.event.repository.default_branch", workflow)
            worker = (target / COPY_FILES[0]).read_text()
            self.assertIn("options: [local, xcode-27", worker)
            self.assertIn("Record local Xcode", worker)
            self.assertTrue((target / "Scripts/patcher_master_build.py").is_file())
            paths = [*COPY_FILES, *MANAGED_FILES, BUILDER_WORKFLOW]
            before = {path: (target / path).read_bytes() for path in paths}
            synchronize_files(source, target)
            self.assertEqual(before, {path: (target / path).read_bytes() for path in paths})


class OverlayTests(unittest.TestCase):
    def test_reusable_trigger_receives_phase_inputs_before_top_level_environment(self):
        workflow = TARGET_WORKFLOW.replace("  schedule:\n    - cron: \"0 0 * * 0\"\n",
                                           "  workflow_call:\n    inputs:\n"
                                           "      runner:\n        type: string\n")
        result = builder_overlay.adapt_build(workflow)
        call_section = result.split("  workflow_call:\n", 1)[1].split("\nenv:\n", 1)[0]
        self.assertIn("      validate:\n", call_section)
        self.assertIn("      certificates:\n", call_section)
        self.assertIn("      build:\n", call_section)

    def test_legacy_prepare_signing_controls_validation_but_not_certificates(self):
        workflow = TARGET_WORKFLOW.replace(
            "  workflow_dispatch:\n",
            "  workflow_dispatch:\n    inputs:\n      prepare-signing:\n"
            "        type: boolean\n        default: true\n",
        )
        result = builder_overlay.adapt_build(workflow)
        self.assertIn("inputs.validate != false && inputs.prepare-signing != false", result)
        self.assertIn("inputs.certificates == true", result)

    def test_existing_certificate_job_is_removed(self):
        workflow = TARGET_WORKFLOW.replace(
            "  build:\n", "  check_certs:\n"
            "    uses: ./.github/workflows/create_certs.yml\n  build:\n"
        )
        result = builder_overlay.adapt_build(workflow)
        self.assertNotIn("\n  check_certs:", result)
        self.assertIn("DO_CERTIFICATES", result)

    def test_unknown_signing_job_is_rejected(self):
        workflow = TARGET_WORKFLOW.replace(
            "  build:\n", "  extra_signing:\n"
            "    uses: ./.github/workflows/create_certs.yml\n  build:\n"
        )
        with self.assertRaises(builder_overlay.OverlayError):
            builder_overlay.adapt_build(workflow)

    def test_generated_xcode_report_captures_machine_version(self):
        with tempfile.TemporaryDirectory() as directory:
            tool = Path(directory) / "xcodebuild"
            tool.write_text("#!/bin/sh\nprintf 'Xcode 16.3\\nBuild version test\\n'\n")
            tool.chmod(0o755)
            command = next(line.strip() for line in builder_overlay.REPORT_STEPS.splitlines()
                           if line.strip().startswith("python3 -c "))
            command = command.replace("/usr/bin/xcodebuild", str(tool))
            subprocess.run(shlex.split(command), check=True, env={**os.environ, "RUNNER_TEMP": directory})
            report = json.loads((Path(directory) / "local-xcode.json").read_text())
            self.assertEqual(report, {"xcode": "16.3"})


class UpstreamSyncTests(unittest.TestCase):
    def fake_run(self, merge_status=0, sync_pr=False):
        calls = []

        def run(command, cwd=None, allow_failure=False):
            calls.append(command)
            if command[:2] == ["gh", "api"]:
                return SimpleNamespace(returncode=0, stdout=json.dumps({
                    "default_branch": "main",
                    "source": {"full_name": "upstream/app", "default_branch": "main"},
                }))
            if command[:3] == ["gh", "pr", "list"]:
                prs = ([{"url": "https://example.test/pr", "headRefName": "patcher/upstream-sync-123",
                         "title": "Sync upstream changes"}] if sync_pr else [])
                return SimpleNamespace(returncode=0, stdout=json.dumps(prs))
            if command[:3] == ["git", "merge-base", "--is-ancestor"]:
                return SimpleNamespace(returncode=1, stdout="")
            if command[:2] == ["git", "merge"]:
                return SimpleNamespace(returncode=merge_status, stdout="")
            if command[:2] == ["git", "rev-parse"]:
                return SimpleNamespace(returncode=0, stdout="12345678\n")
            return SimpleNamespace(returncode=0, stdout="https://example.test/pr\n")
        return calls, run

    def test_sync_conflict_never_pushes_or_opens_a_pr(self):
        calls, run = self.fake_run(merge_status=1)
        with mock.patch("propagate_builder.run", side_effect=run), self.assertRaises(PatcherError):
            run_sync("owner/app")
        self.assertFalse(any(command[:2] == ["git", "push"] for command in calls))
        self.assertFalse(any(command[:3] == ["gh", "pr", "create"] for command in calls))

    def test_sync_opens_a_reviewable_pr_without_pushing_default_branch(self):
        calls, run = self.fake_run()
        with mock.patch("propagate_builder.run", side_effect=run):
            run_sync("owner/app")
        push = next(command for command in calls if command[:2] == ["git", "push"])
        self.assertTrue(push[-1].startswith("patcher/upstream-sync-"))
        create = next(command for command in calls if command[:3] == ["gh", "pr", "create"])
        self.assertEqual(create[create.index("--base") + 1], "main")

    def test_pending_sync_blocks_customization(self):
        calls, run = self.fake_run(sync_pr=True)

        def target_run(command, cwd=None, allow_failure=False):
            if command[:2] == ["gh", "api"]:
                calls.append(command)
                return SimpleNamespace(returncode=0, stdout=json.dumps({"default_branch": "main"}))
            return run(command, cwd, allow_failure)
        with mock.patch("propagate_builder.run", side_effect=target_run), self.assertRaises(PatcherError):
            run_target(Path("/unused"), "owner/app")
        self.assertFalse(any(command[:2] == ["git", "clone"] for command in calls))

    def test_patch_rejects_a_fork_that_has_not_merged_upstream(self):
        calls, run = self.fake_run()
        with mock.patch("propagate_builder.run", side_effect=run), self.assertRaises(PatcherError):
            run_target(Path("/unused"), "owner/app")
        self.assertTrue(any(command[:3] == ["git", "merge-base", "--is-ancestor"] for command in calls))
        self.assertFalse(any(command[:2] == ["git", "push"] for command in calls))

    def test_real_merge_creates_only_a_review_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upstream, target = root / "upstream", root / "target"

            def git(repo, *args):
                return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            upstream.mkdir()
            git(upstream, "init", "-b", "main")
            git(upstream, "config", "user.name", "Test")
            git(upstream, "config", "user.email", "test@example.invalid")
            (upstream / "common.txt").write_text("initial\n")
            git(upstream, "add", "common.txt")
            git(upstream, "commit", "-m", "initial")
            subprocess.run(["git", "clone", "--quiet", str(upstream), str(target)], check=True)
            git(target, "config", "user.name", "Test")
            git(target, "config", "user.email", "test@example.invalid")
            (target / "local.txt").write_text("local\n")
            git(target, "add", "local.txt")
            git(target, "commit", "-m", "local")
            original_main = git(target, "rev-parse", "main")
            (upstream / "upstream.txt").write_text("upstream\n")
            git(upstream, "add", "upstream.txt")
            git(upstream, "commit", "-m", "upstream")

            actual_run = propagate_builder.run

            def fake_github(command, cwd=None, allow_failure=False):
                if command[:2] == ["gh", "api"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps({
                        "default_branch": "main",
                        "source": {"full_name": "upstream/app", "default_branch": "main"},
                    }))
                if command[:3] == ["gh", "pr", "list"]:
                    return SimpleNamespace(returncode=0, stdout="[]")
                if command[:3] == ["gh", "pr", "create"]:
                    return SimpleNamespace(returncode=0, stdout="https://example.test/pr\n")
                command = [str(target) if part == "https://github.com/owner/app.git"
                           else str(upstream) if part == "https://github.com/upstream/app.git"
                           else part for part in command]
                return actual_run(command, cwd, allow_failure)

            with mock.patch("propagate_builder.run", side_effect=fake_github):
                run_sync("owner/app")

            self.assertEqual(git(target, "rev-parse", "main"), original_main)
            branch = git(target, "branch", "--list", "patcher/upstream-sync-*").lstrip("* ")
            self.assertTrue(branch.startswith("patcher/upstream-sync-"))
            self.assertEqual(git(target, "show", f"{branch}:local.txt"), "local")
            self.assertEqual(git(target, "show", f"{branch}:upstream.txt"), "upstream")


if __name__ == "__main__":
    unittest.main()
