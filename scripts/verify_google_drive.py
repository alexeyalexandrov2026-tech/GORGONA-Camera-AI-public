"""Upload and read back a disposable file through the real Google Drive API."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gorgona.storage.google_drive import GoogleDriveArchive  # noqa: E402


def main() -> int:
    token = ROOT / "config" / "private" / "google-drive-token.json"
    payload = b"GORGONA Google Drive archive readback smoke\n"
    with tempfile.TemporaryDirectory(prefix="gorgona-drive-") as folder:
        base = Path(folder)
        source = base / "events"
        event = source / "smoke" / "event_smoke"
        event.mkdir(parents=True)
        (event / "event.json").write_text('{"event_id":"smoke"}', encoding="utf-8")
        (event / "detection.jpg").write_bytes(payload)
        archive = GoogleDriveArchive(source, base, token)
        if not archive.run_once():
            print("Drive smoke: upload FAIL")
            return 1
        response = archive.open_stream(Path("smoke/event_smoke/detection.jpg"))
        try:
            if response.content != payload:
                print("Drive smoke: readback mismatch")
                return 1
        finally:
            response.close()
        # Remove only this synthetic test event; camera archives are untouched.
        with closing(sqlite3.connect(archive.manifest)) as db:
            ids = [row[0] for row in db.execute("SELECT file_id FROM receipts")]
        for file_id in ids:
            archive._request("DELETE", f"https://www.googleapis.com/drive/v3/files/{file_id}").close()
    print("Drive smoke: upload, MD5/size receipt, readback, cleanup PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
