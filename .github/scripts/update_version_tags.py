#!/usr/bin/env python3
"""
Update several meta-rdk-wan component recipes and generate the commit message
and pull request description (with per-component change lists).

Example:
    python3 .github/scripts/update_version_tags.py \
        --component wan-manager=v2.19.0 --component xdsl-manager=releases/1.7.0-main \
        --title "RDKB-12345 : Update Component Version Tags" \
        --commit-msg-out /tmp/msg.txt --pr-body-out /tmp/body.md

All components are resolved before any recipe is written, so a missing tag or an
ambiguous recipe aborts the run without partial updates.
"""

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from update_component import (  # noqa: E402
    COMPONENTS,
    DEFAULT_GIT_BASE_URL,
    DEFAULT_ORG,
    ChangeEntry,
    ComponentUpdate,
    UpdateError,
    classify_ref,
    gha_error,
    plan_update,
)

DEFAULT_TITLE = "Update Component Version Tags"
DEFAULT_CHANGELOG_LIMIT = 100
MAX_PR_BODY_CHARS = 60000  # GitHub rejects bodies over 65536 characters
_BARE_ISSUE_RE = re.compile(r"(?<![\w/#])#(\d+)\b")


def parse_component_args(values: List[str]) -> Dict[str, str]:
    requested: Dict[str, str] = {}
    errors = []
    for value in values:
        key, sep, ref = value.partition("=")
        key, ref = key.strip(), ref.strip()
        if not sep:
            errors.append(f"Invalid --component '{value}', expected KEY=REF")
        elif key not in COMPONENTS:
            errors.append(f"Unknown component '{key}' (known: {', '.join(COMPONENTS)})")
        elif ref:
            try:
                classify_ref(ref)
                requested[key] = ref
            except UpdateError as exc:
                errors.append(f"{COMPONENTS[key].display}: {exc}")
    if errors:
        raise UpdateError("\n".join(errors))
    if not requested:
        raise UpdateError("No component version provided; specify at least one component")
    return requested


# --------------------------------------------------------------------------- #
# Message generation
# --------------------------------------------------------------------------- #

def _qualified_title(update: ComponentUpdate, entry: ChangeEntry) -> str:
    # A bare "#123" would link to (and spam) meta-rdk-wan issue 123 on GitHub.
    return _BARE_ISSUE_RE.sub(lambda m: update.repo.pr_ref(int(m.group(1))), entry.title)


def _target_label(update: ComponentUpdate) -> str:
    return update.requested if update.kind == "tag" else update.target_sha[:12]


def _compare_url(update: ComponentUpdate) -> Optional[str]:
    if not update.base_ref:
        return None
    return update.repo.compare_url(update.base_rev or update.base_ref, _target_label(update))


def collect_tickets(updates: List[ComponentUpdate]) -> List[str]:
    tickets: List[str] = []
    for update in updates:
        for ticket in update.changes.tickets() if update.changes else []:
            if ticket not in tickets:
                tickets.append(ticket)
    return tickets


def change_summary(update: ComponentUpdate) -> str:
    log = update.changes
    if log is None:
        return "unknown"
    parts = []
    if log.added:
        parts.append(f"{len(log.added)} new")
    if log.removed:
        parts.append(f"{len(log.removed)} not included")
    return ", ".join(parts) or "none"


def _change_sections(update: ComponentUpdate) -> List[Tuple[str, List[ChangeEntry]]]:
    log = update.changes
    base = update.base_ref
    sections = []
    if log and log.added:
        sections.append((f"New since {base}", log.added))
    if log and log.removed:
        sections.append((f"In {base} but not in the new version", log.removed))
    return sections


def _cherry_pick_note(update: ComponentUpdate) -> Optional[str]:
    if update.changes and update.changes.cherry_picked:
        n = update.changes.cherry_picked
        return (f"Not listed: {n} commit{'s' if n != 1 else ''} already in "
                f"{update.base_ref} as cherry-pick{'s' if n != 1 else ''}")
    return None


def build_commit_message(title: str, updates: List[ComponentUpdate], limit: int) -> str:
    changed = [u for u in updates if u.changed]
    lines = [title.strip() or DEFAULT_TITLE, "", "Updated components:"]
    for u in changed:
        lines.append(f"  * {u.component.display}: {u.before.describe()} -> {u.after.describe()}")

    tickets = collect_tickets(changed)
    if tickets:
        lines += ["", "Tickets: " + ", ".join(tickets)]

    for u in changed:
        src = f"branch={u.after.branch}"
        if u.kind == "tag":
            src += f" tag={u.requested}"
        lines += [
            "",
            f"{u.component.display}: {u.before.describe()} -> {u.after.describe()}",
            f"  Recipe:  {u.component.bb_file}",
            f"  Source:  {src} ({u.target_sha[:12]})",
        ]
        compare = _compare_url(u)
        if compare:
            lines.append(f"  Compare: {compare}")
        if u.changes is None:
            lines.append("  Changes: previous version unknown, see the component history")
        elif not (u.changes.added or u.changes.removed):
            lines.append(f"  Changes: none since {u.base_ref}")
        for heading, entries in _change_sections(u):
            lines.append(f"  {heading} ({len(entries)}):")
            for entry in entries[:limit]:
                pr = u.repo.pr_ref(entry.pr) if entry.pr else entry.sha[:9]
                lines.append(f"  - {_qualified_title(u, entry)} ({pr}) by {entry.author}")
            if len(entries) > limit:
                lines.append(f"  - ... and {len(entries) - limit} more, see the compare link")
        note = _cherry_pick_note(u)
        if note:
            lines.append(f"  {note}")
    return "\n".join(lines) + "\n"


def _md(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _run_url() -> Optional[str]:
    env = os.environ
    if all(env.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")):
        return f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    return None


def build_pr_body(updates: List[ComponentUpdate], limit: int) -> str:
    changed = [u for u in updates if u.changed]
    out = [
        "## Component version updates",
        "",
        "| Component | Previous | New | Source branch | Changes |",
        "|-----------|----------|-----|---------------|---------|",
    ]
    for u in changed:
        compare = _compare_url(u)
        count = change_summary(u)
        if compare:
            count = f"[{count}]({compare})"
        out.append(f"| {u.component.display} | `{u.before.describe()}` | `{u.after.describe()}` "
                   f"| `{u.after.branch}` | {count} |")

    tickets = collect_tickets(changed)
    if tickets:
        out += ["", "**Tickets:** " + ", ".join(tickets)]

    for u in changed:
        out += ["", f"### {u.component.display}: `{u.before.describe()}` → `{u.after.describe()}`", ""]
        links = [f"Recipe: `{u.component.bb_file}`"]
        compare = _compare_url(u)
        if compare:
            links.append(f"[Compare]({compare})")
        if u.kind == "tag":
            links.append(f"[Release]({u.repo.web_url}/releases/tag/{u.requested})")
        else:
            links.append(f"[Branch]({u.repo.web_url}/commits/{u.requested}) "
                         f"(head `{u.target_sha[:12]}`, built with AUTOREV)")
        out += [" · ".join(links), ""]
        if u.changes is None:
            out.append("_Previous version unknown; no change list available._")
        elif not (u.changes.added or u.changes.removed):
            out.append(f"_No source changes since `{u.base_ref}`._")
        for heading, entries in _change_sections(u):
            out += [f"**{_md(heading)}:**", ""]
            for entry in entries[:limit]:
                if entry.pr:
                    ref = f"[{u.repo.repo}#{entry.pr}]({u.repo.pr_url(entry.pr)})"
                else:
                    ref = f"[`{entry.sha[:9]}`]({u.repo.web_url}/commit/{entry.sha})"
                out.append(f"- {_md(_qualified_title(u, entry))} ({ref}) by {_md(entry.author)}")
            if len(entries) > limit:
                out.append(f"- … and {len(entries) - limit} more (see compare link)")
            out.append("")
        note = _cherry_pick_note(u)
        if note:
            out.append(f"_{note}._")
        while out[-1] == "":
            out.pop()

    out += [
        "",
        "## Testing checklist",
        "",
        "- [ ] Recipes parse and the updated components build",
        "- [ ] Updated components were smoke tested on target",
        "",
        "---",
    ]
    run_url = _run_url()
    out.append(f"_Generated by the [Update Version Tags workflow]({run_url})._" if run_url
               else "_Generated by update_version_tags.py._")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def run(requested: Dict[str, str], repo_root: Path, title: str = DEFAULT_TITLE,
        dry_run: bool = False, org: str = DEFAULT_ORG, base_url: str = DEFAULT_GIT_BASE_URL,
        limit: int = DEFAULT_CHANGELOG_LIMIT, cache_dir: Optional[Path] = None):
    """Plan all updates, then write recipes. Returns (updates, commit_message, pr_body)."""
    with tempfile.TemporaryDirectory(prefix="component-repos-") as tmp:
        cache = Path(cache_dir or tmp)
        updates = []
        for key, ref in requested.items():
            component = COMPONENTS[key]
            print(f"Resolving {component.display} -> {ref}")
            update = plan_update(component, ref, repo_root, cache, org, base_url)
            state = "changed" if update.changed else "already up to date"
            print(f"  {update.before.describe()} -> {update.after.describe()} "
                  f"[branch {update.after.branch}, {update.target_sha[:12]}, "
                  f"changes: {change_summary(update)}, {state}]")
            updates.append(update)

    if not dry_run:
        for update in updates:
            if update.changed:
                update.path.write_text(update.new_text, encoding="utf-8")
    return updates, build_commit_message(title, updates, limit), fit_pr_body(updates, limit)


def fit_pr_body(updates: List[ComponentUpdate], limit: int) -> str:
    """PR body, listing fewer entries per component if needed to fit GitHub's size limit."""
    body = build_pr_body(updates, limit)
    while len(body) > MAX_PR_BODY_CHARS and limit > 1:
        limit //= 2
        body = build_pr_body(updates, limit)
    return body


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--component", action="append", default=[], metavar="KEY=REF",
                        help=f"Component update, KEY one of: {', '.join(COMPONENTS)}. "
                             "Empty REF values are ignored.")
    parser.add_argument("--repo-root", default=".", type=Path, help="meta-rdk-wan checkout")
    parser.add_argument("--title", default=DEFAULT_TITLE, help="Commit/PR title")
    parser.add_argument("--dry-run", action="store_true", help="Do not write recipes; print diffs")
    parser.add_argument("--commit-msg-out", type=Path, help="Write the commit message here")
    parser.add_argument("--pr-body-out", type=Path, help="Write the PR description (markdown) here")
    parser.add_argument("--changed-files-out", type=Path, help="Write changed recipe paths here")
    parser.add_argument("--github-output", type=Path, help="Append changed=true|false to this file")
    parser.add_argument("--changelog-limit", type=int, default=DEFAULT_CHANGELOG_LIMIT,
                        help="Max entries listed per component (default: %(default)s)")
    parser.add_argument("--org", default=DEFAULT_ORG)
    parser.add_argument("--git-base-url", default=DEFAULT_GIT_BASE_URL, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        requested = parse_component_args(args.component)
        updates, commit_msg, pr_body = run(requested, args.repo_root, args.title, args.dry_run,
                                           args.org, args.git_base_url, args.changelog_limit)
    except UpdateError as exc:
        for line in str(exc).splitlines():
            gha_error(line)
        return 1

    changed = [u for u in updates if u.changed]
    if args.commit_msg_out:
        args.commit_msg_out.write_text(commit_msg, encoding="utf-8")
    if args.pr_body_out:
        args.pr_body_out.write_text(pr_body, encoding="utf-8")
    if args.changed_files_out:
        args.changed_files_out.write_text("".join(f"{u.component.bb_file}\n" for u in changed),
                                          encoding="utf-8")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changed else 'false'}\n")

    if not changed:
        print("All requested components are already up to date; nothing to commit.")
        return 0
    if args.dry_run:
        for u in changed:
            print(u.diff())
        print("----- commit message -----")
        print(commit_msg)
        print("Dry run: no files written")
    else:
        print(f"Updated {len(changed)} recipe(s): " + ", ".join(u.component.bb_file for u in changed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
