import json

def backend():
    import keyring
    import sys
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring
        return WinVaultKeyring()
    store = keyring.get_keyring()
    if type(store).__module__ not in {"keyring.backends.SecretService", "keyring.backends.macOS"}:
        raise RuntimeError("지원되는 운영체제 자격 증명 저장소가 필요합니다")
    return store

def get(name):
    value = backend().get_password("CHZZK Auto Archive", name)
    return json.loads(value) if value else None

def put(name, value):
    backend().set_password("CHZZK Auto Archive", name, json.dumps(value))

def remove(name):
    store = backend()
    if store.get_password("CHZZK Auto Archive", name):
        store.delete_password("CHZZK Auto Archive", name)
