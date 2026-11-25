"""Day 8: the workspace as a git repository, so the harness sees changes.

The harness commits the seed when a run starts. After that, "what did the
model change?" is a question git can answer. Only the harness runs git:
the model's run_command allow-list does not include it.
Day 11: a new workspace can start from what an earlier one committed.
"""

import os
import re
import subprocess
from pathlib import Path

AUTHOR = ("user.name=harness", "user.email=harness@example.invalid")


def git(workspace: Path, *args: str, index: str = "") -> str:
    """Run git as the harness, on the workspace's own repository only.

    --git-dir names the repository, so git never climbs to a repository
    in a parent folder (your project). Your own git settings are ignored.
    """
    where = (f"--git-dir={workspace / '.git'}", f"--work-tree={workspace}")
    who = ("-c", AUTHOR[0], "-c", AUTHOR[1])
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
    if index:
        env["GIT_INDEX_FILE"] = index
    done = subprocess.run(
        ["git", *where, *who, *args],
        check=False,
        env=env,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise ValueError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def snapshot(workspace: Path, message: str = "seed") -> None:
    """Commit the workspace as it is, so that later changes can be seen."""
    if not (workspace / ".git").exists():
        git(workspace, "init", "-q", "-b", "main")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-q", "--allow-empty", "-m", message)


def clone(source: Path, target: Path) -> None:
    """Make `target` a workspace that holds what `source` has committed.

    Changes that were never committed in `source` stay behind. The new
    repository keeps the history and forgets where it came from.
    """
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
    done = subprocess.run(
        ["git", "clone", "-q", "--no-hardlinks", str(source), str(target)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise ValueError(f"git clone failed: {done.stderr.strip()}")
    git(target, "remote", "remove", "origin")


def history(workspace: Path) -> list[str]:
    """The message of every commit, oldest first."""
    return git(workspace, "log", "--reverse", "--format=%s").splitlines()


def changes(workspace: Path, *options: str) -> str:
    """`git diff` from the last commit to the files as they are now.

    New files count too. The comparison uses an index file of its own, so
    `git status` in the workspace still shows the changes as not staged.
    """
    home = git(workspace, "rev-parse", "--absolute-git-dir").strip()
    index = str(Path(home) / "harness-index")  # Day 20: a worktree's too
    git(workspace, "add", "-A", index=index)
    return git(
        workspace, "diff", "--cached", "--no-renames", *options, index=index
    )


def changed_lines(workspace: Path) -> dict[str, int]:
    """{path: lines added plus lines removed} since the last commit."""
    changed = {}
    for line in changes(workspace, "--numstat").splitlines():
        added, removed, path = line.split("\t")
        changed[path] = sum(int(n) for n in (added, removed) if n != "-")
    return changed


def lost_tests(workspace: Path) -> list[str]:
    """Test functions the last commit had and the workspace has not."""
    diff = changes(workspace)
    removed = set(re.findall(r"^-def (test_\w+)", diff, re.MULTILINE))
    added = set(re.findall(r"^\+def (test_\w+)", diff, re.MULTILINE))
    return sorted(removed - added)
