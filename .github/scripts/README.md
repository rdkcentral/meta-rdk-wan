# GitHub Scripts Documentation

Scripts used by the [Update Version Tags workflow](../workflows/README-update-tags.md)
and for local testing. Python 3.8+ standard library and `git` only.

## Scripts Overview

### `update_version_tags.py` (used by the workflow)

Updates one or more component recipes and writes the commit message and PR
description with the per-component change lists. All components are resolved before
any recipe is written.

```bash
python3 .github/scripts/update_version_tags.py \
    --component wan-manager=v2.19.0 \
    --component xdsl-manager=releases/1.7.0-main \
    --title "RDKB-12345 : Update Component Version Tags" \
    --commit-msg-out /tmp/msg.txt --pr-body-out /tmp/pr.md
```

| Option | Description |
|--------|-------------|
| `--component KEY=REF` | Repeatable. `REF` is `vX.Y.Z[-suffix]` or `releases/X.Y.Z-main`; empty `REF` is ignored. |
| `--title` | First line of the commit message / PR title. |
| `--dry-run` | Print the recipe diffs and the commit message, write nothing. |
| `--commit-msg-out`, `--pr-body-out` | Where to write the commit message / PR description (Markdown). |
| `--changed-files-out` | List of modified recipes (used for `git add`). |
| `--github-output` | Appends `changed=true\|false` (GitHub Actions step output). |
| `--changelog-limit` | Max entries per list (default 100). |
| `--repo-root`, `--org` | meta-rdk-wan checkout (default `.`) and GitHub organization (default `rdkcentral`). |

### `update_component.py` (library + single component CLI)

Recipe editor, component repository access (branch detection, change lists) and the
component registry used by the other scripts.

```bash
python3 .github/scripts/update_component.py --dry-run v2.19.0 wan-manager recipes-ccsp/ccsp/rdk-wanmanager.bb
python3 .github/scripts/update_component.py releases/1.7.0-main ipoe-health-check \
    recipes-support/ipoe-health-check/ipoe-health-check.bb
```

- Line based and idempotent: only the component's single active `SRC_URI` entry and
  `GIT_TAG` / `PV` / `SRCREV` are edited; lines are commented/uncommented, never
  duplicated. Ambiguous recipes (two active entries, etc.) are rejected with a clear
  error instead of being guessed.
- Branch detection and change lists use `git clone --bare --filter=tree:0` of the
  component repository (commits only, ~2 s); no GitHub API calls or tokens.

### `test_component_updates.py` (local preview)

Thin wrapper keeping the historical CLI; dry run unless `--live-run` is given.

```bash
python3 .github/scripts/test_component_updates.py --wan-manager v2.19.0 --xdsl-manager v1.6.0
python3 .github/scripts/test_component_updates.py --all-components v1.6.0
python3 .github/scripts/test_component_updates.py --list-components
python3 .github/scripts/test_component_updates.py --wan-manager v2.19.0 --live-run
```

### `tests/` (unit tests)

Offline tests (local `file://` git repositories): tag/branch round trips on the real
recipes, regression tests for the duplicated `SRC_URI` bug, branch detection and change
list generation. They run in CI via `.github/workflows/test-update-scripts.yml`.

```bash
python3 -m unittest discover -s .github/scripts/tests -v
```

## Component Mapping

Defined once in `update_component.py` (`COMPONENTS`).

| Key / CLI flag | Repository | BitBake File |
|----------------|------------|--------------|
| `ppp-manager` | `rdkcentral/ppp-manager` | `recipes-ccsp/ccsp/rdk-ppp-manager.bb` |
| `vlan-manager` | `rdkcentral/vlan-manager` | `recipes-ccsp/ccsp/rdk-vlanmanager.bb` |
| `wan-manager` | `rdkcentral/wan-manager` | `recipes-ccsp/ccsp/rdk-wanmanager.bb` |
| `gpon-manager` | `rdkcentral/gpon-manager` | `recipes-ccsp/ccsp/rdkgponmanager.bb` |
| `xdsl-manager` | `rdkcentral/xdsl-manager` | `recipes-ccsp/ccsp/rdkxdslmanager.bb` |
| `epon-manager` | `rdkcentral/epon-manager` | `recipes-ccsp/ccsp/rdk-eponmanager.bb` |
| `ipoe-health-check` | `rdkcentral/ipoe-health-check` | `recipes-support/ipoe-health-check/ipoe-health-check.bb` |

To add a component: add an entry to `COMPONENTS`, an input to
`update-version-tags.yml` (env variable + `--component` argument) and a row above.
