import webbrowser
from . import chzzk_api, credential_store
from .cookie_manager import validate

def open_login():
    webbrowser.open("https://nid.naver.com/nidlogin.login")

def connect(cookies):
    credential_store.put("naver", validate(cookies))

def disconnect():
    credential_store.remove("naver")

def session():
    return credential_store.get("naver")


def account_status():
    cookies = session()
    if not cookies:
        return "연결 안 됨"
    profile = chzzk_api.login_profile(cookies)
    name = profile.get("nickname")
    if isinstance(name, str) and name.strip():
        return f"연결됨 · 치지직 닉네임 {name.strip()}"
    return "연결됨 · 치지직 닉네임을 확인할 수 없음"
