#!/usr/bin/env python3
"""
Hermetic tests for the component version updater (no network access needed).

Run from the repository root:
    python3 -m unittest discover -s .github/scripts/tests -v
"""

import difflib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS.parents[1]
sys.path.insert(0, str(SCRIPTS))

from update_component import (  # noqa: E402
    COMPONENTS,
    ComponentRepo,
    Recipe,
    UpdateError,
    parse_log_record,
)
import update_version_tags  # noqa: E402

AUTOREV_COMMENT = '#SRCREV = "${AUTOREV}"'


def added_and_removed(old: str, new: str):
    added, removed = [], []
    for line in difflib.ndiff(old.splitlines(), new.splitlines()):
        if line.startswith("+ "):
            added.append(line[2:])
        elif line.startswith("- "):
            removed.append(line[2:])
    return added, removed


def switch(text: str, repo: str, *, branch: str, tag: str = None) -> str:
    recipe = Recipe(text, repo)
    if tag:
        recipe.set_tag(tag, branch)
    else:
        recipe.set_branch(branch)
    return recipe.text


class RecipeTests(unittest.TestCase):

    def test_real_recipes_round_trip_without_accumulating_lines(self):
        for component in COMPONENTS.values():
            with self.subTest(component=component.key):
                original = (REPO_ROOT / component.bb_file).read_text()
                state = Recipe(original, component.repo).state()
                if state.mode != "tag":
                    continue
                on_branch = switch(original, component.repo, branch="releases/99.0.0-main")
                self.assertEqual(Recipe(on_branch, component.repo).state().srcrev, "${AUTOREV}")
                self.assertEqual(on_branch, switch(on_branch, component.repo,
                                                   branch="releases/99.0.0-main"))

                back = switch(on_branch, component.repo, branch=state.branch, tag=state.tag)
                added, removed = added_and_removed(original, back)
                self.assertEqual(removed, [])
                self.assertTrue(set(added) <= {AUTOREV_COMMENT}, added)

                # A second cycle must be byte-identical (nothing piles up).
                again = switch(switch(back, component.repo, branch="releases/99.0.0-main"),
                               component.repo, branch=state.branch, tag=state.tag)
                self.assertEqual(again, back)

    def test_name_as_last_parameter_does_not_duplicate_recipe(self):
        text = (
            'GIT_TAG = "v1.6.0"\n'
            'SRC_URI = "git://github.com/rdkcentral/xdsl-manager.git;branch=releases/1.6.0-main;'
            'protocol=https;tag=${GIT_TAG};name=xDSLManager"\n'
            'PV = "${GIT_TAG}+git${SRCPV}"\n'
            'S = "${WORKDIR}/git"\n'
            'inherit autotools\n'
        )
        new = switch(text, "xdsl-manager", branch="releases/1.7.0-main")
        self.assertEqual(new.count("inherit autotools"), 1)
        self.assertIn('SRC_URI = "git://github.com/rdkcentral/xdsl-manager.git;'
                      'branch=releases/1.7.0-main;protocol=https;name=xDSLManager"\n', new)
        self.assertEqual(len(new.splitlines()), len(text.splitlines()) + 1)

    def test_operator_and_parameter_order_preserved(self):
        text = (
            'GIT_TAG = "v1.0.0"\n'
            'SRC_URI += "git://github.com/rdkcentral/ppp-manager.git;protocol=https;'
            'name=PPP;branch=releases/1.0.0-main;tag=${GIT_TAG}"\n'
        )
        new = switch(text, "ppp-manager", branch="releases/1.1.0-main")
        self.assertIn('SRC_URI += "git://github.com/rdkcentral/ppp-manager.git;protocol=https;'
                      'name=PPP;branch=releases/1.1.0-main"', new)

    def test_multiline_src_uri(self):
        text = (
            'GIT_TAG = "v1.0.0"\n'
            'SRC_URI = "\\\n'
            '    git://github.com/rdkcentral/gpon-manager.git;branch=releases/1.0.0-main;'
            'protocol=https;name=GPON;tag=${GIT_TAG} \\\n'
            '    file://0001-fix.patch \\\n'
            '"\n'
            'PV = "${GIT_TAG}+git${SRCPV}"\n'
        )
        new = switch(text, "gpon-manager", branch="releases/1.1.0-main")
        lines = new.splitlines()
        self.assertIn("    file://0001-fix.patch \\", lines)
        self.assertEqual(lines[4:7], ['"', '#PV = "${GIT_TAG}+git${SRCPV}"', 'SRCREV = "${AUTOREV}"'])
        self.assertEqual(switch(new, "gpon-manager", branch="releases/1.0.0-main", tag="v1.0.0"),
                         text + AUTOREV_COMMENT + "\n")

    def test_only_one_active_src_uri_entry_is_accepted(self):
        url = "git://github.com/rdkcentral/epon-manager.git;branch=releases/1.0.0-main"
        Recipe(f'#SRC_URI = "{url}"\nSRC_URI = "{url}"\n', "epon-manager").state()
        with self.assertRaisesRegex(UpdateError, "Found 2 active SRC_URI entries"):
            Recipe(f'SRC_URI = "{url}"\nSRC_URI += "{url}"\n', "epon-manager").state()

    def test_tag_mode_inserts_missing_git_tag_and_pv(self):
        text = ('SRC_URI = "git://github.com/rdkcentral/vlan-manager.git;'
                'branch=releases/1.0.0-main;protocol=https"\nSRCREV = "${AUTOREV}"\n')
        new = switch(text, "vlan-manager", branch="releases/1.0.0-main", tag="v1.0.1")
        self.assertEqual(new.splitlines(), [
            'GIT_TAG = "v1.0.1"',
            'SRC_URI = "git://github.com/rdkcentral/vlan-manager.git;'
            'branch=releases/1.0.0-main;protocol=https;tag=${GIT_TAG}"',
            'PV = "${GIT_TAG}+git${SRCPV}"',
            AUTOREV_COMMENT,
        ])


def git(*args, cwd):
    env = dict(os.environ, GIT_AUTHOR_NAME="Alice", GIT_COMMITTER_NAME="Alice",
               GIT_AUTHOR_EMAIL="1234+alice@users.noreply.github.com",
               GIT_COMMITTER_EMAIL="alice@example.com", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def commit(cwd, subject, body=None):
    args = ["commit", "-q", "--allow-empty", "-m", subject]
    if body:
        args += ["-m", body]
    git(*args, cwd=cwd)


class FakeGitHub:
    """file:// stand-in for github.com/rdkcentral/wan-manager.

    releases/1.2.0-main:  c0 - Fix A (#10) [v1.2.0] - Hotfix D (#14) [v1.2.1]
    main:                 c0 - B (#11) - Merge PR #12 (C) - Fix A (#13, forward port)
    releases/1.3.0-main:  forked after PR #12, then "Merge branch 'main'" [v1.3.0] - E (#15) [v1.4.0]
    """

    def __init__(self, root: Path):
        self.base_url = root.as_uri()
        work = root / "rdkcentral" / "wan-manager.git"
        work.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=work)
        commit(work, "Initial commit")
        git("checkout", "-q", "-b", "releases/1.2.0-main", cwd=work)
        commit(work, "RDKB-1: Fix A (#10)")
        git("tag", "v1.2.0", cwd=work)
        commit(work, "RDKB-4: Hotfix D (#14)")
        git("tag", "v1.2.1", cwd=work)
        git("checkout", "-q", "main", cwd=work)
        commit(work, "RDKB-2: Feature B (#11)")
        git("checkout", "-q", "-b", "feature", cwd=work)
        commit(work, "wip")
        git("checkout", "-q", "main", cwd=work)
        git("merge", "-q", "--no-ff", "feature", "-m", "Merge pull request #12 from alice/feature",
            "-m", "RDKB-3: Feature C", cwd=work)
        git("branch", "releases/1.3.0-main", cwd=work)
        commit(work, "RDKB-1: Fix A (#13)")
        git("checkout", "-q", "releases/1.3.0-main", cwd=work)
        git("merge", "-q", "--no-ff", "main", "-m", "Merge branch 'main' into releases/1.3.0-main",
            cwd=work)
        git("tag", "v1.3.0", cwd=work)
        commit(work, "RDKB-5: Feature E (#15)")
        git("tag", "v1.4.0", cwd=work)
        git("checkout", "-q", "main", cwd=work)


class ComponentRepoTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.github = FakeGitHub(root / "remote")
        cls.repo = ComponentRepo("wan-manager", root / "cache", base_url=cls.github.base_url)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_find_branch_for_tag(self):
        self.assertEqual(self.repo.find_branch_for_tag("v1.2.1"), "releases/1.2.0-main")
        # No releases/1.4.0-main: fall back to the lowest release branch containing it.
        self.assertEqual(self.repo.find_branch_for_tag("v1.4.0"), "releases/1.3.0-main")
        with self.assertRaisesRegex(UpdateError, "Tag v9.9.9 does not exist"):
            self.repo.find_branch_for_tag("v9.9.9")

    def test_changelog_skips_cherry_picks_and_expands_sync_merges(self):
        log = self.repo.changelog("refs/tags/v1.2.1", "refs/tags/v1.3.0")
        self.assertEqual([(e.pr, e.title, e.author) for e in log.added], [
            (12, "RDKB-3: Feature C", "alice"),
            (11, "RDKB-2: Feature B", "alice"),
        ])
        self.assertEqual([e.pr for e in log.removed], [14])
        self.assertEqual(log.cherry_picked, 1)
        self.assertEqual(log.tickets(), ["RDKB-3", "RDKB-2"])

    def test_parse_log_record_handles_truncated_squash_titles(self):
        entry = parse_log_record("abc\x1fBob\x1fbob@corp.com\x1fRDKB-9 : Long title… (#7)\x1f")
        self.assertEqual((entry.pr, entry.title, entry.author), (7, "RDKB-9 : Long title…", "Bob"))


class RunTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.github = FakeGitHub(root / "remote")
        self.layer = root / "layer"
        self.recipes = {}
        for key, tag, branch in (("wan-manager", "v1.2.1", "releases/1.2.0-main"),
                                 ("vlan-manager", "v1.0.0", "releases/1.0.0-main")):
            path = self.layer / COMPONENTS[key].bb_file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f'GIT_TAG = "{tag}"\n'
                f'SRC_URI := "git://github.com/rdkcentral/{key}.git;branch={branch};'
                f'protocol=https;name=X;tag=${{GIT_TAG}}"\n'
                'PV = "${GIT_TAG}+git${SRCPV}"\n')
            self.recipes[key] = path

    def tearDown(self):
        self.tmp.cleanup()

    def test_updates_recipe_and_builds_messages(self):
        updates, msg, body = update_version_tags.run(
            {"wan-manager": "v1.3.0"}, self.layer, title="RDKB-100 : Bump WAN Manager",
            base_url=self.github.base_url)
        self.assertTrue(updates[0].changed)
        self.assertIn("branch=releases/1.3.0-main;", self.recipes["wan-manager"].read_text())
        self.assertTrue(msg.startswith("RDKB-100 : Bump WAN Manager\n\nUpdated components:\n"
                                       "  * WAN Manager: v1.2.1 -> v1.3.0\n"))
        self.assertIn("Tickets: RDKB-3, RDKB-2\n", msg)
        self.assertIn("  - RDKB-3: Feature C (rdkcentral/wan-manager#12) by alice\n", msg)
        self.assertIn("  In v1.2.1 but not in the new version (1):\n"
                      "  - RDKB-4: Hotfix D (rdkcentral/wan-manager#14) by alice\n", msg)
        self.assertIn("| WAN Manager | `v1.2.1` | `v1.3.0` | `releases/1.3.0-main` | "
                      "[2 new, 1 not included](https://github.com/rdkcentral/wan-manager/"
                      "compare/v1.2.1...v1.3.0) |", body)

    def test_branch_to_tag_uses_the_branch_head_as_base(self):
        # AUTOREV built the branch head, so going back to v1.3.0 drops Feature E.
        update_version_tags.run({"wan-manager": "releases/1.3.0-main"}, self.layer,
                                base_url=self.github.base_url)
        updates, msg, body = update_version_tags.run({"wan-manager": "v1.3.0"}, self.layer,
                                                     base_url=self.github.base_url)
        head = git("rev-parse", "--short=12", "releases/1.3.0-main",
                   cwd=Path(self.tmp.name) / "remote" / "rdkcentral" / "wan-manager.git")
        self.assertEqual(updates[0].base_ref, "releases/1.3.0-main")
        self.assertIn("  In releases/1.3.0-main but not in the new version (1):\n"
                      "  - RDKB-5: Feature E (rdkcentral/wan-manager#15) by alice\n", msg)
        self.assertIn(f"compare/{head}...v1.3.0", body)

    def test_nothing_is_written_when_any_component_fails(self):
        before = self.recipes["wan-manager"].read_text()
        with self.assertRaises(UpdateError):
            update_version_tags.run({"wan-manager": "v1.3.0", "vlan-manager": "v1.0.1"},
                                    self.layer, base_url=self.github.base_url)
        self.assertEqual(self.recipes["wan-manager"].read_text(), before)


if __name__ == "__main__":
    unittest.main()
