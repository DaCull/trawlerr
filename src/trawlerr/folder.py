"""The folder library: fetched songs as ordinary tagged files, for any music server.

A download is copied into the folder, tagged there, and then removed from slskd's
downloads. Each file gets a mark (a tag of its own): only a marked file counts as
trawlerr's, to judge or to delete, so anything else in the folder is left alone. The
folder itself is the record; nothing about it is kept elsewhere.

What the rest of the library has is asked of the music server, so trawlerr needs no
access to those files."""

import os
import re
import shutil
import tempfile
import threading
import time

from .library import LIVE_WORDS, Owned, _bare, inside
from .util import norm, split_artists

MARK, MARK_VALUE = "fetchedby", "trawlerr"
AUDIO = (".flac", ".mp3", ".m4a", ".ogg", ".opus")
# the tags read back, and their names in MP3 and MP4 files where mutagen has none of its own
READ = ("title", "artist", "musicbrainz_trackid", MARK)
FRESH_S = 10  # a check may use a listing this old: a playlist's worth of checks shouldn't list the folder each time
_register_lock = threading.Lock()


def _mutagen():
    import mutagen
    from mutagen.easyid3 import EasyID3
    from mutagen.easymp4 import EasyMP4Tags

    EasyID3.RegisterTXXXKey(MARK, "FETCHEDBY")
    EasyMP4Tags.RegisterFreeformKey(MARK, "FETCHEDBY")
    EasyMP4Tags.RegisterFreeformKey("musicbrainz_releasegroupid", "MusicBrainz Release Group Id")
    return mutagen


def _open(path):
    """The file's tags, to read and change; RuntimeError if it isn't readable audio."""
    mutagen = _mutagen()
    try:
        audio = mutagen.File(path, easy=True)
    except mutagen.MutagenError as e:
        if isinstance(e.__cause__ or e.__context__, OSError) or (e.args and isinstance(e.args[0], OSError)):
            raise OSError(f"{path} can't be read: {e}") from e  # the disk's trouble, not the file's
        raise RuntimeError(f"{path} isn't readable audio: {e}") from e
    if audio is None or not audio.info or not getattr(audio.info, "length", 0):
        raise RuntimeError(f"{path} isn't readable audio")
    if audio.tags is None:
        audio.add_tags()
    return audio


def _name(text, fallback):
    """A tag as a file or folder name that every file system takes."""
    text = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', "_", text or "").strip().strip(".").strip()
    while len(text.encode()) > 120:
        text = text[:-1]
    return text.strip() or fallback


class FolderLibrary:
    def __init__(self, cfg):
        self.root = os.path.abspath(cfg.loose_dir)
        self.navidrome = None  # set by App: it knows the rest of the library
        self.downloads_dir = None  # set by App
        self._read, self._lock = {}, threading.Lock()  # path -> ((mtime, size), tags)
        self._listed = None  # when

    # -- reading the folder ------------------------------------------------
    def _files(self, max_age=0):
        """{path: its tags, the first of each} for the audio files in the folder. Only
        files that are new or changed are opened."""
        found = {}
        with self._lock:
            if self._listed is not None and time.monotonic() - self._listed < max_age:
                return {path: tags for path, (_, tags) in self._read.items()}
            for folder, folders, names in os.walk(self.root):
                folders[:] = sorted(d for d in folders if not d.startswith("."))
                for name in sorted(names):
                    if name.startswith(".") or not name.lower().endswith(AUDIO):
                        continue
                    path = os.path.join(folder, name)
                    try:
                        st = os.stat(path)
                        stamp = (st.st_mtime_ns, st.st_size)
                        known = self._read.get(path)
                        if not known or known[0] != stamp:
                            known = (stamp, self._tags(path))
                        found[path] = known
                    except OSError:
                        continue  # gone meanwhile
            self._read, self._listed = found, time.monotonic()
            return {path: tags for path, (_, tags) in found.items()}

    @staticmethod
    def _tags(path):
        try:
            audio = _open(path)
        except RuntimeError:
            return {}
        return {k: str(audio[k][0]) for k in READ if audio.get(k)}

    def loose_tracks(self, max_age=0):
        """Every song trawlerr put here: [{path, title, artist, mbid}]. max_age: how many
        seconds old the list may be."""
        return [
            {"path": p, "title": t.get("title", ""), "artist": t.get("artist", ""), "mbid": t.get(READ[2], "")}
            for p, t in self._files(max_age).items()
            if t.get(MARK) == MARK_VALUE
        ]

    def owned_at(self, path):
        """The song for a file trawlerr fetched, if it's still there."""
        t = self._files().get(path)
        return Owned(self.root, path, "earlier request", t.get("title", ""), t.get("artist", "")) if t else None

    # -- the check ---------------------------------------------------------
    def find(self, artist, title, mbid=None):
        """Where this exact recording already is, or None: here, or anywhere in the music
        server. By MusicBrainz ID first, else by artist and full title; "Song" from a
        release marked live only counts when a live version was asked for."""
        want, bare = norm(title), _bare(title)
        files = self._files(FRESH_S)
        if mbid:
            for path, t in files.items():
                if t.get(READ[2], "").lower() == mbid.lower():
                    return Owned(self.root, path, "mbid", title, artist)
        if want and norm(artist):
            for path, t in files.items():
                if norm(t.get("title")) == want and norm(t.get("artist")) == norm(artist):
                    return Owned(self.root, path, "name", t["title"], t["artist"])
        songs = self._ask(artist, title) if title else []
        for s in songs:
            if mbid and (s.get("musicBrainzId") or "").lower() == mbid.lower():
                return Owned("", "", "mbid", s.get("title") or title, s.get("artist") or artist)
        live = bool(set(want.split()) & LIVE_WORDS)
        for wanted in (want, bare) if bare and bare != want else (want,):
            for s in songs:
                if not wanted or norm(s.get("title")) != wanted or not self._by(s, artist):
                    continue
                if not live and self._live(s):
                    continue  # a live album's "Song" isn't the studio "Song"
                return Owned("", "", "name", s["title"], s.get("artist") or artist)
        return None

    def _ask(self, artist, title):
        """The server's songs that may be it. With the artist first: a common title alone
        can have more songs than one answer holds."""
        bare = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", " ", title).strip()
        songs = {}
        for words in dict.fromkeys((f"{title} {artist or ''}".strip(), title, bare)):
            for s in self.navidrome.search(words) if words else []:
                songs.setdefault(s["id"], s)
        return list(songs.values())

    @staticmethod
    def _by(song, artist):
        shown = [song.get(f) for f in ("artist", "displayArtist", "displayAlbumArtist")]
        if norm(artist) in {norm(a) for a in shown if a}:
            return True
        # "A & B" asked for, "A • B" shown
        want = {norm(a) for a in split_artists(artist)}
        return any(a and want == {norm(x) for x in split_artists(a)} for a in shown)

    def _live(self, song):
        types = self.navidrome.release_types(song.get("albumId"))
        return bool({w for t in types for w in norm(t).split()} & LIVE_WORDS)

    # -- adding a fetched file ---------------------------------------------
    def register(self, path, tags):
        """Put a download into the folder with these tags; returns where it is now.

        `tags` is a list of (key, value) pairs, or a function that gets the file's own
        tags ({lower-case key: [values]}) and returns the pairs to write."""
        if not os.path.isdir(self.root):  # not mounted, say: making it would hide the songs in the container
            raise OSError(f"the folder for loose tracks, {self.root}, isn't there")
        with _register_lock:
            given = {}

            def change(audio):
                own = {k.lower(): [str(v) for v in audio[k]] for k in audio}
                for k, v in tags(own) if callable(tags) else tags:
                    given.setdefault(k.lower(), []).append(v)
                for k, values in given.items():
                    audio[k] = values
                audio[MARK] = [MARK_VALUE]
                first = {
                    k: (given.get(k) or own.get(k) or [""])[0] for k in ("title", "artist", "albumartist", "album")
                }
                return self._place(first, path)

            final = self._write(path, change)
            if inside(path, self.root):
                return final
            os.remove(path)
            self._tidy(os.path.dirname(path), self.downloads_dir)
            return final

    def _place(self, tags, source):
        """Artist/Album/Title.flac, or with a number after it if that's taken."""
        ext = os.path.splitext(source)[1].lower()
        folder = os.path.join(
            self.root,
            _name(tags["albumartist"] or tags["artist"], "Unknown Artist"),
            _name(tags["album"], "Singles"),
        )
        name = _name(tags["title"], "Untitled")
        path, n = os.path.join(folder, name + ext), 1
        while os.path.lexists(path):
            n += 1
            path = os.path.join(folder, f"{name} ({n}){ext}")
        return path

    def _write(self, source, change):
        """Copy a file, change the copy's tags and put it in place whole: a file that's cut
        short is never seen. change(tags) says where it goes."""
        ext = os.path.splitext(source)[1].lower()
        handle, temp = tempfile.mkstemp(prefix=".trawlerr-", suffix=ext, dir=self.root)
        os.close(handle)
        try:
            shutil.copyfile(source, temp)
            audio = _open(temp)
            final = change(audio)
            try:
                audio.save()
            except _mutagen().MutagenError as e:
                raise OSError(f"the tags of {source} can't be written: {e}") from e
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(temp, 0o666 & ~mask)  # mkstemp's own is for its owner only
            os.makedirs(os.path.dirname(final), exist_ok=True)
            os.replace(temp, final)
            self._listed = None
            return final
        except BaseException:
            if os.path.exists(temp):
                os.remove(temp)
            raise

    def _own(self, path):
        t = self._files().get(path)
        if not t or t.get(MARK) != MARK_VALUE:
            raise RuntimeError(f"{path} isn't in the loose library")
        return t

    def set_mbid(self, path, mbid):
        """Give a loose track its MusicBrainz recording ID, and nothing else. It stays
        where it is: Navidrome knows a song by its path, with its plays and stars."""
        with _register_lock:
            self._own(path)

            def change(audio):
                audio["musicbrainz_trackid"] = [mbid]
                return path

            self._write(path, change)

    # -- removing ----------------------------------------------------------
    def unregister(self, path, keep_dir=None):
        """Delete a file trawlerr put here, and the folders that leaves empty."""
        if not inside(path, self.root):
            raise RuntimeError(f"{path} isn't in the loose folder ({self.root}): remove it yourself if it should go")
        with _register_lock:
            self._own(path)
            os.remove(path)
            self._listed = None
            self._tidy(os.path.dirname(path), self.root)

    @staticmethod
    def _tidy(folder, root):
        """Remove a folder and those above it as far as they're empty, never the root."""
        while root and inside(folder, root) and os.path.realpath(folder) != os.path.realpath(root):
            try:
                os.rmdir(folder)
            except OSError:
                return
            folder = os.path.dirname(folder)
