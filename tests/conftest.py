import os
import shutil
import sqlite3
import subprocess
import sys

import pytest

HERE = os.path.dirname(__file__)
MUSEFS_REPO = os.environ.get("MUSEFS_REPO", "")
PY_MUSEFS = os.path.join(MUSEFS_REPO, "contrib/python-musefs/src")
if MUSEFS_REPO and os.path.isdir(PY_MUSEFS) and PY_MUSEFS not in sys.path:
    sys.path.insert(0, PY_MUSEFS)


def musefs_binary():
    for p in (
        os.environ.get("MUSEFS_BIN"),
        MUSEFS_REPO and os.path.join(MUSEFS_REPO, "target/release/musefs"),
        shutil.which("musefs"),
    ):
        if p and os.access(p, os.X_OK):
            return p
    return None


@pytest.fixture
def musefs_bin():
    b = musefs_binary()
    if not b:
        pytest.skip("no musefs binary")
    return b


def make_flac(path, seconds=3):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={seconds}",
            "-metadata",
            "title=uploader junk",
            "-metadata",
            "artist=whoever",
            path,
        ],
        check=True,
    )
    return path


def make_store(db, tracks):
    """A minimal musefs-shaped store: tracks + tags, user_version 3."""
    conn = sqlite3.connect(db)
    conn.executescript("""
        PRAGMA user_version = 3;
        CREATE TABLE tracks (id INTEGER PRIMARY KEY, backing_path TEXT NOT NULL UNIQUE);
        CREATE TABLE tags (track_id INTEGER, key TEXT, value TEXT, ordinal INTEGER DEFAULT 0, value_blob BLOB);
    """)
    for i, (path, tags) in enumerate(tracks, 1):
        conn.execute("INSERT INTO tracks VALUES (?, ?)", (i, path))
        for k, v in tags.items():
            conn.execute("INSERT INTO tags (track_id, key, value) VALUES (?, ?, ?)", (i, k, v))
    conn.commit()
    conn.close()
    return db
