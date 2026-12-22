"""The push model against real git, which says in a dry run what each push would update."""

import os
import subprocess

import pytest
from hypothesis import event, given
from hypothesis import strategies as st

from claude_guard.core.commands import listed
from claude_guard.core.facts import Facts
from claude_guard.core.invocation import invoke
from claude_guard.core.pushes import Update, updates
from claude_guard.core.syntax import read


class Repo:
    """A clone on branch master whose master and feat have both diverged from their remote."""

    def __init__(self, folder):
        self.folder = folder / "work"
        self.folder.mkdir()
        inherited = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        who = {
            f"GIT_{role}_{field}": value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))
        }
        config = dict.fromkeys(("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"), os.devnull)
        self.env = inherited | who | config | {"HOME": str(folder), "LC_ALL": "C"}
        remote = str(folder / "remote.git")
        for command in (
            ["init", "-q", "--bare", remote],
            ["init", "-q", "-b", "master"],
            ["remote", "add", "origin", remote],
            ["commit", "-q", "--allow-empty", "-m", "1"],
            ["branch", "feat"],
            ["push", "-q", "-u", "origin", "master", "feat"],
            ["commit", "-q", "--amend", "--allow-empty", "-m", "2"],
            ["branch", "-q", "-f", "feat", "master"],
        ):
            assert self.git(*command).returncode == 0, command

    def git(self, *words):
        return subprocess.run(
            ["git", *words], cwd=self.folder, env=self.env, capture_output=True, text=True
        )

    def dry_run(self, before, after):
        """What git would do: the flag it reports for each branch."""
        done = self.git(*before, "push", "--dry-run", "--porcelain", *after)
        lines = [line.split("\t") for line in done.stdout.splitlines() if line.count("\t") >= 2]
        return {
            refs.partition(":")[2].removeprefix("refs/heads/"): flag for flag, refs, *_ in lines
        }


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    return Repo(tmp_path_factory.mktemp("push"))


def modelled(words, current="master"):
    (command,) = listed(read(" ".join(["git", *words])))
    return set(updates(invoke(command), current))


GLOBAL = ["-C .", "--git-dir=.git", "--git-dir .git", "--no-pager", "-P", "-c user.name=x",
          "-c remote.origin.push=feat", "-c remote.origin.push=+HEAD:feat"]  # fmt: skip
OPTIONS = ["-f", "--force", "--forc", "--no-force", "-fv", "-vf", "-uf", "-fu", "-v", "-ox", "-o x",
           "-vo x", "--push-option=x", "--push-option x", "--atomic", "--no-verify", "--verbose",
           "--force-if-includes", "--thin", "--recurse-submodules=no", "--signed=no",
           "--no-signed", "--tags", "--repo=other", "--receive-pack=git-receive-pack"]  # fmt: skip
SOURCES = ["master", "feat", "HEAD", "@", "refs/heads/master", "refs/heads/feat", "heads/master"]
TARGETS = ["master", "feat", "new", "refs/heads/master", "refs/heads/new"]
sources = st.sampled_from(SOURCES)
refspecs = st.one_of(
    sources,
    st.builds("+{}".format, sources),
    st.builds("{}:{}".format, sources, st.sampled_from(TARGETS)),
    st.builds("+{}:{}".format, sources, st.sampled_from(TARGETS)),
    st.sampled_from([":master", ":feat", "+:feat"]),
)
options = st.lists(st.sampled_from(OPTIONS), max_size=2)


@given(
    st.lists(st.sampled_from(GLOBAL), max_size=2),
    options,
    st.lists(refspecs, max_size=2),
    options,
    st.sampled_from(["", "-- "]),
)
def test_the_model_agrees_with_git(repo, before, first, refs, last, dashes):
    after = (
        " ".join([*first, *last, dashes + "origin", *refs])
        if dashes
        else " ".join([*first, "origin", *refs, *last])
    )
    before = " ".join(before)
    real = repo.dry_run(before.split(), after.split())
    event("git accepts it" if real else "git refuses it")
    if not real:
        return
    model = modelled([before, "push", after])
    assert {update.branch for update in model} == set(real)
    for branch, flag in real.items():
        forced = any(update.force for update in model if update.branch == branch)
        if flag == "+":
            assert forced
        if flag == "!" and "--atomic" not in after:  # one rejection rejects them all
            assert not forced


@pytest.mark.parametrize("option", ["-d", "--delete", "-vd", "--dele"])
def test_a_delete_names_its_branches(repo, option):
    after = [option, "origin", "feat"]
    assert set(repo.dry_run([], after)) == {"feat"}
    assert modelled(["push", *after]) == {Update("feat", force=False)}


def test_a_dry_run_updates_nothing():
    for option in ("-n", "--dry-run", "-nf", "--dry"):
        assert modelled(["push", option, "origin", "+master"]) == set(), option


def test_a_push_of_everything_is_only_known_to_force():
    assert modelled(["push", "--all", "origin"]) == set()
    for option in ("--mirror", "--all -f", "-f --tags"):
        assert modelled(["push", option, "origin"]) == {Update(None, force=True)}, option


def test_a_setting_that_can_redirect_the_push_leaves_it_unknown():
    for setting in ("alias.x=y", "remote.origin.mirror=true", "push.default=matching", "$X",
                    "remote.origin.push=$X"):  # fmt: skip
        assert modelled(["-c", setting, "push", "-f", "origin", "master"]) == set(), setting


def test_an_unknown_refspec_is_forced_but_not_named():
    assert modelled(["push", "-f", "origin", "HEAD:$B"]) == {Update(None, force=True)}
    assert modelled(["push", "origin", "+$B"]) == {Update(None, force=True)}
    assert modelled(["push", "origin", "HEAD:$B"]) == {Update(None, force=False)}
    assert modelled(["push", "origin", '"$A:$B"']) == {Update(None, force=False)}


def test_an_unknown_source_still_names_the_branch():
    assert modelled(["push", "origin", '"$A:master"']) == {Update("master", force=False)}
    assert modelled(["push", "origin", '"+$A":refs/heads/new']) == {Update("new", force=True)}


def test_a_plain_push_updates_the_branch_the_repository_names(repo, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    here = Facts(home=str(repo.folder), cwd=str(repo.folder))
    assert here.push_branch(str(repo.folder)) == "master"
    assert here.push_branch(str(repo.folder.parent / "gone")) is None
    assert modelled(["push", "-f"], "feat") == {Update("feat", force=True)}
