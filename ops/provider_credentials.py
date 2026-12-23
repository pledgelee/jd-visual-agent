"""Store provider keys using the project's local Windows DPAPI profile."""
import argparse
import getpass
from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend.settings import PROFILE, load_providers


def main():
    parser = argparse.ArgumentParser(description="Set a generation provider key without printing it")
    parser.add_argument("provider_id")
    arguments = parser.parse_args()
    provider = next((config for config in load_providers() if config.id == arguments.provider_id), None)
    if not provider or not provider.credential_file:
        raise SystemExit("Configure provider and credential_file in config/providers.toml first.")
    key = getpass.getpass("Provider API key (hidden): ").strip()
    if not key:
        raise SystemExit("Empty key. No changes made.")
    import win32crypt
    PROFILE.mkdir(parents=True, exist_ok=True)
    content = win32crypt.CryptProtectData(key.encode(), "JDVisualV1 " + provider.id, None, None, None, 1)
    destination = PROFILE / provider.credential_file
    temporary = destination.with_suffix(".tmp")
    temporary.write_bytes(content)
    temporary.replace(destination)
    print("Provider key saved for the current Windows account.")


if __name__ == "__main__":
    main()
