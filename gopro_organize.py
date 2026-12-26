#!/usr/bin/env python3
"""GoPro 영상 정리 스크립트: 날짜별 분류 -> 챕터 합치기 -> 압축.

사용법:
  python gopro_organize.py <원본폴더> <출력폴더>             # 미리보기(아무것도 안 함)
  python gopro_organize.py <원본폴더> <출력폴더> --run       # 실제 실행
  python gopro_organize.py <원본폴더> <출력폴더> --run --no-originals   # 압축본만 만들기
  python gopro_organize.py <원본폴더> <출력폴더> --run --tz +2   # 촬영지 시간대(UTC+2)로 날짜 분류

필요: Python 3, ffmpeg (ffprobe 포함) 이 PATH 에 설치되어 있어야 함.
원본 폴더는 읽기만 하고 절대 수정/삭제하지 않습니다.

중단해도 안전합니다. 작업 중인 파일은 이름에 .part 가 붙고, 끝까지 성공해야
최종 이름이 됩니다. 같은 명령을 다시 실행하면 남은 작업부터 이어집니다.

결과 구조:
  <출력폴더>/YYYY-MM-DD/01_원본/   카메라 파일 그대로 복사
  <출력폴더>/YYYY-MM-DD/02_합침/   챕터를 이은 파일 (재인코딩 없음, 챕터가 2개 이상일 때만)
  <출력폴더>/YYYY-MM-DD/03_압축/   HEVC 재압축본
"""
import argparse
import ctypes
import filecmp
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# HERO11: GX + 챕터 2자리 + 파일번호 4자리 (예: GX010123.MP4, GX020123.MP4)
PATTERN = re.compile(r"^G[XH](\d{2})(\d{4})\.MP4$", re.IGNORECASE)


MIN_FREE_MEMORY = 1024 ** 3  # 남은 메모리가 이보다 적으면 압축을 멈춘다 (1GB)


def need(tool):
    if shutil.which(tool) is None:
        sys.exit(f"[오류] {tool} 을(를) 찾을 수 없습니다. ffmpeg 를 설치하세요.")


def parse_tz(text):
    """'+2', '+5:30', '-3' 같은 UTC 와의 시차를 읽는다."""
    m = re.fullmatch(r"([+-]?)(\d{1,2})(?::([0-5]\d))?", text)
    if not m or int(m.group(2)) > 14:
        raise argparse.ArgumentTypeError(f"시차는 +2, +5:30, -3 처럼 쓰세요: {text}")
    offset = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
    return timezone(-offset if m.group(1) == "-" else offset)


def creation_time(path, tz=None):
    """촬영 시각. ffprobe 의 creation_time(UTC), 없으면 파일 수정시각. tz 가 없으면 컴퓨터의 시간대."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=True).stdout.strip()
        if out:
            return datetime.fromisoformat(out.replace("Z", "+00:00")).astimezone(tz)
    except Exception:
        pass
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).astimezone(tz)


class LowMemory(Exception):
    """메모리가 부족해 컴퓨터가 멈추기 전에 작업을 그만둔다."""


def free_memory():
    """지금 쓸 수 있는 실제 메모리(바이트). 알 수 없으면 None."""
    if os.name == "nt":
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (n, ctypes.c_uint64) for n in ("total", "avail", "total_page", "avail_page",
                                               "total_virtual", "avail_virtual", "avail_extended")]
        st = Status()
        st.length = ctypes.sizeof(st)
        return st.avail if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) else None
    try:
        m = re.search(r"MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text())
        return int(m.group(1)) * 1024 if m else None
    except OSError:
        return None


def run(cmd):
    print("  $", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    p = subprocess.Popen(cmd)
    try:
        while True:
            try:
                code = p.wait(timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                free = free_memory()
                if free is not None and free < MIN_FREE_MEMORY:
                    raise LowMemory
    except BaseException:  # Ctrl+C 포함: ffmpeg 를 남겨 두지 않는다
        p.kill()
        p.wait()
        raise
    if code:
        raise subprocess.CalledProcessError(code, cmd[0])


def duration(path):
    """영상 길이(초). 읽을 수 없는 파일이면 None."""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip()) if r.returncode == 0 else None
    except ValueError:
        return None


def is_complete(path, expected):
    """길이가 예상과 맞는지 확인. 이어 붙일 때 생기는 작은 오차는 허용."""
    d = duration(path)
    return d is not None and abs(d - expected) <= 1.0


def part_path(out):
    """작업 중에 쓰는 임시 이름. ffmpeg 가 형식을 알 수 있게 확장자는 유지."""
    return out.with_name(f"{out.stem}.part{out.suffix}")


def write_safely(out, make, expected=None):
    """make(임시경로)가 성공하고 길이도 맞을 때만 최종 이름으로 바꾼다."""
    tmp = part_path(out)
    try:
        if tmp.exists():  # 이전에 강제 종료되어 남은 임시 파일
            tmp.chmod(0o644)
            tmp.unlink()
        make(tmp)
        tmp.chmod(0o644)  # 원본의 읽기 전용 속성이 따라오면 아래 작업이 막힌다
        if expected is not None and not is_complete(tmp, expected):
            raise GroupError(f"결과 영상의 길이가 원본과 다릅니다: {out.name}")
        # 정전 등에 대비해 내용을 디스크에 기록한 뒤 이름을 바꾼다
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(tmp, out)
    except BaseException:  # Ctrl+C 포함
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass  # 못 지워도 다음 실행 때 덮어쓴다
        raise


class GroupError(Exception):
    """이 촬영분만 건너뛰고 나머지는 계속할 수 있는 오류."""


def same_content(a, b):
    """같은 파일인지 확인. 크기와 수정시각이 같으면 같은 파일로 보고, 시각만 다르면 내용을 비교."""
    sa, sb = a.stat(), b.stat()
    if sa.st_size != sb.st_size:
        return False
    if abs(sa.st_mtime - sb.st_mtime) <= 2:  # exFAT 의 시각 오차 허용
        return True
    return filecmp.cmp(a, b, shallow=False)


def split_groups(found):
    """파일번호별로 챕터를 묶는다. 같은 챕터가 여러 개면 다른 촬영분이므로 폴더별로 나눈다."""
    groups = []
    for key, chapters in sorted(found.items()):
        if len({n for n, _ in chapters}) == len(chapters):
            groups.append((key, sorted(chapters)))
            continue
        by_dir = defaultdict(list)
        for n, p in chapters:
            by_dir[p.parent].append((n, p))
        groups += [(key, sorted(c)) for _, c in sorted(by_dir.items())]
    return groups


def pick_targets(files, d_orig, planned):
    """복사할 위치를 정한다. 내용이 다른 같은 이름의 파일이 있으면 촬영분 전체에 _2, _3... 을 붙인다.

    planned 는 이번 실행에서 이미 배정한 위치 (미리보기에서도 충돌을 알 수 있게 함).
    """
    k = 1
    while True:
        suffix = "" if k == 1 else f"_{k}"
        targets = [d_orig / f"{f.stem}{suffix}{f.suffix}" for f in files]
        for f, t in zip(files, targets):
            current = t if t.exists() else planned.get(t)
            if current is not None and not same_content(f, current):
                break
        else:
            planned.update(zip(targets, files))
            return suffix, targets
        k += 1


def gps_track(path):
    """GoPro 의 GPS·센서 트랙(gpmd) 번호. 없으면 None."""
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=index,codec_tag_string",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout
    for line in out.splitlines():
        index, _, tag = line.strip().partition(",")
        if tag.startswith("gpmd"):
            return int(index)
    return None


def encode(files, out, expected, codec_args):
    """files 를 순서대로 이어 out 으로 만든다. 촬영 시각과 GPS 트랙도 옮긴다."""
    lst = out.with_name(f"{out.stem}.part.txt")
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-stats", "-threads", "2"]
    try:
        if len(files) == 1:
            cmd += ["-i", str(files[0]), "-map_metadata", "0"]
        else:
            # concat 목록에서는 경로 안의 작은따옴표를 따옴표 밖에서 따로 이스케이프해야 한다
            lst.write_text("".join("file '{}'\n".format(f.resolve().as_posix().replace("'", "'\\''"))
                                   for f in files), encoding="utf-8")
            # concat 은 촬영 시각을 넘겨주지 않으므로 첫 챕터를 한 번 더 열어 가져온다
            cmd += ["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(files[0]), "-map_metadata", "1"]
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
        gps = gps_track(files[0])
        if gps is not None:
            cmd += ["-map", f"0:{gps}", "-copy_unknown", "-c:d", "copy"]
        write_safely(out, lambda tmp: run(cmd + codec_args + [str(tmp)]), expected)
    finally:
        lst.unlink(missing_ok=True)


def compress_args(a):
    """압축 방식별 ffmpeg 옵션."""
    height = a.height if a.height is not None else (2160 if a.encoder == "qsv" else 0)
    filters = [f"scale=-2:'min({height},ih)'"] if height else []
    if a.encoder == "qsv":
        # 메모리 8GB PC(UHD 630)에서 시험해 안전했던 설정. 화질 고정 방식은 원본보다 커지는
        # 영상이 있어 비트율로 정한다
        filters.append("format=p010le")
        codec = ["-c:v", "hevc_qsv", "-low_power", "0", "-async_depth", "1", "-b:v", f"{a.bitrate:g}M",
                 "-maxrate", f"{a.bitrate * 1.5:g}M", "-bufsize", f"{a.bitrate * 2:g}M"]
    else:
        codec = ["-c:v", "libx265", "-crf", str(a.crf), "-preset", "medium"]
    return (["-vf", ",".join(filters)] if filters else []) + codec + ["-tag:v", "hvc1", "-c:a", "copy"]


def check_qsv():
    """그래픽 칩 압축을 쓸 수 있는지 아주 작은 영상으로 먼저 확인한다."""
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:d=0.2",
                        "-vf", "format=p010le", "-c:v", "hevc_qsv", "-low_power", "0", "-f", "null", "-"],
                       capture_output=True)
    if r.returncode:
        sys.exit("[오류] 이 컴퓨터에서는 인텔 그래픽 압축(hevc_qsv)을 쓸 수 없습니다.\n"
                 "--encoder cpu 로 바꾸거나(느리고 메모리를 많이 씁니다) --no-compress 를 쓰세요.")


def process(files, targets, merged, comp, a):
    """촬영분 하나를 복사, 합치기, 압축한다."""
    # 1) 원본 복사 (이미 있는 것은 pick_targets 에서 같은 파일임을 확인했음)
    if a.no_originals:
        targets = files  # 원본에서 바로 압축본만 만든다
    else:
        targets[0].parent.mkdir(parents=True, exist_ok=True)
        for f, t in zip(files, targets):
            if not t.exists():
                write_safely(t, lambda tmp: shutil.copy2(f, tmp))

    lengths = [duration(t) for t in targets]
    if None in lengths:
        raise GroupError(f"영상을 읽을 수 없습니다 (손상 가능성): {files[lengths.index(None)]}")
    expected = sum(lengths)

    # 2) 합치기, 3) 압축. 이미 있는 결과도 길이를 확인하고, 다르면 덮어쓰지 않고 알린다
    steps = []
    if len(targets) > 1 and not a.no_originals:  # 챕터가 1개면 똑같은 사본을 또 만들지 않는다
        steps.append((merged, lambda: encode(targets, merged, expected, ["-c", "copy"])))
    if not a.no_compress:
        steps.append((comp, lambda: encode(targets, comp, expected, compress_args(a))))
    for out, make in steps:
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            make()
            print(f"   {out.parent.name}: {sum(t.stat().st_size for t in targets)/1e9:.2f} GB"
                  f" -> {out.stat().st_size/1e9:.2f} GB")
        elif not is_complete(out, expected):
            raise GroupError(f"기존 결과가 불완전하거나 원본과 길이가 다릅니다. "
                             f"확인 후 지우고 다시 실행하세요: {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    ap.add_argument("--run", action="store_true", help="실제로 실행 (없으면 미리보기)")
    ap.add_argument("--crf", type=int, default=24, help="cpu 방식의 화질 (낮을수록 고화질/큰 용량, 기본 24)")
    ap.add_argument("--height", type=int, default=None,
                    help="세로 해상도 제한. 기본: qsv 는 2160(4K), cpu 는 원본 유지")
    ap.add_argument("--encoder", choices=("qsv", "cpu"), default="qsv",
                    help="qsv: 인텔 그래픽 (기본), cpu: libx265 (느리고 메모리를 많이 씀)")
    ap.add_argument("--bitrate", type=float, default=40, help="qsv 방식의 비트율 Mbps (기본 40)")
    ap.add_argument("--no-originals", action="store_true", help="01_원본, 02_합침 없이 압축본만 만들기")
    ap.add_argument("--no-compress", action="store_true", help="합치기까지만 하고 압축은 생략")
    ap.add_argument("--tz", type=parse_tz, metavar="시차",
                    help="촬영지 시간대 (예: +2, +5:30). 음수는 --tz=-3 처럼. 기본: 컴퓨터의 시간대")
    a = ap.parse_args()

    if a.no_originals and a.no_compress:
        ap.error("--no-originals 와 --no-compress 는 함께 쓸 수 없습니다.")
    if a.bitrate <= 0:
        ap.error("--bitrate 는 0보다 커야 합니다.")
    need("ffmpeg"); need("ffprobe")
    if not a.src.is_dir():
        sys.exit(f"[오류] 원본 폴더가 없습니다: {a.src}")

    src, dst = a.src.resolve(), a.dst.resolve()
    if dst == src or src in dst.parents:
        sys.exit("[오류] 출력 폴더는 원본 폴더 밖에 있어야 합니다 (원본 폴더에는 쓰지 않습니다).")

    if a.run and not a.no_compress and a.encoder == "qsv":
        check_qsv()

    # 파일번호별로 챕터 찾기
    found = defaultdict(list)
    for p in sorted(a.src.rglob("*")):
        m = PATTERN.match(p.name)
        if m and p.is_file():
            found[(p.name[:2].upper(), m.group(2))].append((int(m.group(1)), p))
    if not found:
        sys.exit("[알림] GoPro 영상(GX######.MP4)을 찾지 못했습니다.")

    groups = split_groups(found)
    planned, problems = {}, []
    print(f"영상 {len(groups)}개 촬영분 발견 ({'실행' if a.run else '미리보기'} 모드)\n")
    for (prefix, num), chapters in groups:
        files = [p for _, p in chapters]
        t = creation_time(files[0], a.tz)
        day = t.strftime("%Y-%m-%d")
        base = a.dst / day
        suffix, targets = pick_targets(files, base / "01_원본", planned)
        stem = f"{day}_{t.strftime('%H%M%S')}_{num}{suffix}"
        merged = base / "02_합침" / f"{stem}.mp4"
        comp = base / "03_압축" / f"{stem}_hevc.mp4"
        size_gb = sum(f.stat().st_size for f in files) / 1e9
        print(f"[{prefix}{num}] {day} 챕터 {len(files)}개, {size_gb:.2f} GB")
        if suffix:
            print(f"   [이름 충돌] 내용이 다른 같은 이름의 파일이 있어 이름에 {suffix} 를 붙여 따로 저장합니다.")

        if not a.run:
            if not a.no_originals:
                print(f"   -> {targets[0]}" + (f" 외 {len(files) - 1}개" if len(files) > 1 else ""))
                if len(files) > 1:
                    print(f"   -> {merged}")
            if not a.no_compress:
                print(f"   -> {comp}")
            continue

        try:
            process(files, targets, merged, comp, a)
        except (GroupError, subprocess.CalledProcessError) as e:
            print(f"   [문제] {e}")
            problems.append(f"{prefix}{num}: {e}")

    if problems:
        sys.exit("\n끝났지만 처리하지 못한 촬영분이 있습니다:\n  " + "\n  ".join(problems))
    print("\n완료." if a.run else "\n미리보기 끝. 실제 실행은 --run 을 붙이세요.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n중단했습니다. 같은 명령을 다시 실행하면 이어서 합니다.")
    except LowMemory:
        sys.exit("\n[중단] 남은 메모리가 1GB 아래로 내려가, 컴퓨터가 멈추지 않도록 작업을 그만뒀습니다.\n"
                 "다른 프로그램을 닫고 같은 명령을 다시 실행하면 이어서 합니다.")
    except OSError as e:
        sys.exit(f"\n[오류] 파일 작업에 실패해 멈췄습니다: {e}\n해결한 뒤 같은 명령을 다시 실행하세요.")
