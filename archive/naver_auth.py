import webbrowser
from . import credential_store
from .cookie_manager import validate

def open_login():
    webbrowser.open("https://nid.naver.com/nidlogin.login")

def connect(cookies):
    credential_store.put("naver", validate(cookies))

def disconnect():
    credential_store.remove("naver")

def session():
    return credential_store.get("naver")
