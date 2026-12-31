# Version Tag Update Workflow

This GitHub workflow updates the RDK WAN component recipes in meta-rdk-wan to a
release **tag** (official releases and release candidates) or to a **release
branch** (sprint validation, built with `AUTOREV`), and opens a pull request whose
commit message and description list every component change included.

## Access Control

This workflow can be triggered by any user with write access to the repository.

## Supported Components

| Component | Repository | BitBake Recipe |
|-----------|------------|----------------|
| PPP Manager | `github.com/rdkcentral/ppp-manager` | `recipes-ccsp/ccsp/rdk-ppp-manager.bb` |
| VLAN Manager | `github.com/rdkcentral/vlan-manager` | `recipes-ccsp/ccsp/rdk-vlanmanager.bb` |
| WAN Manager | `github.com/rdkcentral/wan-manager` | `recipes-ccsp/ccsp/rdk-wanmanager.bb` |
| GPON Manager | `github.com/rdkcentral/gpon-manager` | `recipes-ccsp/ccsp/rdkgponmanager.bb` |
| xDSL Manager | `github.com/rdkcentral/xdsl-manager` | `recipes-ccsp/ccsp/rdkxdslmanager.bb` |
| EPON Manager | `github.com/rdkcentral/epon-manager` | `recipes-ccsp/ccsp/rdk-eponmanager.bb` |
| IPoE Health Check | `github.com/rdkcentral/ipoe-health-check` | `recipes-support/ipoe-health-check/ipoe-health-check.bb` |

## How to Use

1. Go to the repository's **Actions** tab and select **Update Version Tags**.
2. Click **Run workflow** and fill in:
   - **pr_title**: commit and PR title, e.g. `RDKB-12345 : Update WAN Manager to v2.19.0`
   - **source_branch**: branch the PR targets (default `main`)
   - **\<component\>_tag**: a tag (`v2.19.0`) or a release branch (`releases/2.20.0-main`)
     for each component to update; leave the others empty.

## What the Workflow Does

1. Checks out `source_branch`, plus the updater scripts from the ref the workflow was
   started from (so older branches are updated with the current tooling).
2. Runs `.github/scripts/update_version_tags.py`, which for every requested component:
   - validates the reference (`vX.Y.Z[-suffix]` or `releases/X.Y.Z-main`);
   - makes a commits-only partial clone of the component repository (no GitHub API,
     so no rate limits) to verify that the tag/branch exists;
   - for a tag, finds the release branch that contains it (`releases/X.Y.0-main`,
     `releases/X.Y.Z-main`, the branch currently in the recipe, else the lowest
     release branch containing the tag). BitBake requires the `branch=` to contain the
     tagged commit, so the run fails instead of guessing when no branch contains it;
   - edits the recipe (see below) and collects the change list since the previous
     version.

   All components are resolved before any file is written: one bad input aborts the
   run without partial updates.
3. If at least one recipe changed: creates `update-tags-YYYYMMDD-HHMMSS`, commits only
   the changed recipes with the generated commit message, pushes, and opens a PR
   against `source_branch`. The PR description is also shown in the run summary.

## Recipe Layout

Only the component's single active `SRC_URI` entry and the `GIT_TAG`, `PV` and
`SRCREV` lines are touched. Lines are commented/uncommented rather than deleted and
re-inserted, and the `SRC_URI` operator and parameter order are kept, so switching
between tag and branch any number of times never duplicates lines.

**Tag** (`wan_manager_tag = v2.19.0`):
```bitbake
GIT_TAG = "v2.19.0"
SRC_URI := "git://github.com/rdkcentral/wan-manager.git;branch=releases/2.19.0-main;protocol=https;name=WanManager;tag=${GIT_TAG}"
PV = "${GIT_TAG}+git${SRCPV}"
#SRCREV = "${AUTOREV}"
```

**Release branch** (`wan_manager_tag = releases/2.20.0-main`):
```bitbake
#GIT_TAG = "v2.19.0"
SRC_URI := "git://github.com/rdkcentral/wan-manager.git;branch=releases/2.20.0-main;protocol=https;name=WanManager"
#PV = "${GIT_TAG}+git${SRCPV}"
SRCREV = "${AUTOREV}"
```

The commented `#GIT_TAG` records the last released tag and is restored when the recipe
is switched back to a tag. The change list of a branch-mode recipe starts from what it
builds today: the pinned `SRCREV`, or the current branch head for `AUTOREV` (the
`#GIT_TAG` is used only if that branch no longer exists).

## Commit Message and PR Description

The change list per component is built from the component's first-parent history
between the previous and the new version (squash merges `Title (#123)` and
`Merge pull request #123` merges; sync merges are expanded):

```text
RDKB-12345 : Update WAN Manager to v2.19.0

Updated components:
  * WAN Manager: v2.18.9 -> v2.19.0

Tickets: RDKB-67807

WAN Manager: v2.18.9 -> v2.19.0
  Recipe:  recipes-ccsp/ccsp/rdk-wanmanager.bb
  Source:  branch=releases/2.19.0-main tag=v2.19.0 (aac55e9c292d)
  Compare: https://github.com/rdkcentral/wan-manager/compare/v2.18.9...v2.19.0
  New since v2.18.9 (1):
  - RDKB-67807: Enable CI coverity on wan-manager repo (rdkcentral/wan-manager#245) by Sherin Saharia
  In v2.18.9 but not in the new version (1):
  - LTE-3152: [XLE] Activation without GW makes led light RED (rdkcentral/wan-manager#246) by biju-vi
  Not listed: 16 commits already in v2.18.9 as cherry-picks
```

- Fixes that were cherry-picked to both release branches are matched by title and only
  counted, so the list shows what really changes.
- **"In \<old\> but not in the new version"** flags fixes that would be lost
  (downgrades, or a fix released on an older branch but not yet merged forward).
- PR numbers are written as `rdkcentral/<repo>#N` so they link to the component
  repository and do not cross-reference meta-rdk-wan issues.
- The PR description has a summary table, the ticket list, release/compare links and the
  same per-component lists in Markdown.
- Lists are capped at 100 entries per section (`--changelog-limit`), and the PR body is
  shortened further if needed to stay under GitHub's size limit.

## Notes

- PRs opened with the default `GITHUB_TOKEN` do not trigger other workflows. To run CI
  on the generated PR, add a fine-grained PAT or GitHub App token as the repository
  secret `UPDATE_TAGS_TOKEN` (contents + pull-requests write); it is used automatically.
- Runs for the same `source_branch` are serialized.
- Inputs are passed to the scripts through environment variables only, so titles with
  quotes, backticks or `$(...)` are safe.

## Local Testing

```bash
# Preview (dry run): recipe diffs + generated commit message
python3 .github/scripts/test_component_updates.py --wan-manager v2.19.0 --xdsl-manager releases/1.7.0-main

# Same ref for every component / list components
python3 .github/scripts/test_component_updates.py --all-components v1.6.0
python3 .github/scripts/test_component_updates.py --list-components

# Exactly what the workflow runs (writes recipes + message files)
python3 .github/scripts/update_version_tags.py --component wan-manager=v2.19.0 \
    --title "RDKB-12345 : Update WAN Manager" --commit-msg-out /tmp/msg.txt --pr-body-out /tmp/pr.md

# Unit tests (offline)
python3 -m unittest discover -s .github/scripts/tests -v
```

## Troubleshooting

| Message | Cause / fix |
|---------|-------------|
| `Invalid reference '...'` | Use `vX.Y.Z` (optionally `-suffix`) or `releases/X.Y.Z-main`. |
| `Tag vX.Y.Z does not exist in rdkcentral/<repo>` | The tag has not been pushed yet. |
| `No branch of rdkcentral/<repo> contains tag ...` | The tag is not on any branch; BitBake cannot fetch it with `branch=`. Ask the component owner to push the release branch. |
| `Found N active SRC_URI entries for github.com/rdkcentral/<repo>` | The recipe has several active entries for the component; keep one and comment out the rest. |
| `Multiple active GIT_TAG/PV/SRCREV assignments` | Same as above for those variables. |
| `GIT_TAG ... must be set before the immediately expanded SRC_URI :=` | Move `GIT_TAG` above `SRC_URI :=` (`:=` expands `${GIT_TAG}` immediately). |
| "already at the requested version" | Nothing to change; no PR is created. |
