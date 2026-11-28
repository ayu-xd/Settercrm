"""Save Supabase PostgreSQL access into .env."""

from __future__ import annotations

import getpass
import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"


def main() -> None:
    database_url = getpass.getpass("Paste the Supabase PostgreSQL connection URI (input hidden): ").strip()
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
        raise SystemExit("That does not look like a PostgreSQL connection URI; nothing was saved.")

    old_lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    replaced = set()
    new_lines = []
    for line in old_lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key == "UNIBOX_ACCESS_TOKEN":
            continue
        if key in {"POSTGRES_URL", "DATABASE_URL"}:
            if key in {"POSTGRES_URL", "DATABASE_URL"} and "POSTGRES_URL" not in replaced:
                new_lines.append(f"POSTGRES_URL={database_url}")
                replaced.add("POSTGRES_URL")
            continue
        new_lines.append(line)
    if "POSTGRES_URL" not in replaced:
        new_lines.append(f"POSTGRES_URL={database_url}")
    content = "\n".join(new_lines).rstrip() + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".env.", dir=ROOT)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temp_name, ENV_FILE)
        os.chmod(ENV_FILE, 0o600)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)

    print("Saved POSTGRES_URL to .env with owner-only permissions.")


if __name__ == "__main__":
    main()
