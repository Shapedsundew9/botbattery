"""Tests for botbattery.version."""

import importlib.metadata
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from botbattery import version


class VersionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.write("a.py", b"one = 1\n")
        self.write("b.py", b"two = 2\n")
        self.before = self.hash()

    def write(self, name, content):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def hash(self):
        return version.version_of(self.folder).split("+")[1]

    def test_the_form(self):
        with mock.patch.object(importlib.metadata, "version", return_value="1.2"):
            self.assertRegex(version.version_of(self.folder), r"^1\.2\+[0-9a-f]{12}$")

    def test_the_package_itself(self):
        self.assertRegex(version.code_version(), r"\+[0-9a-f]{12}$")

    def test_a_change_of_one_byte(self):
        self.write("a.py", b"one = 2\n")
        self.assertNotEqual(self.hash(), self.before)

    def test_a_renamed_file(self):
        (self.folder / "a.py").rename(self.folder / "c.py")
        self.assertNotEqual(self.hash(), self.before)

    def test_text_moved_to_the_next_file(self):
        self.write("a.py", b"one = ")
        self.write("b.py", b"1\ntwo = 2\n")
        self.assertNotEqual(self.hash(), self.before)

    def test_a_new_file_in_a_subfolder(self):
        self.write("sub/c.py", b"")
        self.assertNotEqual(self.hash(), self.before)

    def test_compiled_and_text_files_do_not_count(self):
        self.write("__pycache__/a.cpython-312.pyc", b"x")
        self.write("__pycache__/c.py", b"x")
        self.write("a.pyc", b"x")
        self.write("notes.txt", b"x")
        self.assertEqual(self.hash(), self.before)

    def test_the_order_of_the_folder_does_not_count(self):
        walk = version.os.walk

        def reversed_walk(*args, **kwargs):
            return [(folder, dirs, names[::-1]) for folder, dirs, names in walk(*args, **kwargs)][::-1]

        self.write("sub/c.py", b"")
        first = self.hash()
        with mock.patch.object(version.os, "walk", reversed_walk):
            self.assertEqual(self.hash(), first)

    def test_not_installed(self):
        missing = importlib.metadata.PackageNotFoundError
        with mock.patch.object(importlib.metadata, "version", side_effect=missing):
            self.assertEqual(version.version_of(self.folder), f"unknown+{self.before}")

    def test_an_unreadable_file(self):
        (self.folder / "c.py").symlink_to(self.folder / "gone")
        self.assertEqual(self.hash(), "unreadable")

    def test_an_unreadable_folder(self):
        self.assertEqual(version.version_of(self.folder / "gone").split("+")[1], "unreadable")


if __name__ == "__main__":
    unittest.main()
