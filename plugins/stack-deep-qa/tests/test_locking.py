"""`locking`: the lock file is a plain file that the lock itself made, never a link or a folder planted in its place (extra round, item 3)."""
from __future__ import annotations

import os

from helpers import *  # noqa: F401,F403
import locking


class PlantedLockFiles(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"victim.txt": "keep me\n"})
        self.victim = self.root / "victim.txt"

    def test_a_link_in_place_of_the_lock_file_is_refused_and_the_target_is_untouched(self):
        path = self.root / "data.json"
        os.symlink(str(self.victim), str(self.root / "data.json.lock"))
        with self.assertRaises(locking.LockTimeout) as caught:
            with locking.locked(path, timeout_s=0.2):
                self.fail("the lock must not be taken through a link")
        self.assertIsInstance(caught.exception, locking.LockUnsafe)
        self.assertEqual(self.victim.read_text(), "keep me\n")

    def test_a_dangling_link_creates_nothing_and_a_folder_is_refused(self):
        path = self.root / "data.json"
        ghost = self.root / "ghost.txt"
        os.symlink(str(ghost), str(self.root / "data.json.lock"))
        with self.assertRaises(locking.LockUnsafe):
            with locking.locked(path, timeout_s=0.2):
                pass
        self.assertFalse(ghost.exists())
        other = self.root / "other.json"
        (self.root / "other.json.lock").mkdir()
        with self.assertRaises(locking.LockUnsafe):
            with locking.locked(other, timeout_s=0.2):
                pass

    def test_try_hold_refuses_the_same_three_and_still_locks_a_plain_file(self):
        link = self.root / "egress.lock"
        os.symlink(str(self.victim), str(link))
        with self.assertRaises(locking.LockUnsafe):
            locking.try_hold(link)
        self.assertEqual(self.victim.read_text(), "keep me\n")
        link.unlink()
        os.symlink(str(self.root / "ghost.txt"), str(link))
        with self.assertRaises(locking.LockUnsafe):
            locking.try_hold(link)
        self.assertFalse((self.root / "ghost.txt").exists())
        link.unlink()
        link.mkdir()
        with self.assertRaises(locking.LockUnsafe):
            locking.try_hold(link)
        link.rmdir()
        fd = locking.try_hold(link)
        self.assertIsNotNone(fd)
        self.assertIsNone(locking.try_hold(link))
        locking.release(fd)

    def test_the_ledger_and_the_rate_limit_buckets_stop_on_a_planted_lock_file(self):
        import ledger
        path = self.root / "ledger.jsonl"
        os.symlink(str(self.victim), str(self.root / "ledger.jsonl.lock"))
        with self.assertRaises(locking.LockUnsafe):
            ledger.append(path, "note", {"detail": "x"})
        self.assertEqual(self.victim.read_text(), "keep me\n")
        self.assertFalse(path.exists() and path.stat().st_size)
        folder = self.root / "buckets"
        folder.mkdir()
        os.symlink(str(self.victim), str(folder / "r.json.lock"))
        with self.assertRaises(locking.LockUnsafe):
            with locking.locked(folder / "r.json", timeout_s=0.2):
                pass
        self.assertEqual(self.victim.read_text(), "keep me\n")

    def test_an_ordinary_lock_still_works(self):
        path = self.root / "data.json"
        with locking.locked(path, timeout_s=1.0):
            with self.assertRaises(locking.LockTimeout):
                with locking.locked(path, timeout_s=0.05):
                    pass
        with locking.locked(path, timeout_s=1.0):
            pass


if __name__ == "__main__":
    unittest.main()
