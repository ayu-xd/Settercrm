"""Set the two permitted shared-inbox emails in .env without showing other secrets."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
EMAIL_RE = re.compile(r"^[^\s@,]+@[^\s@,]+\.[^\s@,]+$")


def main() -> None:
    owner = input("Owner email (you): ").strip().casefold()
    client = input("Client email: ").strip().casefold()
    if not EMAIL_RE.fullmatch(owner) or not EMAIL_RE.fullmatch(client):
        raise SystemExit("Enter two valid email addresses; no settings were changed.")
    if owner == client:
        raise SystemExit("Use a separate email for each person; no settings were changed.")

    old_lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    updates = {"APP_ALLOWED_EMAILS": f"{owner},{client}", "APP_OWNER_EMAIL": owner}
    written = set()
    lines = []
    for line in old_lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key in updates:
            if key not in written:
                lines.append(f"{key}={updates[key]}")
                written.add(key)
            continue
        lines.append(line)
    for key, value in updates.items():
        if key not in written:
            lines.append(f"{key}={value}")

    fd, temp_name = tempfile.mkstemp(prefix=".env.", dir=ROOT)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n".join(lines).rstrip() + "\n")
        os.replace(temp_name, ENV_FILE)
        os.chmod(ENV_FILE, 0o600)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    print("Saved the owner and client allowlist to .env (permissions set to 600).")
    print("Create/invite these accounts in Supabase Auth, then restart the app.")


if __name__ == "__main__":
    main()
