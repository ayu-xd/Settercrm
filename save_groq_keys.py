"""Privately save one or more authorized Groq API keys without echoing them."""

from __future__ import annotations

import getpass
import stat
from pathlib import Path


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"


def main() -> None:
    raw = getpass.getpass("Paste Groq API key(s), comma-separated (input hidden): ").strip()
    keys = list(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    if not keys:
        raise SystemExit("No keys entered; nothing was saved.")
    if any(any(char.isspace() for char in key) for key in keys):
        raise SystemExit("A key contains whitespace; nothing was saved.")

    existing = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    values = {
        "GROQ_API_KEYS": ",".join(keys),
        "GROQ_API_KEY": "",
        "GROQ_ROTATE_ON_429": "1" if len(keys) > 1 else "0",
    }
    written = set()
    lines = []
    for line in existing:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in values:
            if key not in written:
                lines.append(f"{key}={values[key]}")
                written.add(key)
        else:
            lines.append(line)
    for key, value in values.items():
        if key not in written:
            lines.append(f"{key}={value}")

    ENV_FILE.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    ENV_FILE.chmod(stat.S_IRUSR | stat.S_IWUSR)
    print(f"Saved {len(keys)} Groq key(s) privately. Restart the setter server to load them.")


if __name__ == "__main__":
    main()
