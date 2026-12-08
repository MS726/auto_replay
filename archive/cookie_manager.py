import re
import time

NAMES = {"NID_AUT", "NID_SES"}

def validate(cookies):
    if set(cookies) != NAMES or not all(re.fullmatch(r"[!-~]+", value) and
                                         not any(c in value for c in ";,") for value in cookies.values()):
        raise ValueError("NID_AUT 및 NID_SES 쿠키가 필요합니다")
    return cookies

def netscape(contents):
    cookies = {}
    for line in contents.splitlines():
        fields = line.removeprefix("#HttpOnly_").split("\t")
        if len(fields) != 7:
            continue
        domain, _, path, secure, expiry, name, value = fields
        if (domain.lstrip(".") == "naver.com" and path == "/" and secure == "TRUE"
                and name in NAMES and expiry.isdecimal()
                and (int(expiry) == 0 or int(expiry) > time.time())):
            cookies[name] = value
    return validate(cookies)
