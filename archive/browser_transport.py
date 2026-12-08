"""Run CHZZK API fallback requests in an isolated Qt WebEngine profile."""
import json
import re
from concurrent.futures import Future, TimeoutError
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineSettings,
                                     QWebEngineUrlRequestInterceptor)

from .network import BrowserTransportError

HOST = "api.chzzk.naver.com"
ENDPOINT = re.compile(
    r"/service/(?:v1/channels/[a-f0-9]{32}(?:/live-playback-json)?"
    r"|v2/channels/[a-f0-9]{32}/live-detail|v2/videos/[1-9][0-9]{0,17})"
)



def allowed(qurl):
    url = urlsplit(qurl.toString())
    return (url.scheme == "https" and url.netloc == HOST and not url.query and not url.fragment
            and ENDPOINT.fullmatch(url.path) is not None)


class ApiRequestsOnly(QWebEngineUrlRequestInterceptor):
    def interceptRequest(self, info):
        if not allowed(info.requestUrl()) or bytes(info.requestMethod()) != b"GET":
            info.block(True)


class Lookup(QObject):
    def __init__(self, owner, url, cookies, result):
        super().__init__(owner)
        self.result = result
        self.finished = False
        self.url = QUrl(url)
        self.profile = QWebEngineProfile(self)
        self.profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
        self.profile.setUrlRequestInterceptor(ApiRequestsOnly(self.profile))
        self.page = QWebEnginePage(self.profile, self)
        self.page.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, False)
        self.page.loadFinished.connect(self.loaded)
        self.page.certificateError.connect(lambda error: error.rejectCertificate())
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.expired)
        self.timer.start(17000)

        self.pending = {name.encode(): value.encode() for name, value in (cookies or {}).items()
                        if name in {"NID_AUT", "NID_SES"}}
        if self.pending:
            store = self.profile.cookieStore()
            store.cookieAdded.connect(self.cookie_added)
            for name, value in list(self.pending.items()):
                cookie = QNetworkCookie(name, value)
                cookie.setSecure(True)
                cookie.setHttpOnly(True)
                cookie.setPath("/")
                store.setCookie(cookie, QUrl(f"https://{HOST}/"))
        else:
            self.page.load(self.url)

    @Slot(QNetworkCookie)
    def cookie_added(self, cookie):
        name = bytes(cookie.name())
        if self.pending.get(name) == bytes(cookie.value()) and name in self.pending:
            del self.pending[name]
            if not self.pending:
                self.page.load(self.url)

    @Slot(bool)
    def loaded(self, success):
        if self.result.done():
            return
        if not success or self.page.url() != self.url:
            self.finish(error="내장 브라우저의 치지직 API 연결 실패")
        else:
            self.page.toPlainText(self.decoded)

    def decoded(self, body):
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict) or type(payload.get("code")) is not int:
                raise ValueError
        except ValueError:
            self.finish(error="내장 브라우저가 치지직 API JSON을 받지 못했습니다")
        else:
            self.finish(payload=payload)

    @Slot()
    def expired(self):
        self.finish(error="내장 브라우저의 치지직 API 응답 시간 초과")

    def finish(self, payload=None, error=None):
        if self.finished:
            return
        self.finished = True
        self.timer.stop()
        if self.result.set_running_or_notify_cancel():
            if error:
                self.result.set_exception(BrowserTransportError(error))
            else:
                self.result.set_result(payload)
        self.page.destroyed.connect(self.deleteLater)
        self.page.deleteLater()


class BrowserTransport(QObject):
    requested = Signal(str, dict, object)

    def __init__(self, parent):
        super().__init__(parent)
        self.requested.connect(self.start)

    def get(self, url, cookies):
        result = Future()
        self.requested.emit(url, cookies or {}, result)
        try:
            return result.result(timeout=20)
        except TimeoutError:
            result.cancel()
            raise BrowserTransportError("내장 브라우저의 치지직 API 응답 시간 초과") from None

    @Slot(str, dict, object)
    def start(self, url, cookies, result):
        if result.cancelled():
            return
        if not allowed(QUrl(url)):
            result.set_exception(BrowserTransportError("지원하지 않는 치지직 API 주소"))
            return
        Lookup(self, url, cookies, result)
