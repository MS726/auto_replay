import asyncio
import logging
import shutil
import subprocess
import time
from pathlib import Path

from .chzzk_api import API, WEB, configure_streamlink
from .network import windows_proxy

class CaptureStop(asyncio.Event):
    immediate = False

    def request_now(self):
        self.immediate = True
        self.set()


def open_stream(channel, quality, cookies, *, video=False):
    from streamlink import Streamlink
    logging.getLogger("streamlink").disabled = True
    session = Streamlink({"stream-timeout": 20, "stream-segment-timeout": 10,
                          "http-timeout": 12})
    proxy = windows_proxy(API)
    if proxy:
        session.set_option("http-proxy", proxy)
    for name, value in (cookies or {}).items():
        session.http.cookies.set(name, value, domain="api.chzzk.naver.com", path="/", secure=True)
    logging.getLogger("streamlink.plugins.chzzk").disabled = True
    configure_streamlink(session.http, channel, cookies, video=video)
    route = "video" if video else "live"
    streams = session.streams(f"{WEB}/{route}/{channel}")
    if not streams:
        raise RuntimeError("사용 가능한 스트림 없음")
    quality = quality if quality in streams and quality != "auto" else "best"
    actual = (next((key for key, stream in streams.items()
                    if key not in {"best", "worst"} and stream is streams[quality]), quality))
    return streams[quality].open(), actual

async def read_media_progress(reader, on_media_time):
    async for line in reader:
        field, _, value = line.strip().partition(b"=")
        if field == b"out_time_us" and value.isdigit():
            on_media_time(int(value) / 1_000_000)


async def record(channel, quality, cookies, folder, stop, on_progress, drain, *, video=False,
                 on_media_time=None):
    source = None
    proc = None
    progress_task = None
    try:
        if shutil.disk_usage(folder).free < 512 * 1024**2:
            raise RuntimeError("녹화 디스크 공간 부족")
        source, actual = await asyncio.to_thread(open_stream, channel, quality, cookies, video=video)
        if stop.immediate:
            return True
        pieces = sorted(Path(folder).glob("capture-*.ts"))
        index = int(pieces[-1].stem.split("-")[-1]) + 1 if pieces else 1
        path = Path(folder) / f"capture-{index:08d}.ts"
        progress_args = ["-progress", "pipe:1", "-stats_period", "0.5"] if on_media_time else []
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            *progress_args,
            "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
            "-flush_packets", "1", "-f", "mpegts", str(path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE if on_media_time else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        on_progress(actual, path)
        if on_media_time:
            progress_task = asyncio.create_task(read_media_progress(proc.stdout, on_media_time))
        deadline = None
        disk_check_at = time.monotonic() + 5
        while proc.returncode is None and not stop.immediate:
            if time.monotonic() >= disk_check_at:
                if shutil.disk_usage(folder).free < 512 * 1024**2:
                    proc.stdin.close()
                    await asyncio.wait_for(proc.wait(), 20)
                    raise RuntimeError("녹화 디스크 공간 부족")
                disk_check_at = time.monotonic() + 5
            if stop.is_set() and deadline is None:
                deadline = asyncio.get_running_loop().time() + drain
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                break
            chunk = await asyncio.to_thread(source.read, 256 * 1024)
            if not chunk or stop.immediate:
                break
            proc.stdin.write(chunk)
            await proc.stdin.drain()
        proc.stdin.close()
        return await asyncio.wait_for(proc.wait(), 20) == 0
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
        if progress_task:
            await progress_task
        if source:
            await asyncio.to_thread(source.close)
