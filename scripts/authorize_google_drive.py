"""One-time owner consent for GORGONA's private Google Drive archive."""

from __future__ import annotations

import os
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / "config" / "private"
CLIENT = PRIVATE / "google-drive-client.json"
TOKEN = PRIVATE / "google-drive-token.json"
SCOPE = "https://www.googleapis.com/auth/drive.file"


def main() -> None:
    if not CLIENT.is_file():
        raise SystemExit("Google Drive OAuth client is missing from config/private")
    if TOKEN.exists():
        raise SystemExit("Google Drive authorization already exists; refusing to replace it")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), scopes=[SCOPE])
    credentials = flow.run_local_server(host="127.0.0.1", port=0, open_browser=True,
                                        authorization_prompt_message="")
    if not credentials.refresh_token:
        raise SystemExit("Google did not return an offline refresh token")
    PRIVATE.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(TOKEN, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(credentials.to_json())
    print("Google Drive authorization stored in config/private (token not displayed)")


if __name__ == "__main__":
    main()
