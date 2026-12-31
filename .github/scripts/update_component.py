#!/usr/bin/env python3
"""
Component version updater for the meta-rdk-wan layer.

A component recipe is switched between two states.

Release tag (official releases and release candidates)::

    GIT_TAG = "v2.19.0"
    SRC_URI := "git://github.com/rdkcentral/wan-manager.git;branch=releases/2.19.0-main;protocol=https;name=WanManager;tag=${GIT_TAG}"
    PV = "${GIT_TAG}+git${SRCPV}"
    #SRCREV = "${AUTOREV}"

Release branch (sprint validation)::

    #GIT_TAG = "v2.19.0"
    SRC_URI := "git://github.com/rdkcentral/wan-manager.git;branch=releases/2.20.0-main;protocol=https;name=WanManager"
    #PV = "${GIT_TAG}+git${SRCPV}"
    SRCREV = "${AUTOREV}"

Edits are line based and idempotent: only the component's single active SRC_URI
entry and the GIT_TAG / PV / SRCREV assignments are touched, existing lines are
commented/uncommented instead of being deleted/re-inserted, and the assignment
operator and parameter order are preserved. Switching back and forth therefore
never duplicates lines.

Branch detection and changelogs use a commits-only partial clone of the component
repository (no GitHub API calls, so no rate limits or pagination issues).

Usage (single component):
    python3 update_component.py v2.11.0 wan-manager recipes-ccsp/ccsp/rdk-wanmanager.bb
    python3 update_component.py releases/1.4.0-main ipoe-health-check \
        recipes-support/ipoe-health-check/ipoe-health-check.bb
    python3 update_component.py --dry-run v2.11.0 wan-manager recipes-ccsp/ccsp/rdk-wanmanager.bb

Use update_version_tags.py to update several components and generate the
commit message / PR description.
"""

import argparse
import difflib
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

DEFAULT_ORG = "rdkcentral"
DEFAULT_GIT_BASE_URL = "https://github.com"

TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")
BRANCH_RE = re.compile(r"^releases/\d+\.\d+\.\d+-main$")
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

PV_FOR_TAG = "${GIT_TAG}+git${SRCPV}"
AUTOREV = "${AUTOREV}"
# Commented PV/SRCREV lines further away than this from SRC_URI are not reused.
NEARBY_LINES = 5


class UpdateError(Exception):
    """A problem the user has to fix (bad input, ambiguous recipe, missing tag...)."""


@dataclass(frozen=True)
class Component:
    key: str
    display: str
    bb_file: str

    @property
    def repo(self) -> str:
        return self.key


COMPONENTS: Dict[str, Component] = {
    c.key: c
    for c in (
        Component("ppp-manager", "PPP Manager", "recipes-ccsp/ccsp/rdk-ppp-manager.bb"),
        Component("vlan-manager", "VLAN Manager", "recipes-ccsp/ccsp/rdk-vlanmanager.bb"),
        Component("wan-manager", "WAN Manager", "recipes-ccsp/ccsp/rdk-wanmanager.bb"),
        Component("gpon-manager", "GPON Manager", "recipes-ccsp/ccsp/rdkgponmanager.bb"),
        Component("xdsl-manager", "xDSL Manager", "recipes-ccsp/ccsp/rdkxdslmanager.bb"),
        Component("epon-manager", "EPON Manager", "recipes-ccsp/ccsp/rdk-eponmanager.bb"),
        Component("ipoe-health-check", "IPoE Health Check",
                  "recipes-support/ipoe-health-check/ipoe-health-check.bb"),
    )
}


def classify_ref(ref: str) -> str:
    """Return 'tag' or 'branch' for a user supplied reference."""
    if TAG_RE.match(ref):
        return "tag"
    if BRANCH_RE.match(ref):
        return "branch"
    raise UpdateError(
        f"Invalid reference '{ref}'. Expected a version tag (e.g. v1.3.0) "
        f"or a release branch (e.g. releases/1.3.0-main)"
    )


def version_key(text: str) -> Tuple[int, ...]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(int(x) for x in match.groups()) if match else (sys.maxsize,)


# --------------------------------------------------------------------------- #
# Recipe editing
# --------------------------------------------------------------------------- #

_ASSIGN_TEMPLATE = (
    r"^(?P<indent>[ \t]*)(?P<hash>#[ \t]*)?(?P<var>{var})(?P<pre>[ \t]*)"
    r"(?P<op>\?\?=|\?=|:=|=)(?P<post>[ \t]*)\"(?P<value>[^\"]*)\"(?P<tail>.*)$"
)
_SRC_URI_START = re.compile(
    r"^[ \t]*SRC_URI(?::[\w${}-]+)*[ \t]*(?P<op>\?\?=|\?=|:=|\+=|=\+|\.=|=\.|=)"
)


@dataclass
class _Assignment:
    index: int
    match: re.Match

    @property
    def commented(self) -> bool:
        return bool(self.match.group("hash"))

    @property
    def value(self) -> str:
        return self.match.group("value")

    def render(self, value: Optional[str] = None, commented: Optional[bool] = None) -> str:
        m = self.match
        value = m.group("value") if value is None else value
        commented = self.commented if commented is None else commented
        prefix = (m.group("hash") or "#") if commented else ""
        return (f"{m.group('indent')}{prefix}{m.group('var')}{m.group('pre')}"
                f"{m.group('op')}{m.group('post')}\"{value}\"{m.group('tail')}")


@dataclass
class _SrcUri:
    stmt_start: int
    stmt_end: int
    line: int
    span: Tuple[int, int]
    base: str
    params: List[Tuple[str, Optional[str]]]
    op: str

    def get(self, key: str) -> Optional[str]:
        for k, v in self.params:
            if k == key:
                return v
        return None


@dataclass
class RecipeState:
    mode: str                 # "tag" or "branch"
    tag: Optional[str]        # effective tag when in tag mode
    last_tag: Optional[str]   # GIT_TAG value, active or commented (kept in branch mode)
    branch: Optional[str]
    name: Optional[str]
    srcrev: Optional[str]
    op: str

    @property
    def ref(self) -> Optional[str]:
        return self.tag if self.mode == "tag" else self.branch

    def describe(self) -> str:
        if self.mode == "tag":
            return self.tag or "?"
        rev = "AUTOREV" if self.srcrev in (None, AUTOREV) else self.srcrev[:12]
        return f"{self.branch} ({rev})"


class Recipe:
    """Line based editor for the version block of one component in a BitBake recipe."""

    def __init__(self, text: str, repo: str, org: str = DEFAULT_ORG):
        self.lines = text.split("\n")
        self.repo = repo
        self.org = org
        base = rf"(?:git|gitsm)://github\.com/{re.escape(org)}/{re.escape(repo)}(?:\.git)?"
        self._url_re = re.compile(
            rf"(?P<base>{base})(?=[;\s\"\\]|$)(?P<params>(?:;[^\s\"\\;]*)*)(?=[\s\"\\]|$)"
        )

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    # -- scanning ---------------------------------------------------------- #

    def _statements(self) -> Iterator[Tuple[int, int]]:
        i, n = 0, len(self.lines)
        while i < n:
            start = i
            while self.lines[i].rstrip("\r").endswith("\\") and i + 1 < n:
                i += 1
            yield start, i
            i += 1

    def _src_uri(self) -> _SrcUri:
        hits: List[_SrcUri] = []
        for start, end in self._statements():
            head = _SRC_URI_START.match(self.lines[start])
            if not head:
                continue
            for idx in range(start, end + 1):
                for m in self._url_re.finditer(self.lines[idx]):
                    params = []
                    for raw in m.group("params").split(";")[1:]:
                        if raw:
                            key, sep, val = raw.partition("=")
                            params.append((key, val if sep else None))
                    hits.append(_SrcUri(start, end, idx, m.span(), m.group("base"),
                                        params, head.group("op")))
        where = f"github.com/{self.org}/{self.repo}"
        if not hits:
            raise UpdateError(f"No active SRC_URI entry for {where} found in recipe")
        if len(hits) > 1:
            lines = ", ".join(str(h.line + 1) for h in hits)
            raise UpdateError(
                f"Found {len(hits)} active SRC_URI entries for {where} (lines {lines}); "
                f"keep exactly one and comment out the others before re-running"
            )
        return hits[0]

    def _assignments(self, var_pattern: str) -> List[_Assignment]:
        rx = re.compile(_ASSIGN_TEMPLATE.format(var=var_pattern))
        out = []
        for i, line in enumerate(self.lines):
            m = rx.match(line)
            if m:
                out.append(_Assignment(i, m))
        return out

    def _single_active(self, items: List[_Assignment], what: str) -> Optional[_Assignment]:
        active = [a for a in items if not a.commented]
        if len(active) > 1:
            lines = ", ".join(str(a.index + 1) for a in active)
            raise UpdateError(f"Multiple active {what} assignments (lines {lines}); keep only one")
        return active[0] if active else None

    def _srcrev_pattern(self, src: _SrcUri) -> str:
        name = src.get("name")
        return rf"SRCREV(?:_{re.escape(name)})?" if name else "SRCREV"

    @staticmethod
    def _nearest(items: List[_Assignment], anchor: int) -> Optional[_Assignment]:
        close = [a for a in items if abs(a.index - anchor) <= NEARBY_LINES]
        return min(close, key=lambda a: abs(a.index - anchor)) if close else None

    # -- state ------------------------------------------------------------- #

    def state(self) -> RecipeState:
        src = self._src_uri()
        git_tags = self._assignments("GIT_TAG")
        active_tag = self._single_active(git_tags, "GIT_TAG")
        last_tag = active_tag.value if active_tag else None
        if last_tag is None:
            before = [a for a in git_tags if a.index < src.stmt_start] or git_tags
            last_tag = before[-1].value if before else None
        tag_param = src.get("tag")
        tag = None
        if tag_param is not None:
            tag = (active_tag.value if active_tag else None) if "${GIT_TAG}" in tag_param else tag_param
        srcrev = self._single_active(self._assignments(self._srcrev_pattern(src)), "SRCREV")
        return RecipeState(
            mode="tag" if tag_param is not None else "branch",
            tag=tag,
            last_tag=last_tag,
            branch=src.get("branch"),
            name=src.get("name"),
            srcrev=srcrev.value if srcrev else None,
            op=src.op,
        )

    # -- editing ----------------------------------------------------------- #

    def _rewrite_src_uri(self, branch: str, with_tag: bool) -> _SrcUri:
        src = self._src_uri()
        params = [(k, v) for k, v in src.params if k not in ("tag", "rev")]
        if any(k == "branch" for k, _ in params):
            params = [(k, branch if k == "branch" else v) for k, v in params]
        else:
            params.insert(0, ("branch", branch))
        if not any(k == "protocol" for k, _ in params):
            params.append(("protocol", "https"))
        if with_tag:
            params.append(("tag", "${GIT_TAG}"))
        token = src.base + "".join(f";{k}" if v is None else f";{k}={v}" for k, v in params)
        line = self.lines[src.line]
        self.lines[src.line] = line[:src.span[0]] + token + line[src.span[1]:]
        return self._src_uri()

    def set_tag(self, tag: str, branch: str) -> None:
        src = self._rewrite_src_uri(branch, with_tag=True)

        git_tags = self._assignments("GIT_TAG")
        target = self._single_active(git_tags, "GIT_TAG")
        if target is None:
            before = [a for a in git_tags if a.commented and a.index < src.stmt_start]
            target = before[-1] if before else None
        if target is not None:
            self.lines[target.index] = target.render(value=tag, commented=False)
        else:
            self.lines.insert(src.stmt_start, f'GIT_TAG = "{tag}"')
        src = self._src_uri()
        active_tag = self._single_active(self._assignments("GIT_TAG"), "GIT_TAG")
        if src.op == ":=" and active_tag.index > src.stmt_start:
            raise UpdateError(
                f"GIT_TAG (line {active_tag.index + 1}) must be set before the "
                f"immediately expanded SRC_URI := (line {src.stmt_start + 1})"
            )

        pvs = self._assignments("PV")
        target = self._single_active(pvs, "PV")
        if target is None:
            target = self._nearest([a for a in pvs if "GIT_TAG" in a.value], src.stmt_end)
        if target is not None:
            self.lines[target.index] = target.render(value=PV_FOR_TAG, commented=False)
        else:
            self.lines.insert(src.stmt_end + 1, f'PV = "{PV_FOR_TAG}"')

        for rev in self._assignments(self._srcrev_pattern(src)):
            if not rev.commented:
                self.lines[rev.index] = rev.render(commented=True)

    def set_branch(self, branch: str) -> None:
        src = self._rewrite_src_uri(branch, with_tag=False)

        for a in self._assignments("GIT_TAG"):
            if not a.commented:
                self.lines[a.index] = a.render(commented=True)
        for a in self._assignments("PV"):
            if not a.commented and "GIT_TAG" in a.value:
                self.lines[a.index] = a.render(commented=True)

        revs = self._assignments(self._srcrev_pattern(src))
        target = self._single_active(revs, "SRCREV")
        if target is None:
            target = self._nearest([a for a in revs if a.value == AUTOREV], src.stmt_end)
        if target is not None:
            self.lines[target.index] = target.render(value=AUTOREV, commented=False)
        else:
            anchor = src.stmt_end
            pv = self._nearest(self._assignments("PV"), anchor)
            if pv is not None and pv.index == anchor + 1:
                anchor = pv.index
            self.lines.insert(anchor + 1, f'SRCREV = "{AUTOREV}"')


def update_recipe_text(text: str, repo: str, ref: str, branch: Optional[str] = None,
                       org: str = DEFAULT_ORG) -> str:
    """Return recipe text pinned to tag ``ref`` (on ``branch``) or tracking branch ``ref``."""
    recipe = Recipe(text, repo, org)
    if classify_ref(ref) == "tag":
        if not branch:
            raise UpdateError(f"A branch containing tag {ref} is required")
        recipe.set_tag(ref, branch)
    else:
        recipe.set_branch(ref)
    return recipe.text


def unified_diff(old: str, new: str, path: str) -> str:
    return "".join(difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}"))


# --------------------------------------------------------------------------- #
# Component repository access (branch detection + changelog)
# --------------------------------------------------------------------------- #

def run_git(args: Sequence[str], cwd: Optional[Path] = None, check: bool = True,
            retries: int = 1) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for attempt in range(1, retries + 1):
        proc = subprocess.run(["git", *args], cwd=cwd, env=env,
                              encoding="utf-8", errors="replace",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode == 0 or not check:
            return proc
        if attempt < retries:
            time.sleep(2 * attempt)
    raise UpdateError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")


@dataclass
class ChangeEntry:
    sha: str
    title: str
    pr: Optional[int]
    author: str

    def tickets(self) -> List[str]:
        return TICKET_RE.findall(self.title)


_MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+) from (\S+)")
_SYNC_MERGE_RE = re.compile(r"^Merge (?:branch|remote-tracking branch|tag) ")
_TRAILING_PR_RE = re.compile(r"\s*\(#(\d+)\)\s*$")
_NOREPLY_RE = re.compile(r"^(?:\d+\+)?([A-Za-z0-9-]+)@users\.noreply\.github\.com$")


def parse_log_record(record: str) -> Optional[ChangeEntry]:
    sha, name, email, subject, body = (record.strip("\n").split("\x1f") + [""] * 5)[:5]
    if not sha:
        return None
    subject = subject.strip()
    pr = None
    merge = _MERGE_PR_RE.match(subject)
    if merge:
        pr = int(merge.group(1))
        title = next((line.strip() for line in body.splitlines() if line.strip()), merge.group(2))
    elif _SYNC_MERGE_RE.match(subject):
        return None
    else:
        title = subject
        trailing = _TRAILING_PR_RE.search(title)
        if trailing:
            pr = int(trailing.group(1))
            title = title[:trailing.start()]
    handle = _NOREPLY_RE.match(email.strip())
    return ChangeEntry(sha=sha, title=title.strip(), pr=pr,
                       author=handle.group(1) if handle else name.strip())


@dataclass
class Changelog:
    added: List[ChangeEntry]      # in the new version only
    removed: List[ChangeEntry]    # in the previous version only (downgrade / other branch)
    cherry_picked: int            # in both versions under different SHAs, not listed

    def tickets(self) -> List[str]:
        return [t for e in self.added for t in e.tickets()]


_ELLIPSIS_RE = re.compile(r"\s*(?:…|\.\.\.)$")


def _title_key(title: str) -> Tuple[str, bool]:
    """Normalized title, and whether GitHub truncated it with an ellipsis."""
    title = " ".join(title.split()).casefold()
    stripped = _ELLIPSIS_RE.sub("", title)
    return stripped, stripped != title


def _same_title(a: Tuple[str, bool], b: Tuple[str, bool]) -> bool:
    (ta, cut_a), (tb, cut_b) = a, b
    if ta == tb:
        return True
    return (cut_a and tb.startswith(ta)) or (cut_b and ta.startswith(tb))


class ComponentRepo:
    """Commits-only bare clone of a component repository."""

    def __init__(self, repo: str, cache_dir: Path, org: str = DEFAULT_ORG,
                 base_url: str = DEFAULT_GIT_BASE_URL):
        self.repo = repo
        self.org = org
        self.url = f"{base_url.rstrip('/')}/{org}/{repo}.git"
        self.web_url = f"https://github.com/{org}/{repo}"
        self.path = Path(cache_dir) / f"{org}__{repo}.git"
        self._fetched = False

    def fetch(self) -> None:
        if self._fetched:
            return
        if not self.path.exists():
            run_git(["clone", "--quiet", "--bare", "--filter=tree:0", self.url, str(self.path)],
                    retries=3)
        else:
            run_git(["fetch", "--quiet", "--prune", "--tags", "origin",
                     "+refs/heads/*:refs/heads/*"], cwd=self.path, retries=3)
        self._fetched = True

    def rev(self, ref: str) -> Optional[str]:
        self.fetch()
        proc = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                       cwd=self.path, check=False)
        return proc.stdout.strip() if proc.returncode == 0 else None

    def tag_sha(self, tag: str) -> Optional[str]:
        return self.rev(f"refs/tags/{tag}")

    def branch_sha(self, branch: str) -> Optional[str]:
        return self.rev(f"refs/heads/{branch}")

    def is_ancestor(self, commit: str, ref: str) -> bool:
        return run_git(["merge-base", "--is-ancestor", commit, ref],
                       cwd=self.path, check=False).returncode == 0

    def branches_containing(self, commit: str) -> List[str]:
        proc = run_git(["for-each-ref", "--contains", commit, "--format=%(refname:short)",
                        "refs/heads/"], cwd=self.path)
        return [b for b in proc.stdout.split() if b]

    def find_branch_for_tag(self, tag: str, preferred: Sequence[Optional[str]] = ()) -> str:
        """Return the release branch that contains ``tag`` (BitBake checks this)."""
        sha = self.tag_sha(tag)
        if not sha:
            raise UpdateError(f"Tag {tag} does not exist in {self.org}/{self.repo}")
        version = tag[1:].split("-")[0]
        major, minor, _ = version.split(".")
        candidates = [f"releases/{major}.{minor}.0-main", f"releases/{version}-main", *preferred]
        seen = set()
        for branch in candidates:
            if not branch or branch in seen:
                continue
            seen.add(branch)
            if self.branch_sha(branch) and self.is_ancestor(sha, f"refs/heads/{branch}"):
                return branch
        containing = self.branches_containing(sha)
        releases = sorted((b for b in containing if BRANCH_RE.match(b)), key=version_key)
        if releases:
            return releases[0]
        for branch in ("main", "master", *containing):
            if branch in containing:
                return branch
        raise UpdateError(
            f"No branch of {self.org}/{self.repo} contains tag {tag}; "
            f"BitBake requires the SRC_URI branch to contain the tagged commit"
        )

    def _log(self, include: str, excludes: Sequence[str], depth: int = 0) -> List[ChangeEntry]:
        proc = run_git(["log", "--first-parent", "--format=%H%x1f%P%x1f%an%x1f%ae%x1f%s%x1f%b%x1e",
                        include, *(f"^{e}" for e in excludes)], cwd=self.path)
        entries = []
        for record in proc.stdout.split("\x1e"):
            fields = record.strip("\n").split("\x1f")
            if len(fields) < 2 or not fields[0]:
                continue
            parents = fields[1].split()
            entry = parse_log_record("\x1f".join([fields[0], *fields[2:]]))
            if entry:
                entries.append(entry)
            elif len(parents) == 2 and depth < 5:
                # Sync merge (e.g. "Merge branch 'main' into releases/..."): list what it brought in.
                entries += self._log(parents[1], [parents[0], *excludes], depth + 1)
        return entries

    def changelog(self, base: Optional[str], target: str) -> Optional["Changelog"]:
        """Changes between ``base`` and ``target``; None if base is unknown.

        Release branches receive fixes as cherry-picks (new SHAs, same title), so
        commits whose title exists on the other side are counted, not listed.
        """
        if not base:
            return None
        base_sha = self.rev(base)
        target_sha = self.rev(target)
        if not base_sha or not target_sha:
            return None
        new = self._log(target_sha, [base_sha])
        old = self._log(base_sha, [target_sha])
        old_keys = [_title_key(e.title) for e in old]
        new_keys = [_title_key(e.title) for e in new]
        added = [e for e, k in zip(new, new_keys) if not any(_same_title(k, o) for o in old_keys)]
        removed = [e for e, k in zip(old, old_keys) if not any(_same_title(k, n) for n in new_keys)]
        return Changelog(added, removed, len(new) - len(added))

    def compare_url(self, base: str, target: str) -> str:
        return f"{self.web_url}/compare/{base}...{target}"

    def pr_ref(self, number: int) -> str:
        return f"{self.org}/{self.repo}#{number}"

    def pr_url(self, number: int) -> str:
        return f"{self.web_url}/pull/{number}"


# --------------------------------------------------------------------------- #
# Single component update
# --------------------------------------------------------------------------- #

@dataclass
class ComponentUpdate:
    component: Component
    requested: str
    kind: str
    path: Path
    old_text: str
    new_text: str
    before: RecipeState
    after: RecipeState
    target_sha: str
    base_ref: Optional[str]
    changes: Optional[Changelog]
    repo: ComponentRepo
    base_rev: Optional[str] = None
    @property
    def changed(self) -> bool:
        return self.old_text != self.new_text

    def diff(self) -> str:
        return unified_diff(self.old_text, self.new_text, self.component.bb_file)


def plan_update(component: Component, ref: str, repo_root: Path, cache_dir: Path,
                org: str = DEFAULT_ORG, base_url: str = DEFAULT_GIT_BASE_URL) -> ComponentUpdate:
    """Compute (but do not write) the recipe update for one component."""
    kind = classify_ref(ref)
    path = Path(repo_root) / component.bb_file
    if not path.is_file():
        raise UpdateError(f"Recipe not found: {path}")
    old_text = path.read_text(encoding="utf-8")
    try:
        before = Recipe(old_text, component.repo, org).state()
    except UpdateError as exc:
        raise UpdateError(f"{component.bb_file}: {exc}") from None

    repo = ComponentRepo(component.repo, cache_dir, org, base_url)
    if kind == "tag":
        branch = repo.find_branch_for_tag(ref, preferred=[before.branch])
        target_sha = repo.tag_sha(ref)
    else:
        branch = ref
        target_sha = repo.branch_sha(ref)
        if not target_sha:
            raise UpdateError(f"Branch {ref} does not exist in {org}/{component.repo}")

    try:
        new_text = update_recipe_text(old_text, component.repo, ref, branch, org)
        after = Recipe(new_text, component.repo, org).state()
    except UpdateError as exc:
        raise UpdateError(f"{component.bb_file}: {exc}") from None

    # Changelog base: what the recipe builds today. A pinned tag, a pinned SRCREV, or the
    # branch head for AUTOREV; the #GIT_TAG kept in branch mode only if the branch is gone.
    # base_ref is the label; base_rev is the immutable revision used in compare links.
    base_ref = base_rev = base_spec = None
    if before.mode == "tag":
        if before.tag and repo.tag_sha(before.tag):
            base_ref = base_rev = before.tag
            base_spec = f"refs/tags/{before.tag}"
    else:
        pinned = before.srcrev if before.srcrev and SHA_RE.match(before.srcrev) else None
        head = repo.rev(pinned) if pinned else (
            repo.branch_sha(before.branch) if before.branch else None)
        if head:
            base_ref = f"{before.branch}@{head[:12]}" if pinned else before.branch
            base_rev, base_spec = head[:12], head
        elif before.last_tag and repo.tag_sha(before.last_tag):
            base_ref = base_rev = before.last_tag
            base_spec = f"refs/tags/{before.last_tag}"
    changes = repo.changelog(base_spec, target_sha) if base_spec else None

    return ComponentUpdate(component, ref, kind, path, old_text, new_text, before, after,
                           target_sha, base_ref, changes, repo, base_rev)


def gha_error(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error::{message}")
    else:
        print(f"ERROR: {message}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update one RDK WAN component recipe to a version tag or release branch",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Official release with version tag:
  %(prog)s v2.11.0 wan-manager recipes-ccsp/ccsp/rdk-wanmanager.bb

  # Sprint validation with release branch:
  %(prog)s releases/1.4.0-main ipoe-health-check recipes-support/ipoe-health-check/ipoe-health-check.bb
        """,
    )
    parser.add_argument("tag_or_branch", help="Version tag (v2.11.0) or release branch (releases/2.11.0-main)")
    parser.add_argument("repo", help="Repository name (e.g. wan-manager)")
    parser.add_argument("bb_file", help="Path to the BitBake recipe")
    parser.add_argument("--org", default=DEFAULT_ORG, help="GitHub organization (default: %(default)s)")
    parser.add_argument("--git-base-url", default=DEFAULT_GIT_BASE_URL, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="Show the diff without writing the file")
    args = parser.parse_args()

    bb_file = Path(args.bb_file)
    component = Component(args.repo, args.repo, bb_file.name)
    try:
        with tempfile.TemporaryDirectory(prefix="component-repos-") as cache:
            update = plan_update(component, args.tag_or_branch, bb_file.parent, Path(cache),
                                 args.org, args.git_base_url)
    except UpdateError as exc:
        gha_error(str(exc))
        return 1

    print(f"{args.repo}: {update.before.describe()} -> {update.after.describe()} "
          f"(branch {update.after.branch}, commit {update.target_sha[:12]})")
    if not update.changed:
        print("Recipe already up to date")
        return 0
    if args.dry_run:
        print(update.diff())
        print("Dry run: no files written")
    else:
        bb_file.write_text(update.new_text, encoding="utf-8")
        print(f"Updated {bb_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
