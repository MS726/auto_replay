import asyncio
import logging
import shutil
import subprocess
import time
from pathlib import Path

from requests import exceptions as request_errors

from .chzzk_api import API, WEB, LookupError as ChzzkLookupError, configure_streamlink
from .ffmpeg_progress import PROGRESS_ARGUMENTS, read_media_progress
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
    if video:
        # Some CHZZK replays carry AAC in DASH transport streams that cannot be muxed into Matroska directly.
        session.set_option("ffmpeg-fout", "mpegts")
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
    stream = streams[quality]
    actual = (next((key for key, stream in streams.items()
                    if key not in {"best", "worst"} and stream is streams[quality]), quality))
    if video:
        from streamlink.stream.dash import DASHStream

        if isinstance(stream, DASHStream) and stream.video_representation and stream.audio_representation:
            picture = stream.video_representation
            audio_codec = stream.audio_representation.codecs or ""
            codecs = {codec.strip() for codec in (picture.codecs or "").split(",")}
            if picture.mimeType == "video/mp2t" and audio_codec.startswith("mp4a.") and audio_codec in codecs:
                # CHZZK also offers a separate copy of the AAC already present in this transport stream.
                stream.audio_representation = None
    return stream.open(), actual


def vod_error_message(error):
    from streamlink.exceptions import NoPluginError, NoStreamsError, StreamError, StreamlinkError

    cause = getattr(error, "err", None) or error.__cause__ or error
    for network_error in (cause, getattr(cause, "__cause__", None)):
        if isinstance(network_error, ChzzkLookupError):
            return str(network_error)
    if isinstance(cause, request_errors.HTTPError) and cause.response is not None:
        status = cause.response.status_code
        detail = {
            401: "네이버 로그인 또는 다시보기 시청 권한을 확인하세요",
            403: "네이버 로그인 또는 다시보기 시청 권한을 확인하세요",
            404: "서버에서 다시보기 재생 주소를 찾을 수 없습니다",
            429: "치지직 요청 한도에 도달했습니다. 잠시 후 다시 시도하세요",
        }.get(status, "치지직 재생 서버가 요청을 처리하지 못했습니다")
        return f"{detail} (HTTP {status})"
    if isinstance(cause, request_errors.SSLError):
        return "치지직 재생 서버의 HTTPS 인증서 확인에 실패했습니다"
    if isinstance(cause, request_errors.Timeout):
        return "치지직 재생 서버의 응답 시간이 초과되었습니다"
    if isinstance(cause, request_errors.ConnectionError):
        return "치지직 재생 서버에 연결하지 못했습니다"
    if isinstance(error, NoPluginError):
        return "치지직 주소를 처리할 수 있는 플러그인이 없습니다"
    if isinstance(error, NoStreamsError):
        return "현재 재생할 수 있는 다시보기 스트림이 없습니다"
    if isinstance(error, StreamError):
        return "플러그인이 다시보기 스트림을 열거나 읽지 못했습니다"
    if isinstance(error, StreamlinkError):
        return "치지직 플러그인이 다시보기 재생 정보를 처리하지 못했습니다"
    return None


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
        progress_args = PROGRESS_ARGUMENTS if on_media_time else ()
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
        received_data = False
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
            received_data = True
            proc.stdin.write(chunk)
            try:
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                if not video:
                    raise
                break
        proc.stdin.close()
        code = await asyncio.wait_for(proc.wait(), 20)
        if video and code and not stop.is_set():
            if not received_data:
                raise RuntimeError("치지직에서 다시보기 영상 데이터를 받지 못했습니다")
            raise RuntimeError(f"받은 다시보기 데이터를 FFmpeg에서 읽거나 저장하지 못했습니다 (종료 코드 {code})")
        return code == 0
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
        if progress_task:
            await progress_task
        if source:
            await asyncio.to_thread(source.close)
