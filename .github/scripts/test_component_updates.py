#!/usr/bin/env python3
"""
Preview component version updates locally before running the GitHub workflow.

Thin wrapper around update_version_tags.py that keeps the historical CLI.
By default nothing is written: the recipe diffs and the generated commit
message are printed.

Examples:
    # Version tags (official releases):
    python3 .github/scripts/test_component_updates.py --wan-manager v2.11.0 --xdsl-manager v1.5.0

    # Release branch (sprint validation):
    python3 .github/scripts/test_component_updates.py --wan-manager releases/2.11.0-main

    # Same ref for every component, and also write the recipes:
    python3 .github/scripts/test_component_updates.py --all-components v1.5.0 --live-run
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import update_version_tags  # noqa: E402
from update_component import COMPONENTS  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    for key, component in COMPONENTS.items():
        parser.add_argument(f"--{key}", metavar="REF",
                            help=f"{component.display} tag (vX.Y.Z) or branch (releases/X.Y.Z-main)")
    parser.add_argument("--all-components", metavar="REF", help="Use the same ref for all components")
    parser.add_argument("--live-run", action="store_true", help="Write the recipes (default: dry run)")
    parser.add_argument("--list-components", action="store_true", help="List components and exit")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT,
                        help="meta-rdk-wan checkout (default: %(default)s)")
    parser.add_argument("--title", default=update_version_tags.DEFAULT_TITLE)
    parser.add_argument("--changelog-limit", type=int, default=20)
    args = parser.parse_args()

    if args.list_components:
        print("Available components:")
        for key, component in COMPONENTS.items():
            print(f"  --{key:<20} {component.display:<18} {component.bb_file}")
        return 0

    refs = {key: args.all_components or getattr(args, key.replace("-", "_")) for key in COMPONENTS}
    forwarded = [f"--component={key}={ref}" for key, ref in refs.items() if ref]
    if not forwarded:
        parser.error("No version provided. Specify at least one component or use --all-components.")

    forwarded += ["--repo-root", str(args.repo_root), "--title", args.title,
                  "--changelog-limit", str(args.changelog_limit)]
    if not args.live_run:
        forwarded.append("--dry-run")
    return update_version_tags.main(forwarded)


if __name__ == "__main__":
    sys.exit(main())
