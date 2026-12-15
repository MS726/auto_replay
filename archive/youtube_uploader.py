import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import credential_store as secrets

API = "https://www.googleapis.com/youtube/v3/videos"
CHANNELS = "https://www.googleapis.com/youtube/v3/channels"
INSERT = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
PRIVACY = ("private", "unlisted", "public")
CHUNK = 8 * 1024**2

class UploadError(Exception):
    def __init__(self, message, retry=False, uncertain=False):
        super().__init__(message)
        self.retry = retry
        self.uncertain = uncertain

def connect(client_file):
    from google_auth_oauthlib.flow import InstalledAppFlow
    credentials = InstalledAppFlow.from_client_secrets_file(
        client_file, SCOPES, autogenerate_code_verifier=True).run_local_server(
            host="127.0.0.1", port=0, timeout_seconds=180, authorization_prompt_message=None,
            success_message="인증이 완료되었습니다. 프로그램으로 돌아가세요.", prompt="consent")
    if not credentials.refresh_token:
        raise UploadError("Google 갱신 토큰을 받지 못했습니다")
    import json
    secrets.put("google", json.loads(credentials.to_json()))

def authorized_session(info=None):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials
    if info is None:
        info = secrets.get("google")
    if not info:
        raise UploadError("YouTube 계정 연결 필요")
    return AuthorizedSession(Credentials.from_authorized_user_info(info, SCOPES))


def account_status():
    info = secrets.get("google")
    if not info:
        return "연결 안 됨"
    with authorized_session(info) as session:
        response = request(session, "GET", CHANNELS, params={
            "mine": "true", "part": "snippet", "maxResults": 50,
            "fields": "items(id,snippet(title,customUrl))",
        })
        if response.status_code == 404:
            return "연결됨 · YouTube 업로드 채널을 찾을 수 없음"
        check(response)
    try:
        channels = []
        for item in response.json()["items"]:
            name = item["snippet"]["title"]
            handle = item["snippet"].get("customUrl") or item["id"]
            channels.append(f"{name} ({handle})")
    except (KeyError, ValueError, TypeError):
        raise UploadError("YouTube 채널 정보를 확인할 수 없습니다") from None
    if not channels:
        return "연결됨 · YouTube 업로드 채널을 찾을 수 없음"
    return "연결됨 · " + "\n".join(channels)

def request(session, method, url, **kwargs):
    try:
        return session.request(method, url, timeout=(12, 60), allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise UploadError("YouTube 네트워크 오류", retry=True) from None
    except Exception as error:
        from google.auth.exceptions import RefreshError, TransportError
        if isinstance(error, RefreshError):
            raise UploadError("Google 재인증 필요") from None
        if isinstance(error, TransportError):
            raise UploadError("Google 인증 서버 연결 실패", retry=True) from None
        raise

def check(response):
    status = response.status_code
    if status in {200, 201, 308}:
        return
    if status == 401:
        raise UploadError("Google 재인증 필요")
    if status == 429 or status >= 500:
        raise UploadError(f"YouTube 일시 오류 ({status})", retry=True)
    try:
        reason = response.json()["error"]["errors"][0]["reason"]
    except (KeyError, ValueError, IndexError, TypeError):
        reason = ""
    if reason in {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"}:
        raise UploadError("YouTube 할당량 또는 일일 업로드 한도 초과")
    if status in {404, 410}:
        raise UploadError("재개 세션 만료 또는 결과 불확실 · Studio 확인 필요", uncertain=True)
    raise UploadError(f"YouTube 요청 거절 ({status})")

def offset(response, total):
    value = response.headers.get("Range")
    if not value:
        return 0
    match = re.fullmatch(r"bytes=0-(\d+)", value)
    if not match or int(match[1]) >= total:
        raise UploadError("YouTube 재개 위치 검증 실패", uncertain=True)
    return int(match[1]) + 1

def video_id(response):
    try:
        value = response.json()["id"]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
            return value
    except (KeyError, ValueError, TypeError):
        pass
    raise UploadError("YouTube 완료 응답 확인 필요", uncertain=True)

def upload(row, metadata, mark_attempted, progress):
    path = Path(row["file"])
    stat = path.stat()
    total = row["size"]
    if stat.st_size != total or stat.st_mtime_ns != row["mtime"]:
        raise UploadError("업로드 파일 변경 또는 손상")
    key = f"upload:{row['broadcast']}:{row['part']}"
    saved = secrets.get(key)
    with authorized_session() as session:
        if saved:
            uri = saved["url"]
        elif row["attempted"]:
            raise UploadError("이전 업로드 세션 확인 필요", uncertain=True)
        else:
            response = request(session, "POST", INSERT, params={"uploadType": "resumable",
                               "part": "snippet,status"},
                               json=metadata, headers={"X-Upload-Content-Length": str(total),
                                                       "X-Upload-Content-Type": "video/mp4"})
            check(response)
            uri = response.headers.get("Location", "")
            parsed = urlsplit(uri)
            if parsed.scheme != "https" or parsed.netloc not in {
                    "www.googleapis.com", "youtube.googleapis.com"}:
                raise UploadError("YouTube 재개 URL 검증 실패")
            secrets.put(key, {"url": uri})
        mark_attempted()
        response = request(session, "PUT", uri, data=b"",
                           headers={"Content-Range": f"bytes */{total}"})
        check(response)
        if response.status_code != 308:
            progress(100, 0)
            return video_id(response)
        start = offset(response, total)
        progress(start * 100 / total, 0)
        started = time.monotonic()
        initial = start
        with path.open("rb") as handle:
            while start < total:
                handle.seek(start)
                chunk = handle.read(min(CHUNK, total - start))
                if not chunk:
                    raise UploadError("업로드 파일을 읽지 못했습니다")
                end = start + len(chunk) - 1
                response = request(session, "PUT", uri, data=chunk, headers={
                    "Content-Type": "video/mp4", "Content-Range": f"bytes {start}-{end}/{total}"})
                check(response)
                if response.status_code != 308:
                    progress(100, (total - initial) / max(.1, time.monotonic() - started))
                    return video_id(response)
                position = offset(response, total)
                if position <= start or position > end + 1:
                    raise UploadError("업로드 위치 진행 오류", retry=True)
                start = position
                progress(start * 100 / total, (start - initial) / max(.1, time.monotonic() - started))
        raise UploadError("업로드 완료 확인 필요", uncertain=True)

def processing_status(identifier):
    with authorized_session() as session:
        response = request(session, "GET", API, params={"id": identifier,
                                                        "part": "processingDetails,status"})
        check(response)
        items = response.json().get("items", [])
        if not items:
            raise UploadError("YouTube 영상 상태 조회 권한 확인 필요")
        return items[0].get("processingDetails", {}).get("processingStatus", "processing")
