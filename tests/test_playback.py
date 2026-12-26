"""Fast checks of the mediamtx playback side: no mediamtx, no ffmpeg (both
stubbed). Needs the app's requirements; run from the repo root:
python -m unittest discover -s tests"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)  # main.py mounts ./static
os.environ.update({"PLAYBACK_URL": "http://playback.invalid:9996",
                   "TZ_OFFSET_HOURS": "-3", "MREC_NAME_TZ_OFFSET_HOURS": "0"})

import main  # noqa: E402


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc).timestamp()


def name(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d_%H-%M-%S-000000.mp4")


class Midnight(unittest.TestCase):
    """A segment from 23:55 to 00:05 local (02:55-03:05 UTC)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "frente"))
        self.t0 = utc(2026, 12, 14, 2, 55)
        for e in (self.t0, self.t0 + 600):
            with open(os.path.join(self.tmp.name, "frente", name(e)), "wb") as fh:
                fh.write(b"x" * 100)
        p1 = mock.patch.object(main, "MREC_DIR", self.tmp.name)
        p2 = mock.patch.object(main, "_playback_list",
                               return_value=[(self.t0, self.t0 + 1200)])
        p1.start(), p2.start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def test_split_across_days(self):
        days = main._mtx_days("frente")
        self.assertEqual(sorted(days), ["20261213", "20261214"])
        before = days["20261213"]["segments"]
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0]["wall"], 23 * 3600 + 55 * 60)
        self.assertEqual(before[0]["dur"], 300)
        self.assertTrue(before[0]["clip"])
        self.assertNotIn("start", before[0])

        after = days["20261214"]["segments"]
        self.assertEqual([(s["wall"], s["dur"], s.get("start"), s.get("clip")) for s in after],
                         [(0, 300, 300, None), (300, 600, None, None)])
        self.assertEqual(after[0]["url"], before[0]["url"])  # same file, played on
        # timeline starts at midnight now, and chains without overlap
        self.assertEqual(days["20261214"]["breaks"],
                         [{"cum": 0, "wall": 0, "dur": 300}, {"cum": 300, "wall": 300, "dur": 600}])
        # the file's size counts once, on the day it started
        self.assertEqual(days["20261213"]["size"], 100)
        self.assertEqual(days["20261214"]["size"], 100)

    def test_split_with_microseconds_ends(self):
        # A real segment that hung the split: its slice before midnight
        # rounded so the next one began ms before 00:00, at a rounded wall of
        # 86400.0 -- a zero-length part, looping until the OOM killer came.
        st = utc(2026, 12, 21, 2, 50, 43, 846561)
        for f in os.listdir(os.path.join(self.tmp.name, "frente")):
            os.remove(os.path.join(self.tmp.name, "frente", f))
        for e, us in ((st, 846561), (st + 599.957, 803561)):
            n = datetime.fromtimestamp(int(e), timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
            with open(os.path.join(self.tmp.name, "frente", f"{n}-{us:06d}.mp4"), "wb") as fh:
                fh.write(b"x")
        with mock.patch.object(main, "_playback_list", return_value=[(st, st + 1200)]):
            days = main._mtx_days("frente")
        before, after = days["20261220"]["segments"], days["20261221"]["segments"]
        self.assertEqual(len(before), 1)
        self.assertTrue(before[0]["clip"])
        self.assertEqual(after[0]["wall"], 0)
        self.assertAlmostEqual(before[0]["dur"] + after[0]["dur"], 599.957, delta=0.02)


class FakeProc:
    def __init__(self, *a, **k):
        self.stdin = mock.Mock()
        self.stdout = mock.Mock()
        self.stdout.read.side_effect = [b"a", b"b", b""]
        self.returncode = None
        self.killed = self.waited = False

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self):
        self.waited = True


class Download(unittest.TestCase):
    def test_ffmpeg_not_started_until_streamed(self):
        procs = []
        with mock.patch.object(main.subprocess, "Popen",
                               side_effect=lambda *a, **k: procs.append(FakeProc()) or procs[-1]), \
                mock.patch.object(main, "_safe_cam"), \
                mock.patch.object(main, "_playback_list",
                                  return_value=[(utc(2026, 12, 14, 12), utc(2026, 12, 14, 13))]):
            resp = main.download("frente", "20261214")
            self.assertEqual(procs, [])          # nothing running for a response not yet sent
            self.assertIn("attachment", resp.headers["content-disposition"])

    def test_closed_early_kills_ffmpeg(self):
        procs = []
        with mock.patch.object(main.subprocess, "Popen",
                               side_effect=lambda *a, **k: procs.append(FakeProc()) or procs[-1]):
            gen = main._ffmpeg_stream(["ffmpeg"], "list")
            self.assertEqual(procs, [])
            self.assertEqual(next(gen), b"a")
            gen.close()                          # the client went away
            self.assertTrue(procs[0].killed and procs[0].waited)

    def test_finished_is_reaped(self):
        with mock.patch.object(main.subprocess, "Popen", side_effect=FakeProc):
            gen = main._ffmpeg_stream(["ffmpeg"], "list")
            self.assertEqual(b"".join(gen), b"ab")


if __name__ == "__main__":
    unittest.main()
