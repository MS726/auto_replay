import asyncio
import json
import math
import re
import subprocess
from pathlib import Path

from .ffmpeg_progress import PROGRESS_ARGUMENTS, read_media_progress

async def command(tool, *args, on_media_time=None):
    progress_args = PROGRESS_ARGUMENTS if on_media_time else ()
    proc = await asyncio.create_subprocess_exec(
        tool, *progress_args, *map(str, args), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        if on_media_time:
            _, err = await asyncio.gather(read_media_progress(proc.stdout, on_media_time), proc.stderr.read())
            await proc.wait()
            out = b""
        else:
            out, err = await proc.communicate()
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode or err:
        raise ValueError(f"{tool} 검사 또는 변환 실패")
    return out

async def probe(path):
    data = json.loads(await command("ffprobe", "-v", "error", "-show_format",
                                    "-show_streams", "-of", "json", path))
    duration = float(data["format"]["duration"])
    streams = [tuple(stream.get(key) for key in
                     ("codec_type", "codec_name", "width", "height", "pix_fmt",
                      "sample_rate", "channels", "channel_layout", "profile"))
               for stream in data["streams"] if stream["codec_type"] in {"video", "audio"}]
    if not math.isfinite(duration) or duration <= 0 or not any(s[0] == "video" for s in streams):
        raise ValueError("유효한 영상 스트림 없음")
    return duration, streams

def safe_name(value):
    return (re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)[:110].strip(" .") or "방송")

async def estimate_duration(path):
    try:
        output = await command("ffprobe", "-v", "error", "-show_entries", "format=duration",
                               "-of", "default=noprint_wrappers=1:nokey=1", path)
        duration = float(output.strip())
    except (ValueError, OSError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def stage_callback(report, stage, duration):
    if report is None:
        return None
    report(stage, 0 if duration else None)
    if duration is None:
        return None

    previous = 0

    def received(seconds):
        nonlocal previous
        percent = min(99, int(seconds * 100 / duration))
        if percent > previous:
            previous = percent
            report(stage, percent)

    return received


async def split_video(folder, source, duration, seconds, size_limit, report, *, attempts=8):
    max_seconds = min(seconds + 60, 43200)
    input_size = source.stat().st_size
    step = min(seconds, duration * size_limit / input_size * 0.95 if input_size > size_limit else seconds)
    input_options = ("-fflags", "+genpts") if source.suffix == ".ts" else ()
    for attempt in range(attempts):
        for item in folder.glob("split-*.mp4"):
            item.unlink()
        stage = "영상 분할" if not attempt else f"영상 분할 재시도 ({attempt + 1}/{attempts})"
        await command("ffmpeg", "-v", "error", "-xerror", "-nostdin", "-y",
                      *input_options, "-i", source, "-map", "0:v:0", "-map", "0:a?",
                      "-c", "copy", "-f", "segment", "-segment_time", f"{step:.3f}",
                      "-reset_timestamps", "1", folder / "split-%05d.mp4",
                      on_media_time=stage_callback(report, stage, duration))
        parts = sorted(folder.glob("split-*.mp4"))
        info = [await probe(part) for part in parts]
        if (len(parts) > 1 and abs(sum(p[0] for p in info) - duration) <= max(1, len(parts) * 0.2)
                and all(d < max_seconds and p.stat().st_size <= size_limit
                        for p, (d, _) in zip(parts, info))):
            return parts
        step *= 0.75
    raise ValueError("키프레임 기준 분할 결과가 제한을 충족하지 않습니다")


def save_parts(folder, name, parts):
    results = []
    for idx, part in enumerate(parts, 1):
        suffix = f"_Part{idx:02d}" if len(parts) > 1 else ""
        target = folder / f"{safe_name(name)}{suffix}.mp4"
        if target.name.startswith(("split-", "work-")) or target == folder / "merged.mp4":
            target = target.with_name("_" + target.name)
        part.replace(target)
        results.append(target)
    return results


async def process(folder, name, seconds, size_limit, *, report=None):
    folder = Path(folder)
    captures = sorted(p for p in folder.glob("capture-*.ts") if p.stat().st_size)
    if not captures:
        raise ValueError("녹화 데이터 없음")
    max_seconds = min(seconds + 60, 43200)
    single_duration = await estimate_duration(captures[0]) if len(captures) == 1 else None
    if single_duration and single_duration >= max_seconds:
        try:
            parts = await split_video(folder, captures[0], single_duration, seconds, size_limit, report,
                                      attempts=1)
        except ValueError:
            for item in folder.glob("split-*.mp4"):
                item.unlink()
        else:
            results = save_parts(folder, name, parts)
            (folder / "work-00000.mp4").unlink(missing_ok=True)
            return results

    remuxed = []
    durations = []
    signatures = []
    for index, capture in enumerate(captures):
        dest = folder / f"work-{index:05d}.mp4"
        stage = "MP4 변환" if len(captures) == 1 else f"MP4 변환 ({index + 1}/{len(captures)})"
        expected = single_duration
        if len(captures) > 1 and report:
            expected = await estimate_duration(capture)
        await command("ffmpeg", "-v", "error", "-xerror", "-nostdin", "-y",
                      "-fflags", "+genpts", "-i", capture, "-map", "0:v:0", "-map", "0:a?",
                      "-c", "copy", dest, on_media_time=stage_callback(report, stage, expected))
        duration, streams = await probe(dest)
        remuxed.append(dest)
        durations.append(duration)
        signatures.append(streams)
    if any(signature != signatures[0] for signature in signatures):
        raise ValueError("녹화 조각의 스트림 형식이 서로 다릅니다")
    merged = remuxed[0]
    duration = durations[0]
    if len(remuxed) > 1:
        listing = folder / "concat.txt"
        listing.write_text("".join(f"file {p.name}\n" for p in remuxed), encoding="utf-8")
        merged = folder / "merged.mp4"
        await command("ffmpeg", "-v", "error", "-xerror", "-nostdin", "-y",
                      "-f", "concat", "-safe", "1", "-i", listing, "-c", "copy", merged,
                      on_media_time=stage_callback(report, "영상 병합", sum(durations)))
        duration, _ = await probe(merged)
        if abs(duration - sum(durations)) > max(1, len(durations) * 0.2):
            raise ValueError("병합 전후 영상 길이 불일치")
    parts = [merged]
    if duration >= max_seconds or merged.stat().st_size > size_limit:
        parts = await split_video(folder, merged, duration, seconds, size_limit, report)
    results = save_parts(folder, name, parts)
    for item in [*remuxed, merged, folder / "concat.txt"]:
        if item not in results:
            item.unlink(missing_ok=True)
    return results
