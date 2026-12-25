"""Drift a change caused, for pull requests: ``glowfin drift --changed-since <ref>``.

A pull request should be held to the drift it introduces, not to everything already stale in the
repository. Detection still runs on all the documentation (verdicts are cached, so unchanged
statements cost nothing), and the report keeps the findings the change is responsible for:

* in a documentation file the change edited;
* pointing at code the change edited;
* a stale reference whose name (or file) the change removed: in one of its own commits, or in a
  merge, if a file it was in differs from the base (a merge of the base branch into the change
  also brings in what the base branch removed);
* a broken link whose target (a file, or the page whose heading went) the change touched.

``previous-release`` stands for the newest tag before ``HEAD`` (the release before the one at
``HEAD``, or the last one when ``HEAD`` isn't tagged): the drift a release brings.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from glowfin.drift.findings import DriftFinding


PREVIOUS_RELEASE = "previous-release"


class ChangeError(ValueError):
    """The ref can't be compared against (message is user-facing)."""


@dataclass(frozen=True)
class Change:
    files: frozenset[str]
    # Full shas on the first-parent history from the base (not included) to HEAD, which is where
    # drift.history looks for the commit that removed a name.
    commits: frozenset[str]
    merges: frozenset[str]

    def caused(self, finding: DriftFinding) -> bool:
        if finding.doc_file in self.files:
            return True
        if finding.code_file and finding.code_file in self.files:
            return True
        target = (finding.evidence or {}).get("target")
        if target and target in self.files:
            return True
        return finding.kind == "reference" and self._removed(finding)

    def _removed(self, finding: DriftFinding) -> bool:
        """Whether the change removed the name or path that a stale reference is about."""
        evidence = finding.evidence or {}
        if "before" not in evidence:  # a link or a glob: only its target counts
            return False
        commit = evidence.get("commit")  # None: removed in uncommitted changes
        if commit is None or commit in self.commits:
            return True
        if commit not in self.merges:
            return False
        if evidence.get("mention") == "path":  # has no lines from before: compare the path itself
            gone = re.sub(r"^(\.{1,2}/)+", "", finding.subject or "").strip("/")
            return any(f"/{gone}/" in f"/{file}/" for file in self.files)
        return any(file in self.files for file, _, _ in evidence["before"])


def changes_since(root: str | Path, ref: str) -> Change:
    """What changed between ``ref`` and the working tree (committed, staged, unstaged, new)."""

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            raise ChangeError(result.stderr.strip() or f"git {' '.join(args)} failed")
        return result.stdout

    if ref == PREVIOUS_RELEASE:
        try:
            ref = git("describe", "--tags", "--abbrev=0", "HEAD^").strip()
        except ChangeError:
            raise ChangeError(
                "No earlier release tag to compare with (fetch the tags: in GitHub Actions, "
                "actions/checkout with fetch-depth 0)."
            ) from None
    base = git("merge-base", ref, "HEAD").strip() or ref
    # Without rename detection a moved file is listed under both names, so a link to its old
    # name counts as touched.
    files = set(git("diff", "--name-only", "--no-renames", "-z", base).split("\0"))
    files |= set(git("ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    history = ("rev-list", "--first-parent", f"{base}..HEAD")
    return Change(
        frozenset(files - {""}),
        commits=frozenset(git(*history, "--no-merges").split()),
        merges=frozenset(git(*history, "--merges").split()),
    )
