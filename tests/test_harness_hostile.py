"""Tests for tools.harness.hostile."""

import os
import signal
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.harness import hostile
from tools.harness.hostile import Limits, copy_files


def stop_test(signum, frame):
    raise AssertionError("the test took too long")


class CopyFilesTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, stop_test))
        self.addCleanup(signal.alarm, 0)
        signal.alarm(20)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.top = self.root / "top"
        self.dest = self.root / "dest"
        self.outside = self.root / "outside"
        self.top.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.log").write_text("outside")

    def write(self, name, content="x"):
        path = self.top / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def copy(self, parts=(), limits=Limits(), secrets=()):
        return copy_files(self.top, parts, self.dest, ".log", secrets, limits)

    def copied_files(self):
        return sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*") if p.is_file())

    def test_copies_matching_files_below_parts(self):
        self.write("p/q/one.log", "1")
        self.write("p/q/sub/two.log", "2")
        self.write("p/q/no.txt")
        report = self.copy(("p", "q"))
        self.assertEqual(self.copied_files(), ["one.log", "sub/two.log"])
        self.assertEqual(report.copied, ["one.log", "sub/two.log"])
        self.assertEqual(report.skipped, [])
        self.assertEqual((self.dest / "sub" / "two.log").read_text(), "2")

    def test_links_and_special_files_are_skipped_and_named(self):
        (self.top / "file.log").symlink_to(self.outside / "secret.log")
        (self.top / "folder").symlink_to(self.outside)
        os.mkfifo(self.top / "pipe.log")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.top / "sock.log"))
            report = self.copy()
        self.assertEqual(self.copied_files(), [])
        self.assertEqual([line.split(":")[0] for line in report.skipped],
                         ["file.log", "folder", "pipe.log", "sock.log"])

    def test_link_as_top_or_part_is_not_followed(self):
        (self.top / "p").symlink_to(self.outside)
        for report in (self.copy(("p",)), self.copy(("missing",)),
                       copy_files(self.top / "p", (), self.dest, ".log", ())):
            self.assertIn("start folder", report.skipped[0])
        self.assertEqual(self.copied_files(), [])

    def test_parts_must_be_plain(self):
        for part in ("..", "a/b", ""):
            with self.assertRaises(ValueError):
                self.copy((part,))

    def copy_while_swapping(self, name, replace):
        """Copy, and let ``replace`` change ``name`` between the look at it and the open."""
        real = os.open

        def swapping(path, *args, **kwargs):
            if path == name:
                replace(self.top / name)
            return real(path, *args, **kwargs)

        signal.alarm(3)  # an open that waits for a writer of a pipe fails the test
        with mock.patch("os.open", swapping):
            return self.copy()

    def test_file_that_becomes_a_pipe_does_not_block(self):
        self.write("a.log")

        def pipe(path):
            path.unlink()
            os.mkfifo(path)

        report = self.copy_while_swapping("a.log", pipe)
        self.assertEqual(report.skipped, ["a.log: link or special file"])

    def test_file_that_becomes_a_link_is_not_followed(self):
        self.write("a.log")

        def link(path):
            path.unlink()
            path.symlink_to(self.outside / "secret.log")

        report = self.copy_while_swapping("a.log", link)
        self.assertEqual(self.copied_files(), [])
        self.assertIn("cannot be read", report.skipped[0])

    def test_folder_that_becomes_a_link_is_not_followed(self):
        (self.top / "d").mkdir()

        def link(path):
            path.rmdir()
            path.symlink_to(self.outside)

        report = self.copy_while_swapping("d", link)
        self.assertEqual(self.copied_files(), [])
        self.assertIn("cannot be read", report.skipped[0])

    def test_hard_links(self):
        os.link(self.outside / "secret.log", self.top / "hard.log")
        report = self.copy()
        self.assertIn("hard link", report.skipped[0])
        self.assertEqual(self.copied_files(), [])

    def test_limits(self):
        self.write("a.log", "1234")
        self.write("b.log", "123456")
        self.write("c.log", "1234")
        self.write("d/e/f.log", "1")
        cases = (
            (Limits(file_bytes=5), "b.log: file too large", ["a.log", "c.log", "d/e/f.log"]),
            (Limits(total_bytes=9), "b.log: over the total", ["a.log", "c.log", "d/e/f.log"]),
            (Limits(files=1), "b.log: too many files", ["a.log"]),
            (Limits(depth=1), "d/e: too deep", ["a.log", "b.log", "c.log"]),
        )
        for limits, reason, names in cases:
            with self.subTest(limits=limits):
                self.dest = Path(tempfile.mkdtemp(dir=self.root))
                report = self.copy(limits=limits)
                self.assertTrue(any(line.startswith(reason) for line in report.skipped))
                self.assertEqual(self.copied_files(), names)

    def test_entry_and_report_bounds(self):
        for number in range(5):
            (self.top / f"l{number}").symlink_to("x")
        with mock.patch.object(hostile, "MAX_ENTRIES", 3):
            self.assertIn("too many entries", self.copy().skipped[-1])
        with mock.patch.object(hostile, "MAX_NAMED_SKIPS", 2):
            self.assertEqual(self.copy().skipped[2:], ["...: more was skipped"])

    def test_secrets_are_replaced_in_content_and_names(self):
        (self.top / "a.log").write_bytes(b"\xff tok-123 \x00")
        self.write("tok-123.log")
        (self.top / "tok-123-link").symlink_to("x")
        report = self.copy(secrets=["tok-123"])
        self.assertEqual((self.dest / "a.log").read_bytes(), b"\xff [redacted] \x00")
        for text in (*self.copied_files(), *report.copied, *report.skipped):
            self.assertNotIn("tok-123", text)
        self.assertEqual(len(self.copied_files()), 2)

    def test_odd_names_get_safe_names(self):
        for name in (".hidden.log", "a b\n.log", os.fsdecode(b"\xff.log"), "x" * 200 + ".log"):
            self.write(name, "o")
        self.write("dir with space/in.log")
        report = self.copy()
        self.assertEqual(len(report.copied), 5)
        for name in self.copied_files():
            self.assertRegex(name, r"^(name-[0-9a-f]{16}/)?(name-[0-9a-f]{16}|in)(\.log)?$")

    def test_safe_name_does_not_overwrite_a_plain_one(self):
        self.write("a b.log", "odd")
        self.copy()
        taken = self.copied_files()[0]
        self.write(taken, "plain")
        self.dest = self.root / "again"
        self.copy()
        self.assertEqual(sorted((self.dest / n).read_text() for n in self.copied_files()),
                         ["odd", "plain"])

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_things_are_reported(self):
        self.write("locked/a.log")
        self.write("b.log")
        for name in ("locked", "b.log"):
            (self.top / name).chmod(0)
        self.addCleanup((self.top / "locked").chmod, 0o755)
        self.assertEqual(len(self.copy().skipped), 2)

    def test_unwritable_destination_raises(self):
        self.write("sub/a.log")
        self.dest.write_text("a file")
        with self.assertRaises(OSError):
            self.copy()
        self.dest.unlink()
        self.dest.mkdir()
        (self.dest / "sub").write_text("a file")
        with self.assertRaises(OSError):
            self.copy()


if __name__ == "__main__":
    unittest.main()
