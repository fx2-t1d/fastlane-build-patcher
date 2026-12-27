# SPDX-License-Identifier: AGPL-3.0-only
# Derived from the workflows in T1MFS/LoopFollow.
"""Apply the machine-aware builder overlay to a compatible LoopFollow profile."""

import re
import shutil
from pathlib import Path


WORKER = ".github/workflows/master_build_worker.yml"
BUILD = ".github/workflows/build_LoopFollow.yml"
SIGNING_JOBS = {
    ".github/workflows/validate_secrets.yml": ("validate-fastlane-secrets",),
    ".github/workflows/add_identifiers.yml": ("identifiers",),
    ".github/workflows/create_certs.yml": ("create_certs", "nuke_certs"),
}
LOCAL_RUNNER = """${{ fromJSON(inputs.runner == 'local' && '["self-hosted","macOS","ARM64"]' || toJSON(inputs.runner || 'xcode-27')) }}"""
REPORT_STEPS = """\
      - name: Record local Xcode
        if: ${{ inputs.runner == 'local' }}
        shell: bash
        run: |
          python3 -c 'import json, os, re, subprocess; p = subprocess.run(["/usr/bin/xcodebuild", "-version"], capture_output=True, text=True, check=False); m = re.search(r"^Xcode ([0-9]+(?:\\.[0-9]+){1,2})", p.stdout, re.M) if p.returncode == 0 else None; json.dump({"xcode": m.group(1) if m else "unavailable"}, open(os.path.join(os.environ["RUNNER_TEMP"], "local-xcode.json"), "w", encoding="utf-8"))'
      - name: Publish local Xcode report
        if: ${{ inputs.runner == 'local' }}
        uses: actions/upload-artifact@v4
        with:
          name: local-xcode-${{ github.job }}
          path: ${{ runner.temp }}/local-xcode.json
          retention-days: 1
"""
MANAGED_JOB = """\
  build:
    name: Master builder
    needs: [check_status]
    runs-on: ubuntu-26.04
    timeout-minutes: 360
    permissions:
      actions: write
      contents: read
    if: |
      github.event_name == 'workflow_dispatch' ||
        (vars.SCHEDULED_BUILD != 'false' && needs.check_status.outputs.IS_SECOND_IN_MONTH == 'true')
    steps:
      - name: Checkout controller
        uses: actions/checkout@v5
        with:
          ref: ${{ github.sha }}
      - name: Run build with runner fallback
        env:
          GH_TOKEN: ${{ github.token }}
          BUILD_REF: ${{ github.ref_name }}
          INITIAL_RUNNER: ${{ inputs.runner || 'xcode-27' }}
          INITIAL_XCODE: ${{ inputs.xcode-version || '27.0' }}
          LOCAL_ALLOWED: ${{ github.event_name == 'workflow_dispatch' && github.ref_name == github.event.repository.default_branch }}
          DO_VALIDATE: ${{ github.event_name == 'schedule' || inputs.validate != false }}
          DO_IDENTIFIERS: ${{ github.event_name == 'workflow_dispatch' && inputs.add-identifiers == true }}
          DO_CERTIFICATES: ${{ github.event_name == 'workflow_dispatch' && inputs.certificates == true }}
          DO_BUILD: ${{ github.event_name == 'schedule' || inputs.build != false }}
        run: python3 Scripts/patcher_master_build.py
"""
INPUTS = {
    "validate": ("Validate secrets", "boolean", "true"),
    "add-identifiers": ("Create or update Apple identifiers", "boolean", "false"),
    "certificates": ("Prepare certificates", "boolean", "false"),
    "build": ("Build and upload", "boolean", "true"),
    "xcode-version": ("Requested Xcode version", "string", "'27.0'"),
}


class OverlayError(Exception):
    pass


def replace_once(text, old, new, description):
    if new in text and old not in text:
        return text
    if text.count(old) != 1:
        raise OverlayError(f"Cannot safely update {description}; expected exactly one matching section.")
    return text.replace(old, new, 1)


def event_inputs(text, event, inputs, required=True):
    match = re.search(rf"(?m)^  {re.escape(event)}:[^\n]*\n", text)
    if not match:
        if required:
            raise OverlayError(f"Build workflow must have a {event} trigger.")
        return text
    next_event = re.search(r"(?m)^(?:  [A-Za-z0-9_-]+:|[A-Za-z_][A-Za-z0-9_-]*:)",
                           text[match.end():])
    end = match.end() + next_event.start() if next_event else len(text)
    block = text[match.end():end]
    if "    inputs:" not in block:
        if re.search(r"(?m)^    [^#\s]", block):
            raise OverlayError(f"Cannot safely add inputs to the {event} trigger.")
        block = "    inputs:\n" + block
    for name, (description, kind, default) in inputs.items():
        if not re.search(rf"(?m)^      {re.escape(name)}:", block):
            block += (f"      {name}:\n        description: {description}\n"
                      f"        type: {kind}\n        default: {default}\n")
    return text[:match.end()] + block + text[end:]


def add_report_steps(text, job, path):
    jobs = text.find("\njobs:\n")
    if jobs < 0:
        raise OverlayError(f"{path} has no jobs section.")
    match = re.search(rf"(?m)^  {re.escape(job)}:[ \t]*\n", text[jobs:])
    if not match:
        raise OverlayError(f"{path} is missing the expected {job} job.")
    start = jobs + match.start()
    following = re.search(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$", text[start + len(match.group()):])
    end = start + len(match.group()) + following.start() if following else len(text)
    block = text[start:end]
    if "      - name: Record local Xcode\n" in block:
        return text
    block = replace_once(block, "    steps:\n", "    steps:\n" + REPORT_STEPS, f"{path} {job} steps")
    return text[:start] + block + text[end:]


def add_reusable_inputs(text, path):
    if "  workflow_call:\n    inputs:\n      runner:\n" in text:
        return text
    inputs = ("  workflow_call:\n    inputs:\n      runner:\n"
              "        type: string\n        default: xcode-27\n")
    if not path.endswith("validate_secrets.yml"):
        inputs += "      skip-validation:\n        type: boolean\n        default: false\n"
    inline = "on: [workflow_call, workflow_dispatch]\n"
    manual = "on:\n  workflow_dispatch:\n"
    if inline in text:
        return replace_once(text, inline, "on:\n  workflow_dispatch:\n" + inputs, f"{path} triggers")
    if "workflow_call" not in text and manual in text:
        return replace_once(text, manual, manual + inputs, f"{path} triggers")
    raise OverlayError(f"Cannot safely add reusable runner inputs to {path}.")


def adapt_legacy_signing(text, path, jobs):
    text = add_reusable_inputs(text, path)
    if "runs-on: " + LOCAL_RUNNER in text and "      - name: Record local Xcode\n" in text:
        return text
    legacy_runner = "runs-on: xcode-27"
    if text.count(legacy_runner) == len(jobs):
        text = text.replace(legacy_runner, "runs-on: ${{ inputs.runner || 'xcode-27' }}")
    if path.endswith("validate_secrets.yml"):
        return text

    legacy_validate = (
        "  validate:\n    name: Validate\n"
        "    uses: ./.github/workflows/validate_secrets.yml\n    secrets: inherit\n"
    )
    updated_validate = (
        "  validate:\n    name: Validate\n    if: ${{ !inputs.skip-validation }}\n"
        "    uses: ./.github/workflows/validate_secrets.yml\n    secrets: inherit\n"
        "    with:\n      runner: ${{ inputs.runner || 'xcode-27' }}\n"
    )
    text = replace_once(text, legacy_validate, updated_validate, f"{path} validation job")
    if path.endswith("add_identifiers.yml"):
        old = "    needs: validate\n    runs-on: ${{ inputs.runner || 'xcode-27' }}"
        new = ("    needs: validate\n"
               "    if: ${{ !cancelled() && (needs.validate.result == 'success' || needs.validate.result == 'skipped') }}\n"
               "    runs-on: ${{ inputs.runner || 'xcode-27' }}")
        text = replace_once(text, old, new, f"{path} identifiers condition")
    else:
        old = "    needs: validate\n    runs-on: ${{ inputs.runner || 'xcode-27' }}"
        new = ("    needs: validate\n"
               "    if: ${{ !cancelled() && (needs.validate.result == 'success' || needs.validate.result == 'skipped') }}\n"
               "    runs-on: ${{ inputs.runner || 'xcode-27' }}")
        text = replace_once(text, old, new, f"{path} certificate condition")
        old_nuke = "    if: ${{ (needs.create_certs.outputs.new_certificate_needed == 'true' && vars.ENABLE_NUKE_CERTS == 'true') || vars.FORCE_NUKE_CERTS == 'true' }}"
        new_nuke = "    if: ${{ !cancelled() && needs.create_certs.result == 'success' && (needs.validate.result == 'success' || needs.validate.result == 'skipped') && ((needs.create_certs.outputs.new_certificate_needed == 'true' && vars.ENABLE_NUKE_CERTS == 'true') || vars.FORCE_NUKE_CERTS == 'true') }}"
        text = replace_once(text, old_nuke, new_nuke, f"{path} certificate revocation condition")
    return text


def adapt_signing(text, path, jobs):
    text = adapt_legacy_signing(text, path, jobs)
    old = "runs-on: ${{ inputs.runner || 'xcode-27' }}"
    count = text.count(old)
    if count == len(jobs):
        text = text.replace(old, "runs-on: " + LOCAL_RUNNER)
    elif text.count("runs-on: " + LOCAL_RUNNER) != len(jobs):
        raise OverlayError(f"{path} has unexpected runner settings.")
    for job in jobs:
        text = add_report_steps(text, job, path)
    old_clock = "      - name: Sync clock\n        run: sudo sntp -sS time.windows.com"
    new_clock = "      - name: Sync clock\n        if: ${{ inputs.runner != 'local' }}\n        run: sudo sntp -sS time.windows.com"
    if old_clock in text:
        text = text.replace(old_clock, new_clock)
    return text


def adapt_worker(text):
    text = replace_once(text, "options: [xcode-27, macos-26, macos-26-intel]",
                        "options: [local, xcode-27, macos-26, macos-26-intel]", "worker runner choices")
    text = replace_once(text, '        type: choice\n        options: ["27.0", "26.6", "26.3"]\n',
                        "        type: string\n", "worker Xcode input")
    text = replace_once(text, "runs-on: ${{ inputs.runner }}", "runs-on: " + LOCAL_RUNNER, "worker runner")
    text = replace_once(text, "      - name: Select Xcode version\n        env:",
                        "      - name: Select Xcode version\n        if: ${{ inputs.runner != 'local' }}\n        env:",
                        "worker Xcode selection")
    old_clock = "      - name: Sync clock\n        run: sudo sntp -sS time.windows.com"
    new_clock = "      - name: Sync clock\n        if: ${{ inputs.runner != 'local' }}\n        run: sudo sntp -sS time.windows.com"
    text = replace_once(text, old_clock, new_clock, "worker clock sync")
    return add_report_steps(text, "build", WORKER)


def adapt_build(text):
    legacy = bool(re.search(r"(?m)^      prepare-signing:", text))
    inputs = dict(INPUTS)
    if legacy:
        inputs["prepare-signing"] = ("Legacy: also controls validation", "boolean", "true")
        text = text.replace("description: Validate secrets and check certificates before building",
                            "description: Legacy option; use certificates to prepare certificates")
    text = event_inputs(text, "workflow_dispatch", inputs)
    text = event_inputs(text, "workflow_call", inputs, required=False)
    auto_sync = "vars.SCHEDULED_SYNC != 'false' && github.repository_owner != 'loopandlearn'"
    disabled_sync = "false"
    text = replace_once(text, auto_sync, disabled_sync, "automatic upstream sync")
    cert_job = re.search(
        r"(?ms)^  check_certs:[ \t]*\n.*?(?=^  [A-Za-z0-9_-]+:[ \t]*$|\Z)", text
    )
    if cert_job:
        if "uses: ./.github/workflows/create_certs.yml" not in cert_job.group():
            raise OverlayError("The existing check_certs job is not the expected signing workflow.")
        text = text[:cert_job.start()] + text[cert_job.end():]
    if re.search(r"(?m)^\s*uses:\s+\./\.github/workflows/(create_certs|add_identifiers)\.yml", text):
        raise OverlayError("Build workflow has additional signing jobs; review them before patching.")
    if re.search(r"(?m)^\s*needs:.*\bcheck_certs\b", text):
        raise OverlayError("Another build job depends on the removed check_certs job.")
    matches = list(re.finditer(r"(?m)^  build:[ \t]*$", text))
    if len(matches) != 1 or re.search(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$", text[matches[0].end():]):
        raise OverlayError("Build workflow must have one final build job.")
    job = MANAGED_JOB
    if legacy:
        job = job.replace(
            "github.event_name == 'schedule' || inputs.validate != false",
            "github.event_name == 'schedule' || (inputs.validate != false && inputs.prepare-signing != false)",
        )
    return text[:matches[0].start()] + job


def apply(source, target):
    paths = {BUILD: adapt_build((target / BUILD).read_text(encoding="utf-8")),
             WORKER: adapt_worker((source / WORKER).read_text(encoding="utf-8"))}
    for path, jobs in SIGNING_JOBS.items():
        paths[path] = adapt_signing((target / path).read_text(encoding="utf-8"), path, jobs)
    for path, contents in paths.items():
        (target / path).write_text(contents, encoding="utf-8")
    shutil.copyfile(Path(__file__).with_name("managed_controller.py"), target / "Scripts/patcher_master_build.py")
