"""Check Groq keys interactively without echoing or saving them."""

from getpass import getpass

import requests


def main():
    print("Groq key check: paste each key at the hidden prompt; press Enter on a blank line to finish.")
    number = 0
    while True:
        key = getpass(f"Key {number + 1}: ").strip()
        if not key:
            break
        number += 1
        try:
            response = requests.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=15,
            )
        except requests.RequestException as exc:
            print(f"Key {number}: network error ({type(exc).__name__}); key validity unknown")
            continue
        if response.ok:
            print(f"Key {number}: accepted by Groq (HTTP {response.status_code})")
        elif response.status_code in (401, 403):
            print(f"Key {number}: rejected by Groq (HTTP {response.status_code})")
        else:
            print(f"Key {number}: Groq returned HTTP {response.status_code}; key validity inconclusive")
    if number == 0:
        print("No keys entered.")


if __name__ == "__main__":
    main()
