"""Privately save a Meta Unified Login token and its shared Instagram account ID."""

from __future__ import annotations

import getpass
import json
import os
import stat
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"


def main() -> None:
    token = getpass.getpass("Paste the Instagram Unified Login access token (input hidden): ").strip()
    if not token:
        raise SystemExit("No token entered; nothing was saved.")

    version = os.environ.get("IG_API_VERSION", "v27.0").strip()
    if not version.startswith("v"):
        version = "v" + version
    try:
        response = requests.get(
            f"https://graph.facebook.com/{version}/me/assigned_instagram_accounts",
            params={"fields": "id,username", "access_token": token},
            timeout=20,
        )
        payload = response.json()
    except (requests.RequestException, ValueError):
        raise SystemExit("Could not reach Meta or parse its response; nothing was saved.") from None

    accounts = payload.get("data", []) if isinstance(payload, dict) else []
    accounts = [a for a in accounts if isinstance(a, dict) and a.get("id")]
    if not response.ok or not accounts:
        raise SystemExit(
            f"Meta returned no shared Instagram account (HTTP {response.status_code}); "
            "check that this token includes instagram_basic and the account was shared. Nothing was saved."
        )

    if len(accounts) == 1:
        selected = accounts[0]
    else:
        print("Choose the Instagram account this agent should use:")
        for index, account in enumerate(accounts, 1):
            print(f"  {index}. @{account.get('username') or '(no username)'} — ID {account['id']}")
        while True:
            answer = input(f"Account number [1-{len(accounts)}]: ").strip()
            if answer.isdigit() and 1 <= int(answer) <= len(accounts):
                selected = accounts[int(answer) - 1]
                break
            print("Enter one of the listed account numbers.")

    existing = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    values = {
        "IG_LOGIN_TYPE": "unified_login",
        "IG_ACCOUNT_ID": str(selected["id"]),
        "IG_ACCESS_TOKEN": token,
    }
    updated = set()
    lines = []
    for line in existing:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in values:
            if key not in updated:
                lines.append(f"{key}={values[key]}")
                updated.add(key)
        else:
            lines.append(line)
    for key, value in values.items():
        if key not in updated:
            lines.append(f"{key}={value}")

    ENV_FILE.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    ENV_FILE.chmod(stat.S_IRUSR | stat.S_IWUSR)
    print(f"Saved token and account ID for @{selected.get('username') or selected['id']} in .env (value hidden).")
    print("Restart the setter server to load the new credentials. Keep the token private.")


if __name__ == "__main__":
    main()
