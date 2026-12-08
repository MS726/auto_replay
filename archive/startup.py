import subprocess
import sys
from pathlib import Path

NAME = "CHZZK Auto Archive"

def enabled():
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            return bool(winreg.QueryValueEx(key, NAME)[0])
    except FileNotFoundError:
        return False

def set_enabled(value):
    if sys.platform != "win32":
        return
    import winreg
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        args = [str(executable)]
    else:
        args = [str(executable.with_name("pythonw.exe")), str(Path(__file__).resolve().parents[1] / "main.py")]
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
        if value:
            winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(args))
        else:
            try:
                winreg.DeleteValue(key, NAME)
            except FileNotFoundError:
                pass
