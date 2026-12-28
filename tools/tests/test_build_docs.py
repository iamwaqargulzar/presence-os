import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_docs

SECRET = "TOP-SECRET-VALUE"  # noqa: S105 - a marker, not a credential
EXPORT = "docs/COMPLETE_CONTEXT_EXPORT.md"


class BuildDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "repo")
        self.root.mkdir()
        self.git("init", "-q")
        self.write(".gitignore", ".env\nreports/\ntmp/\n")
        self.write(".env", SECRET)
        self.write("README.md", "# Readme\n\n[guide](docs/guide.md)\n")
        self.write("docs/guide.md", "# Guide\n\nGuide text. [back](../README.md)\n")
        self.git("add", ".")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.root), *args], check=True)

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def build(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            build_docs.main(self.root)
        return out.getvalue()

    def assert_symlink_rejected(self, rel: str) -> None:
        with self.assertRaises(SystemExit) as caught:
            self.build()
        self.assertIn("symlinks are not allowed", str(caught.exception.code))
        self.assertIn(rel, str(caught.exception.code))
        self.assertFalse((self.root / EXPORT).exists())  # stopped before anything was written

    def test_tracked_and_new_files_are_built(self) -> None:
        self.write("docs/new.md", "# New\n\nNot added yet.\n")
        self.assertIn("links: ok", self.build())
        export = (self.root / EXPORT).read_text()
        for text in ("Guide text.", "Not added yet.", "# FILE: `README.md`"):
            self.assertIn(text, export)
        self.assertIn("(../docs/new.md) — New", (self.root / "docs/INDEX.md").read_text())

    def test_ignored_files_are_left_out(self) -> None:
        self.write("reports/leak.md", SECRET)
        self.write("tmp/secret.md", SECRET)
        self.assertIn("links: ok", self.build())
        for name in build_docs.GENERATED:
            text = (self.root / name).read_text()
            self.assertNotIn(SECRET, text)
            self.assertNotIn("leak.md", text)

    def test_ignored_file_named_as_a_master_source_is_left_out(self) -> None:
        self.write("tmp/secret.md", SECRET)
        self.write("docs/MASTER_SPEC.md", "<!-- Source: docs/guide.md -->\n<!-- Source: tmp/secret.md -->\n")
        self.build()
        master = (self.root / "docs/MASTER_SPEC.md").read_text()
        self.assertIn("Guide text.", master)
        self.assertNotIn(SECRET, master)

    def test_symlink_to_env_is_rejected(self) -> None:
        (self.root / "docs/notes.md").symlink_to("../.env")
        with self.subTest("untracked"):
            self.assert_symlink_rejected("docs/notes.md")
        self.git("add", "docs/notes.md")
        with self.subTest("tracked"):
            self.assert_symlink_rejected("docs/notes.md")

    def test_symlinks_inside_the_repository_and_dangling_ones_are_rejected(self) -> None:
        for target in ("guide.md", "missing.md"):
            with self.subTest(target=target):
                link = self.root / "docs/link.md"
                link.symlink_to(target)
                self.assert_symlink_rejected("docs/link.md")
                link.unlink()

    def test_tracked_file_below_a_symlinked_directory_is_rejected(self) -> None:
        outside = self.root.parent / "outside"
        (self.root / "docs").rename(outside)
        (outside / "guide.md").write_text(SECRET)
        (self.root / "docs").symlink_to(outside)
        with self.assertRaises(SystemExit) as caught:
            self.build()
        self.assertIn("docs/guide.md", str(caught.exception.code))

    def test_deleted_tracked_file_is_skipped(self) -> None:
        self.write("docs/old.md", "# Old\n")
        self.git("add", ".")
        (self.root / "docs/old.md").unlink()
        self.assertIn("links: ok", self.build())

    def test_broken_link_fails(self) -> None:
        self.write("docs/bad.md", "[x](nowhere.md)\n")
        with self.assertRaises(SystemExit) as caught:
            self.build()
        self.assertEqual(caught.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
