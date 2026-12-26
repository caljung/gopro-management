"""ffmpeg 로 만든 짧은 가짜 GoPro 영상으로 정리 스크립트를 시험한다.

실행: python -m unittest discover -s tests -v
"""
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "gopro_organize.py"
sys.path.insert(0, str(ROOT))
import gopro_organize as g  # noqa: E402


def snapshot(folder):
    """폴더 안 모든 파일의 내용과 수정시각."""
    return {str(p.relative_to(folder)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in folder.rglob("*") if p.is_file()}


def names(folder):
    return sorted(p.name for p in folder.rglob("*") if p.is_file())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg 필요")
class OrganizeTest(unittest.TestCase):
    def setUp(self):
        # 공백, 한글, 작은따옴표가 든 경로에서도 동작해야 한다
        self.tmp = Path(tempfile.mkdtemp(prefix="Cal's 여행 "))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src, self.dst = self.tmp / "원본", self.tmp / "출력"
        self.src.mkdir()

    def video(self, name, seconds=1, freq=440, size="160x90"):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error",
             "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={seconds}",
             "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
             "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
             "-metadata", "creation_time=2026-05-01T03:00:00Z", str(path)], check=True)
        return path

    def cli(self, *args):
        # 시험 환경에는 인텔 그래픽이 없으므로 따로 지정하지 않으면 cpu 로 압축한다
        return subprocess.run([sys.executable, str(SCRIPT), str(self.src), str(self.dst), "--encoder", "cpu", *args],
                              capture_output=True, text=True, encoding="utf-8",
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def call(self, *args):
        """같은 프로세스에서 실행 (중간에 끼어들어 중단시키기 위함)."""
        with mock.patch.object(sys, "argv", ["x", str(self.src), str(self.dst), "--run", *args]):
            g.main()

    def outputs(self, kind):
        return sorted(p for p in self.dst.rglob("*") if p.is_file() and p.parent.name == kind)

    def test_preview_writes_nothing(self):
        self.video("GX010001.MP4")
        before = snapshot(self.src)
        r = self.cli()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("미리보기", r.stdout)
        self.assertFalse(self.dst.exists())
        self.assertEqual(snapshot(self.src), before)

    def test_merges_chapters_in_order(self):
        self.video("GX020001.MP4", 2)
        self.video("GX010001.MP4", 1)
        self.video("GX030001.MP4", 1)
        before = snapshot(self.src)
        r = self.cli("--run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        merged, = self.outputs("02_합침")
        comp, = self.outputs("03_압축")
        self.assertAlmostEqual(g.duration(merged), 4, delta=0.3)
        self.assertAlmostEqual(g.duration(comp), 4, delta=0.3)
        codec = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                                "stream=codec_name", "-of", "default=nw=1:nk=1", str(comp)],
                               capture_output=True, text=True).stdout.strip()
        self.assertEqual(codec, "hevc")
        self.assertEqual(len(self.outputs("01_원본")), 3)
        self.assertEqual(snapshot(self.src), before)
        # 다시 실행해도 결과를 새로 만들지 않는다
        done = snapshot(self.dst)
        self.assertEqual(self.cli("--run").returncode, 0)
        self.assertEqual(snapshot(self.dst), done)

    def test_interrupted_copy_resumes(self):
        source = self.video("GX010001.MP4")

        def half_copy(src, out):
            Path(out).write_bytes(Path(src).read_bytes()[:1000])
            raise KeyboardInterrupt

        with mock.patch.object(g.shutil, "copy2", half_copy), self.assertRaises(KeyboardInterrupt):
            self.call("--no-compress")
        self.assertEqual(names(self.dst), [])
        self.call("--no-compress")
        copied, = self.outputs("01_원본")
        self.assertEqual(copied.read_bytes(), source.read_bytes())

    def test_interrupted_merge_resumes(self):
        self.video("GX010001.MP4")
        self.video("GX020001.MP4")

        def half_run(cmd):
            Path(cmd[-1]).write_bytes(b"half")
            raise KeyboardInterrupt

        with mock.patch.object(g, "run", half_run), self.assertRaises(KeyboardInterrupt):
            self.call("--no-compress")
        self.assertEqual(self.outputs("02_합침"), [])
        self.call("--no-compress")
        merged, = self.outputs("02_합침")
        self.assertAlmostEqual(g.duration(merged), 2, delta=0.3)

    def test_killed_during_compress_resumes(self):
        """정리할 틈 없이 강제 종료돼도 불완전한 파일이 완성본 이름을 갖지 않는다."""
        self.video("GX010001.MP4", 20, size="1280x720")
        kw = {} if os.name == "nt" else {"start_new_session": True}
        p = subprocess.Popen([sys.executable, str(SCRIPT), str(self.src), str(self.dst), "--run", "--encoder", "cpu"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **kw)
        deadline = time.time() + 60
        while not any(".part" in q.name for q in self.outputs("03_압축")):
            self.assertIsNone(p.poll(), "압축 전에 끝나 버림")
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        left = [q.name for q in self.outputs("03_압축")]
        self.assertTrue(left and all(".part" in n for n in left), left)
        r = self.cli("--run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        comp, = self.outputs("03_압축")
        self.assertNotIn(".part", comp.name)
        self.assertAlmostEqual(g.duration(comp), 20, delta=0.3)

    def test_name_conflict_across_runs(self):
        first = self.video("GX010001.MP4", 1, 440).read_bytes()
        self.assertEqual(self.cli("--run").returncode, 0)
        done = snapshot(self.dst)
        second = self.video("GX010001.MP4", 2, 880).read_bytes()
        for _ in range(2):  # 두 번째 반복에서는 _3 이 생기지 않아야 한다
            r = self.cli("--run")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("이름 충돌", r.stdout)
            self.assertEqual([p.name for p in self.outputs("01_원본")], ["GX010001.MP4", "GX010001_2.MP4"])
        self.assertEqual([p.read_bytes() for p in self.outputs("01_원본")], [first, second])
        self.assertEqual(len(self.outputs("03_압축")), 2)
        after = snapshot(self.dst)
        self.assertEqual({k: after[k] for k in done}, done)

    def test_same_names_in_two_folders_are_not_merged(self):
        for folder, sec in (("카드1", 1), ("카드2", 2)):
            self.video(f"{folder}/GX010001.MP4", sec)
            self.video(f"{folder}/GX020001.MP4", sec)
        self.assertIn("이름 충돌", self.cli().stdout)  # 미리보기에서도 알려 준다
        self.assertFalse(self.dst.exists())
        r = self.cli("--run", "--no-compress")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([round(g.duration(p)) for p in self.outputs("02_합침")], [2, 4])

    def test_same_content_with_other_mtime_is_not_a_conflict(self):
        path = self.video("GX010001.MP4")
        self.assertEqual(self.cli("--run", "--no-compress").returncode, 0)
        os.utime(path, (1, 1))
        self.assertNotIn("이름 충돌", self.cli("--run", "--no-compress").stdout)
        self.assertEqual(len(self.outputs("01_원본")), 1)

    def test_read_only_source(self):
        path = self.video("GX010001.MP4")
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        r = self.cli("--run", "--no-compress")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.outputs("01_원본")[0].stat().st_mode & 0o200)

    def test_single_chapter_is_not_copied_twice(self):
        self.video("GX010001.MP4")
        r = self.cli("--run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.outputs("02_합침"), [])
        self.assertAlmostEqual(g.duration(self.outputs("03_압축")[0]), 1, delta=0.3)

    def test_timezone_decides_date(self):
        self.video("GX010001.MP4")  # 2026-05-01 03:00 UTC
        self.assertIn("2026-05-01_050000_0001", self.cli("--tz", "+2").stdout)
        self.assertIn("2026-05-01_083000_0001", self.cli("--tz", "+5:30").stdout)
        self.assertIn("2026-04-30_233000_0001", self.cli("--tz=-3:30").stdout)
        self.assertNotEqual(self.cli("--tz", "서울").returncode, 0)

    def add_gps(self, path):
        """자막 트랙을 넣고 이름표를 바꿔 GoPro 의 gpmd 트랙처럼 보이게 한다."""
        srt, out = self.tmp / "gps.srt", self.tmp / "gps.mp4"
        srt.write_text("1\n00:00:00,000 --> 00:00:00,900\nGPS\n")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-i", str(srt), "-map", "0", "-map", "1", "-map_metadata", "0",
                        "-c", "copy", "-c:s", "mov_text", str(out)], check=True)
        path.write_bytes(out.read_bytes().replace(b"tx3g", b"gpmd").replace(b"sbtl", b"meta"))
        self.assertIsNotNone(g.gps_track(path))

    def test_keeps_gps_and_creation_time(self):
        for name in ("GX010001.MP4", "GX020001.MP4", "GX010002.MP4"):
            self.add_gps(self.video(name))
        r = self.cli("--run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        results = self.outputs("02_합침") + self.outputs("03_압축")
        self.assertEqual(len(results), 3)
        for p in results:
            self.assertIsNotNone(g.gps_track(p), p)
            self.assertEqual(g.creation_time(p, g.timezone.utc).isoformat(), "2026-05-01T03:00:00+00:00", p)

    def test_no_originals_makes_only_compressed(self):
        self.video("GX010001.MP4", 1)
        self.video("GX020001.MP4", 2)
        self.video("GX010002.MP4", 1)
        before = snapshot(self.src)
        for _ in range(2):  # 다시 실행하면 건너뛴다
            r = self.cli("--run", "--no-originals")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("ffmpeg", r.stdout)
        self.assertEqual(names(self.dst), ["2026-05-01_030000_0001_hevc.mp4", "2026-05-01_030000_0002_hevc.mp4"])
        self.assertAlmostEqual(g.duration(self.outputs("03_압축")[0]), 3, delta=0.3)
        self.assertEqual(snapshot(self.src), before)

    def test_stops_when_memory_is_low(self):
        self.video("GX010001.MP4", 20, size="1280x720")
        started, real = [], subprocess.Popen

        def popen(cmd, **kw):
            p = real(cmd, **kw)
            started.append(p)
            return p

        with mock.patch.object(g, "free_memory", lambda: 500 * 1024 ** 2), \
                mock.patch.object(g.subprocess, "Popen", popen), self.assertRaises(g.LowMemory):
            self.call("--encoder", "cpu", "--no-originals")
        self.assertIsNotNone(started[-1].returncode)
        self.assertEqual(names(self.dst), [])

    def test_free_memory_is_readable(self):
        free = g.free_memory()
        if os.name == "nt" or sys.platform == "linux":
            self.assertGreater(free, 0)

    def test_qsv_command(self):
        """그래픽 칩 없이도 확인할 수 있도록 넘기는 옵션만 본다."""
        a = mock.Mock(encoder="qsv", height=None, bitrate=40)
        text = " ".join(g.compress_args(a))
        for part in ("min(2160,ih)", "format=p010le", "-c:v hevc_qsv", "-b:v 40M", "-maxrate 60M",
                     "-bufsize 80M", "-c:a copy"):
            self.assertIn(part, text)

    def test_qsv_unavailable_stops_before_work(self):
        self.video("GX010001.MP4")
        with mock.patch.object(g.subprocess, "run", return_value=mock.Mock(returncode=1)), \
                self.assertRaises(SystemExit) as e:
            self.call()
        self.assertIn("--encoder cpu", str(e.exception))
        self.assertFalse(self.dst.exists())

    def test_existing_broken_output_is_reported_not_overwritten(self):
        self.video("GX010001.MP4")
        self.video("GX020001.MP4")
        self.assertEqual(self.cli("--run", "--no-compress").returncode, 0)
        merged, = self.outputs("02_합침")
        merged.write_bytes(b"broken")
        r = self.cli("--run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("불완전", r.stderr)
        self.assertEqual(merged.read_bytes(), b"broken")
        self.assertEqual(self.outputs("03_압축"), [])

    def test_broken_source_does_not_stop_the_rest(self):
        (self.src / "GX010001.MP4").write_bytes(b"\0" * 5000)
        self.video("GX010002.MP4")
        r = self.cli("--run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("GX0001", r.stderr)
        self.assertEqual(len(self.outputs("03_압축")), 1)

    def test_output_inside_source_is_refused(self):
        self.video("GX010001.MP4")
        self.dst = self.src / "정리"
        self.assertNotEqual(self.cli("--run").returncode, 0)
        self.assertFalse(self.dst.exists())


if __name__ == "__main__":
    unittest.main()
