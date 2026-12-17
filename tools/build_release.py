#!/usr/bin/env python3
"""Build a bot-updater-compatible package; never execute patch sources."""
import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PATCHES = ROOT / "patches" / "current"
DIST = ROOT / "dist"
ALLOWED = {".py", ".txt", ".json", ".bat", ".md"}
DENY = {"guild_updater.py", "startup_all.py", ".env", ".trade.env", "guilds.sqlite3", "managed_market.sqlite3"}
MAX_TOTAL = 25 * 1024 * 1024

def main():
    conf = json.loads((PATCHES / "release.json").read_text(encoding="utf-8"))
    version = conf.get("version")
    files = conf.get("files")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}\.[0-9]+", version):
        raise SystemExit("Invalid release version; expected YYYY.MM.DD.N")
    if not isinstance(files, list) or not files or len(files) != len(set(files)):
        raise SystemExit("release.json needs a nonempty unique files list")
    payloads = {}
    total = 0
    for name in files:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
            raise SystemExit("Invalid filename")
        if name in DENY or Path(name).suffix.lower() not in ALLOWED:
            raise SystemExit("Protected file: " + name)
        file = PATCHES / name
        if not file.is_file() or file.is_symlink():
            raise SystemExit("Missing file: " + name)
        data = file.read_bytes()
        total += len(data)
        if total > MAX_TOTAL:
            raise SystemExit("Package too large")
        if name.endswith(".py"):
            compile(data, name, "exec")
        if name == "bot.py" and b"GUILD_AUTOUPDATER_V1" not in data:
            raise SystemExit("bot.py would disable /обновить")
        # Fail closed on common secrets, rather than accidentally publishing credentials.
        if re.search(rb"wd1_live_[A-Za-z0-9_-]{16,}|vk1\.a\.[A-Za-z0-9_.-]{40,}", data):
            raise SystemExit("Likely embedded credentials in " + name)
        payloads[name] = data
    DIST.mkdir(exist_ok=True)
    tag = "v" + version
    filename = "guild_update_" + version.replace(".", "_") + ".zip"
    target = DIST / filename
    manifest = {
        "version": version,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()},
    }
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for name, data in payloads.items():
            z.writestr(name, data)
    (DIST / "tag.txt").write_text(tag, encoding="utf-8")
    (DIST / "asset.txt").write_text(str(target), encoding="utf-8")
    print("Release prepared:", tag, filename)

if __name__ == "__main__":
    main()
