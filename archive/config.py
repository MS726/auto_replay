import json
import os
from pathlib import Path

ROOT = Path(os.getenv("LOCALAPPDATA", Path.home() / ".local" / "share")) / "CHZZK Auto Archive"
DEFAULTS = dict(folder=str(Path.home() / "Videos" / "CHZZK"), quality="best", poll=30,
                end_checks=2, drain=45, recordings=4, uploads=1, privacy="private",
                adult=True, general_session=True, split_seconds=43140,
                limit_bytes=250000000000, retries=6, delete_uploaded=False, tray=True,
                dark=True, inbox_alerts=False, filename="{date}_{name}_{title}", title="[{date}] {name} - {title}")

def load():
    path = ROOT / "settings.json"
    return DEFAULTS | (json.loads(path.read_text(encoding="utf-8")) if path.exists() else {})

def save(settings):
    ROOT.mkdir(parents=True, exist_ok=True)
    temp = ROOT / "settings.tmp"
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(ROOT / "settings.json")
