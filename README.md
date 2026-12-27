# Fastlane build patcher

This patcher opens reviewable pull requests for LoopFollow-compatible app
repositories. It does not merge them or write directly to an app's default
branch. Secret synchronization and the Mac runner listener remain separate in
[Get_Secrets](https://github.com/fx2-t1d/Get_Secrets).

## Architecture and requirements

- The patcher needs a `GH_PAT` Actions secret with access to the selected
  targets, including permission to push workflow files and create pull
  requests. Protect the patcher repository and restrict access to this token.
- The private Get_Secrets controller reads signing values from the configured
  provider and uses its target-scoped GitHub App to write repository secrets
  and dispatch a target workflow. It does not share the patcher's token.
  Follow its environment and plan requirements before storing provider tokens.
- The Mac listener uses a separate GitHub App with repository Actions read
  and Administration write permissions. Install the updated listener on the
  Mac and select only trusted repositories. Self-hosted jobs run as the Mac
  user and can access its files and keychains.
- The patcher obtains the shared master-builder files from the default branch
  of `T1MFS/LoopFollow`. It checks the expected workflow structure and stops
  rather than guessing when a target or source is incompatible.

The supported app profile uses the `build_LoopFollow` lane,
`LoopFollow.xcodeproj`, its associated signing lanes and workflows,
`.github/workflows/build_LoopFollow.yml`, `Gemfile`, and `Gemfile.lock`.
Other profiles, including MFS_DEV, are not modified.

## Sync and reapply

1. Run **Actions → Propagate LoopFollow master builder → Run workflow** with
   `sync:owner/repository`. For a fork, the patcher merges the root upstream
   repository's default branch into a new branch and opens a sync PR. It stops
   without pushing if the merge has conflicts. Review and merge the PR.
2. Run the workflow again with `patch:owner/repository`. The patcher opens a
   separate PR containing the custom builder. An open sync PR blocks this
   step, as does a fork that is missing commits from its root upstream's
   current default branch. Existing patcher PRs are reported instead of
   duplicated.

The patch PR disables the old direct upstream-sync action and removes its
automatic certificate job. Upstream updates must therefore go through the
sync PR above. Scheduled builds continue on their existing monthly condition,
but no longer build merely because the old sync action found new commits.
Fastfile contents, repository secrets, schedules, and unrelated workflow
settings are not intentionally replaced.

## Build behavior

Manual builds on the target's default branch try the local Mac first, then
GitHub-hosted runners. Manual builds from other branches and scheduled builds
use hosted runners only. The existing listener permits `workflow_dispatch`
jobs by default; only run trusted code on a self-hosted machine. The internal
worker is also manually dispatchable, so people with workflow-dispatch access
must be trusted.

The manual build offers validation and build (enabled by default), with
identifiers and certificates opt-in. Identifier or certificate phases are not
retried after a runner starts because Apple resources may already have changed.
The underlying builder also avoids repeating an uncertain TestFlight upload.
If a target already exposes the legacy `prepare-signing` input, it continues to
control validation; certificate preparation now requires the separate
`certificates` input.

The listener chooses a working Xcode installed on the Mac. The build tries it
even when it differs from the requested Xcode version. If a local phase fails,
the main Actions run summary reports a detected mismatch as a possible cause
and retains it if a hosted fallback succeeds. The worker publishes the actual
local Xcode version as a short-lived artifact for this report. If the worker
cannot publish a version, the summary asks the user to inspect its logs.
Workflows must not subsequently override the machine's selection.

To synchronize secrets and start this builder, run the separate Get_Secrets
controller and select `build_LoopFollow.yml` as the target workflow. Its
dispatch uses the build's default inputs. The controller does not itself wait
for the target build; view the target repository's Actions run for its result.

## License

The original patcher is provided under the MIT license in `LICENSE`. The
builder-derived overlay, controller, and workflow fixtures incorporate
material from `T1MFS/LoopFollow` and are AGPL-3.0-only; see
`LICENSE-AGPL-3.0`. The combined patcher includes those AGPL components.
