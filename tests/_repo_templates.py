"""Build a set of git repositories once per process and hand out copies.

Before: a test file builds the same small repositories again for every case.
During: build them once under the session root and copy them for each case.
After: every case owns its repositories, and a changed template fails loudly.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path


def tree_manifest(root: Path) -> dict[str, str]:
    """Before: ``root`` holds a finished template.
    During: hash every file by content and mark every folder as such.
    After: return the relative paths, so nothing can change without showing.
    """
    return {
        path.relative_to(root).as_posix(): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        )
        for path in root.rglob("*")
    }


class RepoTemplates:
    """Before: a test file knows how to build its repositories in a folder.
    During: keep one built template and its manifest for every key.
    After: copies are independent; never run git inside a template.
    """

    def __init__(self, prefix: str) -> None:
        """Before: ``prefix`` names the test file that owns these templates.
        During: start with no template built.
        After: the first copy of each key builds it.
        """
        self.prefix = prefix
        self.built: dict[str, tuple[Path, dict[str, str]]] = {}

    def copy(self, key: str, build: Callable[[Path], object], dest: Path) -> Path:
        """Before: ``dest`` does not hold any of the repositories yet.
        During: build the key once, check the template and copy its folders.
        After: return the template root, whose path the caller may have to replace.
        """
        if key not in self.built:
            from tests.conftest import SESSION_RUNTIME_ROOT

            factory = SESSION_RUNTIME_ROOT / "factory"
            factory.mkdir(parents=True, exist_ok=True)
            root = Path(tempfile.mkdtemp(prefix=self.prefix, dir=factory))
            build(root)
            # Stored only now: a failed build must fail again, not be reused.
            self.built[key] = (root, tree_manifest(root))
        root, manifest = self.built[key]
        current = tree_manifest(root)
        changed = sorted(
            path
            for path in manifest.keys() | current.keys()
            if manifest.get(path) != current.get(path)
        )
        if changed:
            raise AssertionError(f"template {key} changed: {changed}")
        for child in root.iterdir():
            shutil.copytree(child, dest / child.name)
        return root
