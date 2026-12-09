import json
import re
from urllib.parse import urlsplit

import requests
from streamlink.session.http_useragents import DEFAULT as STREAM_USER_AGENT

from .network import BrowserTransportError, proxies_for

API = "https://api.chzzk.naver.com/service"
WEB = "https://chzzk.naver.com"

class LookupError(Exception):
    pass

def channel_id(value):
    value = value.strip()
    url = urlsplit(value)
    if url.scheme:
        if url.scheme != "https" or url.netloc != "chzzk.naver.com":
            raise ValueError("치지직 채널 URL을 입력하세요")
        value = url.path.rstrip("/").split("/")[-1]
    if not re.fullmatch(r"[a-fA-F0-9]{32}", value):
        raise ValueError("32자리 치지직 채널 ID를 입력하세요")
    return value.lower()


def video_id(value):
    value = value.strip()
    url = urlsplit(value)
    if url.scheme:
        match = re.fullmatch(r"/video/([0-9]{1,18})/?", url.path)
        if url.scheme != "https" or url.netloc != "chzzk.naver.com" or not match:
            raise ValueError("치지직 다시보기 주소를 입력하세요")
        value = match[1]
    if not re.fullmatch(r"[0-9]{1,18}", value) or not int(value):
        raise ValueError("치지직 다시보기 주소 또는 영상 번호를 입력하세요")
    return str(int(value))

class TransportFailure(LookupError):
    pass


browser_transport = None
prefer_browser = False


def request_http(url, cookies):
    try:
        response = requests.get(url, cookies=cookies, timeout=(8, 12), allow_redirects=False,
                                proxies=proxies_for(url),
                                headers={"Accept": "application/json", "Referer": WEB + "/",
                                         "User-Agent": STREAM_USER_AGENT})
    except requests.exceptions.SSLError:
        raise TransportFailure("치지직 HTTPS 인증서 확인 실패") from None
    except requests.exceptions.ProxyError:
        raise TransportFailure("치지직 프록시 연결 실패") from None
    except requests.exceptions.Timeout:
        raise TransportFailure("치지직 네트워크 오류 · 연결 또는 응답 시간 초과") from None
    except requests.exceptions.ConnectionError:
        raise TransportFailure("치지직 서버 연결 실패 · DNS 또는 방화벽 확인") from None
    except requests.RequestException:
        raise TransportFailure("치지직 네트워크 요청 실패") from None
    if response.status_code == 407:
        raise LookupError("치지직 프록시 인증 필요")
    if response.status_code >= 500:
        raise LookupError(f"치지직 서버 응답 오류 (HTTP {response.status_code})")
    if response.status_code != 200:
        return {"code": response.status_code}
    try:
        return response.json()
    except ValueError:
        raise LookupError("치지직 API 응답 오류") from None


def request_payload(url, cookies):
    global prefer_browser
    if browser_transport is not None and prefer_browser:
        try:
            return browser_transport(url, cookies)
        except BrowserTransportError:
            prefer_browser = False
            return request_http(url, cookies)
    try:
        return request_http(url, cookies)
    except TransportFailure as request_error:
        if browser_transport is None:
            raise
        try:
            payload = browser_transport(url, cookies)
        except BrowserTransportError as browser_error:
            raise LookupError(f"{request_error} · {browser_error}") from None
        prefer_browser = True
        return payload


def response_content(data):
    if isinstance(data, dict):
        code = data.get("code")
        if code == 200 and isinstance(data.get("content"), dict):
            return data["content"]
        if code in (401, 403):
            raise LookupError("치지직 인증 또는 시청 권한 확인 필요")
        if code == 429:
            raise LookupError("치지직 요청 제한")
        if type(code) is int and 500 <= code <= 599:
            raise LookupError(f"치지직 서버 응답 오류 (HTTP {code})")
    raise LookupError("치지직 API 응답 오류")


def query(path, cookies=None):
    return response_content(request_payload(API + path, cookies))


def vod_payload(video, cookies):
    v2 = f"{API}/v2/videos/{video}"
    try:
        payload = request_http(f"{API}/v3/videos/{video}", cookies)
    except TransportFailure as primary_error:
        try:
            payload = request_payload(v2, cookies)
        except LookupError as fallback_error:
            raise LookupError(f"다시보기 정보 조회 실패 · v3 {primary_error} · v2 {fallback_error}") from None
    else:
        if isinstance(payload, dict) and payload.get("code") == 404:
            payload = request_payload(v2, cookies)
    response_content(payload)
    return payload


def profile(channel):
    data = query(f"/v1/channels/{channel}")
    if not data.get("channelName"):
        raise LookupError("채널 프로필 조회 실패")
    return data

def live(channel, cookies=None):
    data = query(f"/v2/channels/{channel}/live-detail", cookies)
    status = data.get("status")
    if status not in {"OPEN", "CLOSE"}:
        raise LookupError("알 수 없는 치지직 방송 상태")
    if status == "OPEN" and (type(data.get("liveId")) is not int or type(data.get("adult")) is not bool):
        raise LookupError("방송 식별 정보 누락")
    return data


def vod(video, cookies=None):
    data = vod_payload(video, cookies)["content"]
    if type(data.get("adult")) is not bool:
        raise LookupError("다시보기의 시청 제한 정보를 확인할 수 없습니다")
    if not isinstance(data.get("channel"), dict) or not data["channel"].get("channelName"):
        raise LookupError("다시보기 채널 정보를 확인할 수 없습니다")
    return data


class StreamlinkApiAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, get_payload, cookies):
        super().__init__()
        self.get_payload = get_payload
        self.cookies = cookies

    def send(self, request, **kwargs):
        if request.method != "GET":
            return super().send(request, **kwargs)
        try:
            payload = self.get_payload(request.url, self.cookies)
        except (BrowserTransportError, LookupError) as error:
            raise requests.exceptions.ConnectionError(str(error), request=request) from error
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response.encoding = "utf-8"
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(payload).encode("utf-8")
        response._content_consumed = True
        return response


def configure_streamlink(session, item, cookies, *, video=False):
    if video:
        adapter = StreamlinkApiAdapter(lambda _url, session_cookies: vod_payload(item, session_cookies), cookies)
        session.mount(f"{API}/v2/videos/{item}", adapter)
    elif browser_transport is not None and prefer_browser:
        adapter = StreamlinkApiAdapter(browser_transport, cookies)
        session.mount(f"{API}/v2/channels/{item}/live-detail", adapter)
        session.mount(f"{API}/v1/channels/{item}/live-playback-json", adapter)
