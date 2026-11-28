import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import weakref
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Dict, Iterator, List, Optional, Tuple

from rewrite.backend.schemas import MangaIdentifier, ChapterIdentifier, ChapterAttributes, Chapter, Manga, \
    MangaAttributes, LatestChapter, COVER_ART_MAX_SIZE, COVER_ART_256_SIZE, COVER_ART_512_SIZE, from_json, \
    from_database_row, ChapterList


@dataclass
class MangaDownloadJobInDatabase:
    # Stores the pages in database and record (how many pages does the chapter have)
    pages_in_db: Dict  # {"cuuid": [1, 2, 3, 4, 5], ...}
    records: Dict  # {"cuuid": 12, ...}


DATA_DIR = "database"
DB_FILENAME = "database.db"


_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS chapters (
        cuuid CHAR(36) PRIMARY KEY,
        type TEXT,
        relationships TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chapter_attributes (
        cuuid CHAR(36) PRIMARY KEY,
        muuid CHAR(36) NOT NULL,
        title TEXT,
        volume TEXT,
        chapter TEXT,
        pages INTEGER NOT NULL,
        translatedLanguage TEXT NOT NULL,
        uploader TEXT,
        externalUrl TEXT,
        version INTEGER NOT NULL,
        createdAt TEXT NOT NULL,
        updatedAt TEXT NOT NULL,
        publishAt TEXT NOT NULL,
        readableAt TEXT NOT NULL,
        FOREIGN KEY (cuuid) REFERENCES chapters (cuuid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS manga_attributes (
        muuid CHAR(36) NOT NULL PRIMARY KEY,
        title TEXT NOT NULL,
        altTitles TEXT NOT NULL, -- List[LocalizedString] as JSON
        description TEXT NOT NULL,
        isLocked BOOLEAN NOT NULL,
        links TEXT NOT NULL, -- Links as JSON
        originalLanguage TEXT NOT NULL,
        lastVolume TEXT, -- Optional
        lastChapter TEXT, -- Optional
        publicationDemographic TEXT, -- Optional
        status TEXT, -- Optional
        year INTEGER, -- Optional
        contentRating TEXT NOT NULL,
        chapterNumbersResetOnNewVolume BOOLEAN NOT NULL,
        availableTranslatedLanguages TEXT NOT NULL, -- List[str] as JSON
        latestUploadedChapter TEXT,
        tags TEXT NOT NULL, -- List[Tag] as JSON
        state TEXT NOT NULL,
        version INTEGER NOT NULL,
        createdAt TEXT NOT NULL, -- ISO 8601 Date-Time as TEXT
        updatedAt TEXT NOT NULL -- ISO 8601 Date-Time as TEXT
    )
    """,
    # Page images live on disk at pages/<cuuid>/<file_name>; this table only records which exist.
    """
    CREATE TABLE IF NOT EXISTS page_files (
        cuuid CHAR(36) NOT NULL,
        page_number INTEGER NOT NULL,
        file_name TEXT NOT NULL,
        size INTEGER NOT NULL,
        PRIMARY KEY (cuuid, page_number),
        FOREIGN KEY (cuuid) REFERENCES chapter_attributes (cuuid)
    ) WITHOUT ROWID
    """,
    # covers/<muuid>/<file_name>.
    """
    CREATE TABLE IF NOT EXISTS cover_files (
        muuid CHAR(36) NOT NULL,
        size INTEGER NOT NULL,
        file_name TEXT NOT NULL,
        PRIMARY KEY (muuid, size)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS latest_chapter (
        muuid CHAR(36) NOT NULL PRIMARY KEY,
        latest_chapter CHAR(36) NOT NULL,
        createdAt TEXT NOT NULL, -- ISO 8601 Date-Time as TEXT
        updatedAt TEXT NOT NULL, -- ISO 8601 Date-Time as TEXT
        volume TEXT,
        chapter TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS manga_feed (
        muuid CHAR(36) NOT NULL PRIMARY KEY,
        feed BLOB NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chapters_read (
        muuid CHAR(36) NOT NULL,
        cuuid CHAR(36) NOT NULL,
        PRIMARY KEY (muuid, cuuid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS manga_aggregate (
        muuid CHAR(36) NOT NULL,
        fetch_params TEXT NOT NULL,
        json TEXT,
        PRIMARY KEY (muuid, fetch_params)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_muuid ON chapter_attributes (muuid)",
    "CREATE INDEX IF NOT EXISTS idx_chapters_read_cuuid ON chapters_read (cuuid)",
]


_UPSERT_KEYS = {
    "chapters": ("cuuid",),
    "chapter_attributes": ("cuuid",),
    "manga_attributes": ("muuid",),
    "latest_chapter": ("muuid",),
    "manga_feed": ("muuid",),
    "manga_aggregate": ("muuid", "fetch_params"),
}


def _data_root(path) -> str:
    return os.path.join(path, DATA_DIR)


def _connect(path) -> sqlite3.Connection:
    return sqlite3.connect(os.path.join(_data_root(path), DB_FILENAME), check_same_thread=False, timeout=10)


def _close_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.close()
    except sqlite3.Error:
        pass


PAGES_DIR = "pages"
COVERS_DIR = "covers"

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_IMAGE_EXTENSIONS = (".jpg", ".png", ".gif", ".webp", ".bin")


def _safe(name) -> str:
    # Identifiers become directory names, so never let something like "../.." through.
    name = str(name)
    if not _SAFE_NAME.match(name):
        raise ValueError(f"unsafe identifier for a path: {name!r}")
    return name


def _image_extension(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".bin"


def _write_file_atomic(directory: str, stem: str, data: bytes) -> str:
    """Writes data to directory/<stem>.<ext> and returns the file name.

    The data goes to a temporary file that is then renamed into place, so a reader never
    sees a half-written image, even if the program crashes mid-write.
    """
    os.makedirs(directory, exist_ok=True)
    file_name = stem + _image_extension(data)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=f".{stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_path, os.path.join(directory, file_name))
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    # If this page was saved earlier in another format, remove the old copy.
    for ext in _IMAGE_EXTENSIONS:
        if stem + ext != file_name:
            try:
                os.remove(os.path.join(directory, stem + ext))
            except OSError:
                pass
    return file_name


def _read_file(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def init_db(path) -> sqlite3.Connection:
    """Opens the writer connection and creates/updates the schema."""
    root = _data_root(path)
    for directory in (root, os.path.join(root, PAGES_DIR), os.path.join(root, COVERS_DIR)):
        os.makedirs(directory, exist_ok=True)

    conn = _connect(path)

    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA journal_size_limit = 67108864")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA cache_size = -64000")    # ~64 MB
    conn.execute("PRAGMA mmap_size = 268435456")  # 256 MB
    conn.execute("PRAGMA temp_store = MEMORY")

    for statement in _SCHEMA:
        conn.execute(statement)
    conn.commit()

    conn.execute("PRAGMA optimize = 0x10002")
    return conn


def _build_upsert(conn: sqlite3.Connection, table: str, key: Tuple[str, ...]) -> str:
    columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    names = ", ".join(f'"{c}"' for c in columns)
    placeholders = ", ".join("?" for _ in columns)
    conflict = ", ".join(f'"{c}"' for c in key)
    updates = ", ".join(f'"{c}" = excluded."{c}"' for c in columns if c not in key)
    return (f"INSERT INTO {table} ({names}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict}) DO UPDATE SET {updates}")


class _ReaderHandle:
    __slots__ = ("conn", "generation", "__weakref__")

    def __init__(self, conn: sqlite3.Connection, generation: int):
        self.conn = conn
        self.generation = generation


class Database:
    """
    One writer connection guarded by a lock, plus one read-only connection per thread.

    Readers never wait for the writer (or for each other), so reading pages
    while a chapter is being downloaded no longer stalls behind the write lock.
    """

    def __init__(self, database_path):
        self._path = database_path
        self._generation = 0
        self._local = threading.local()
        self._readers = weakref.WeakSet()
        self._readers_lock = threading.Lock()

        # write only lock
        self.lock = threading.Lock()
        self._set_dirs(database_path)
        self.conn = init_db(database_path)
        self._upsert = {t: _build_upsert(self.conn, t, k) for t, k in _UPSERT_KEYS.items()}


    def _reader(self) -> sqlite3.Connection:
        handle = getattr(self._local, "handle", None)
        if handle is not None and handle.generation == self._generation:
            return handle.conn
        if handle is not None:
            _close_quietly(handle.conn)

        generation = self._generation
        conn = _connect(self._path)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA cache_size = -16000")
        conn.execute("PRAGMA mmap_size = 268435456")
        conn.execute("PRAGMA temp_store = MEMORY")

        handle = _ReaderHandle(conn, generation)
        self._local.handle = handle
        with self._readers_lock:
            self._readers.add(handle)
        return conn


    def _fetchone(self, sql: str, params=()):
        cursor = self._reader().execute(sql, params)
        try:
            return cursor.fetchone()
        finally:
            cursor.close()


    def _fetchall(self, sql: str, params=()):
        cursor = self._reader().execute(sql, params)
        try:
            return cursor.fetchall()
        finally:
            cursor.close()


    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            try:
                yield self.conn
            except BaseException:
                self.conn.rollback()
                raise
            else:
                self.conn.commit()


    def _set_dirs(self, path) -> None:
        self._pages_dir = os.path.join(_data_root(path), PAGES_DIR)
        self._covers_dir = os.path.join(_data_root(path), COVERS_DIR)


    def _chapter_dir(self, cuuid) -> str:
        return os.path.join(self._pages_dir, _safe(cuuid))


    def _cover_dir(self, muuid) -> str:
        return os.path.join(self._covers_dir, _safe(muuid))


    def _close_readers(self) -> None:
        with self._readers_lock:
            handles = list(self._readers)
            self._readers.clear()
        for handle in handles:
            _close_quietly(handle.conn)


    def change_path(self, path):
        with self.lock:
            _close_quietly(self.conn)
            self._path = path
            self._set_dirs(path)
            self._generation += 1
            self._close_readers()
            self.conn = init_db(path)
            self._upsert = {t: _build_upsert(self.conn, t, k) for t, k in _UPSERT_KEYS.items()}


    def close(self):
        with self.lock:
            self._close_readers()
            try:
                self.conn.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass
            _close_quietly(self.conn)


    def set_manga_aggregate(self, muuid: str, params: str, _json: str):
        with self._write() as conn:
            conn.execute(self._upsert["manga_aggregate"], (muuid, params, _json))


    def get_manga_aggragate(self, muuid: str, params: str) -> Optional[dict]:
        row = self._fetchone("SELECT json FROM manga_aggregate WHERE muuid = ? AND fetch_params = ?",
                             (muuid, params))
        if row:
            return json.loads(row[0])
        return None


    def is_chapter_downloaded(self, cuuid):
        return self._fetchone("SELECT 1 FROM page_files WHERE cuuid = ? LIMIT 1", (cuuid,)) is not None


    def add_read_record(self, muuid, cuuid):
        with self._write() as conn:
            conn.execute("INSERT INTO chapters_read (muuid, cuuid) VALUES (?, ?)", (muuid, cuuid))


    def remove_read_record(self, muuid, cuuid):
        with self._write() as conn:
            conn.execute("DELETE FROM chapters_read WHERE muuid = ? AND cuuid = ?", (muuid, cuuid))


    def remove_manga_read_records(self, muuid):
        with self._write() as conn:
            conn.execute("DELETE FROM chapters_read WHERE muuid = ?", (muuid,))


    def add_manga_read_records(self, muuid):
        chapters = [(muuid, chapter[0]) for chapter in self.get_downloaded_chapters(muuid)]
        if not chapters:
            return
        with self._write() as conn:
            conn.executemany("INSERT OR IGNORE INTO chapters_read (muuid, cuuid) VALUES (?, ?)", chapters)


    def get_manga_read_chapters(self, muuid):
        rows = self._fetchall("SELECT cuuid FROM chapters_read WHERE muuid = ?", (muuid,))
        if rows:
            return [row[0] for row in rows]
        return None


    def get_chapter_read_status(self, cuuid):
        return self._fetchone("SELECT cuuid FROM chapters_read WHERE cuuid = ? LIMIT 1", (cuuid,))


    def get_chapter_attribute(self, identifier: ChapterIdentifier) -> Optional[ChapterAttributes]:
        row = self._fetchone("SELECT * FROM chapter_attributes WHERE cuuid = ?", (identifier,))
        if row:
            return ChapterAttributes(*row[2:])
        return None


    def get_chapter_attribute_raw(self, identifier: ChapterIdentifier) -> Optional[ChapterAttributes]:
        # Returns the raw fetch. Because the raw fetch returns muuid and cuuid which can be usefull
        return self._fetchone("SELECT * FROM chapter_attributes WHERE cuuid = ?", (identifier,))


    def set_chapter_attributes(self, identifier: MangaIdentifier, chapters: List[Chapter]) -> None:
        chapter_rows = [
            (chapter.id, chapter.type,
             json.dumps([asdict(relationship) for relationship in chapter.relationships]))
            for chapter in chapters
        ]
        attribute_rows = [[chapter.id, identifier] + list(asdict(chapter.attributes).values())
                          for chapter in chapters]
        if not chapter_rows:
            return
        with self._write() as conn:
            conn.executemany(self._upsert["chapters"], chapter_rows)
            conn.executemany(self._upsert["chapter_attributes"], attribute_rows)


    def get_user_and_groups(self, cuuids: List[str]) -> Optional[List[dict]]:
        if not cuuids:
            return None

        rows = self._fetchall(
            "SELECT cuuid, relationships FROM chapters "
            "WHERE cuuid IN (SELECT value FROM json_each(?))",
            (json.dumps(list(cuuids)),),
        )
        if not rows:
            return None

        result = {}
        for cuuid, relationships_json in rows:
            user = None
            group = None
            for relationship in json.loads(relationships_json):
                if relationship["type"] == "scanlation_group" and relationship["attributes"] is not None:
                    group = relationship["attributes"] | {"id": relationship["id"]}
                if relationship["type"] == "user" and relationship["attributes"] is not None:
                    user = relationship["attributes"] | {"id": relationship["id"]}
            result[cuuid] = {"user": user, "scanlation_group": group}
        return result


    def get_chapter_list(self, identifier: MangaIdentifier) -> Optional[List[ChapterAttributes]]:
        rows = self._fetchall("SELECT * FROM chapter_attributes WHERE muuid = ?", (identifier,))
        if rows:
            return [ChapterAttributes(*row[2:]) for row in rows]
        return None


    def get_downloaded_chapters(self, identifier: MangaIdentifier):
        return self._fetchall(
            """
            SELECT ca.cuuid, ca.title, ca.volume, ca.chapter
            FROM chapter_attributes ca
            WHERE ca.muuid = ?
              AND ca.pages = (SELECT COUNT(*) FROM page_files pf WHERE pf.cuuid = ca.cuuid)
            """,
            (identifier,),
        )


    def chapter_to_manga_identifier(self, identifier: ChapterIdentifier) -> Optional[MangaIdentifier]:
        row = self._fetchone("SELECT muuid FROM chapter_attributes WHERE cuuid = ?", (identifier,))
        if not row:
            return None
        return row[0]


    def get_next_prev(self, muuid: MangaIdentifier, target_cuuid: ChapterIdentifier, feed: ChapterList) -> Optional[tuple]:
        downloaded = {row[0] for row in self.get_downloaded_chapters(muuid)}
        if not downloaded:
            return None, None

        in_order_downloaded = [chapter.id for chapter in feed.data if chapter.id in downloaded]

        index = in_order_downloaded.index(target_cuuid)
        prev = in_order_downloaded[index - 1] if index > 0 else None
        _next = in_order_downloaded[index + 1] if index < len(in_order_downloaded) - 1 else None
        return prev, _next


    def set_manga_attributes(self, manga: Manga):
        data = [manga.id]
        for value in asdict(manga.attributes).values():
            if isinstance(value, (dict, list)):
                data.append(json.dumps(value))
            else:
                data.append(value)
        with self._write() as conn:
            conn.execute(self._upsert["manga_attributes"], data)


    def get_manga_attributes(self, identifier: MangaIdentifier) -> Optional[MangaAttributes]:
        row = self._fetchone("SELECT * FROM manga_attributes WHERE muuid = ?", (identifier,))
        if row:
            return from_database_row(MangaAttributes, row[1:])
        return None


    def all_manga_in_db(self) -> Optional[List[str]]:
        rows = self._fetchall("SELECT muuid, title, altTitles, description FROM manga_attributes")
        if rows:
            return rows
        return None


    def delete_manga(self, muuid: MangaIdentifier) -> bool:
        try:
            with self._write() as conn:
                cuuids = [row[0] for row in
                          conn.execute("SELECT cuuid FROM chapter_attributes WHERE muuid = ?", (muuid,))]
                conn.execute(
                    "DELETE FROM page_files "
                    "WHERE cuuid IN (SELECT cuuid FROM chapter_attributes WHERE muuid = ?)",
                    (muuid,),
                )
            # Files are removed only after the database commit. If this is interrupted, the worst
            # case is some leftover files; the database never points at images that don't exist.
            for cuuid in cuuids:
                shutil.rmtree(self._chapter_dir(cuuid), ignore_errors=True)
            return True
        except Exception as e:
            print(f"error: {e}")
            return False


    def set_chapter_page(self, page, content, cuuid) -> None:
        self.set_chapter_pages([(page, content, cuuid)])

    def set_chapter_pages(self, batch: List[Tuple[int, bytes, str]]):
        if not batch:
            return
        rows = []
        for page, content, cuuid in batch:
            file_name = _write_file_atomic(self._chapter_dir(cuuid), f"{int(page):04d}", content)
            rows.append((cuuid, page, file_name, len(content)))
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO page_files (cuuid, page_number, file_name, size) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (cuuid, page_number) DO UPDATE "
                "SET file_name = excluded.file_name, size = excluded.size",
                rows)


    def get_manga_job(self, identifier: MangaIdentifier) -> MangaDownloadJobInDatabase:
        mdj = MangaDownloadJobInDatabase({}, {})
        rows = self._fetchall(
            """
            SELECT ca.cuuid, ca.pages, pf.page_number
            FROM chapter_attributes ca
            LEFT JOIN page_files pf ON pf.cuuid = ca.cuuid
            WHERE ca.muuid = ?
            """,
            (identifier,),
        )
        for cuuid, pages, page_number in rows:
            mdj.records[cuuid] = pages
            if page_number is not None:
                mdj.pages_in_db.setdefault(cuuid, []).append(page_number)
        return mdj


    def get_page_path(self, identifier: ChapterIdentifier, page: int) -> Optional[str]:
        """Path of a page image on disk, e.g. to send it with a web framework's file response."""
        row = self._fetchone("SELECT file_name FROM page_files WHERE cuuid = ? AND page_number = ?",
                             (identifier, page))
        return None if row is None else os.path.join(self._chapter_dir(identifier), row[0])


    def get_page(self, identifier: str, page: int) -> Optional[bytes]:
        path = self.get_page_path(identifier, page)
        return None if path is None else _read_file(path)


    def get_pages(self, identifier: ChapterIdentifier):
        rows = self._fetchall("SELECT page_number, file_name FROM page_files WHERE cuuid = ? ORDER BY page_number",
                              (identifier,))
        directory = self._chapter_dir(identifier)
        pages = []
        for page_number, file_name in rows:
            data = _read_file(os.path.join(directory, file_name))
            if data is not None:
                pages.append((page_number, data))
        return pages or None


    def get_cover_art(self, identifier: MangaIdentifier, size=COVER_ART_MAX_SIZE, size_any=False) -> Optional[bytes]:
        if size_any:
            row = self._fetchone("SELECT file_name FROM cover_files WHERE muuid = ? LIMIT 1", (identifier,))
        else:
            row = self._fetchone("SELECT file_name FROM cover_files WHERE muuid = ? AND size = ?",
                                 (identifier, size))
        if not row:
            return None
        return _read_file(os.path.join(self._cover_dir(identifier), row[0]))


    def set_cover_art(self, identifier: MangaIdentifier, size: int, content: bytes) -> None:
        assert size in {COVER_ART_MAX_SIZE, COVER_ART_256_SIZE, COVER_ART_512_SIZE}, "Unsupported cover art size"
        file_name = _write_file_atomic(self._cover_dir(identifier), str(size), content)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO cover_files (muuid, size, file_name) VALUES (?, ?, ?) "
                "ON CONFLICT (muuid, size) DO UPDATE SET file_name = excluded.file_name",
                (identifier, size, file_name))


    def get_latest_chapters(self) -> Optional[List[LatestChapter]]:
        rows = self._fetchall("SELECT * FROM latest_chapter")
        if rows:
            return [LatestChapter(*row) for row in rows]
        return None


    def get_latest_chapter(self, muuid: str) -> Optional[LatestChapter]:
        row = self._fetchone("SELECT * FROM latest_chapter WHERE muuid = ?", (muuid,))
        if row:
            return LatestChapter(*row)
        return None


    def set_latest_chapter(self, chapter: LatestChapter) -> None:
        data = list(asdict(chapter).values())
        with self._write() as conn:
            conn.execute(self._upsert["latest_chapter"], data)


    def set_manga_feed(self, identifier: MangaIdentifier, feed: ChapterList) -> None:
        try:
            feed_blob = json.dumps([asdict(chapter) for chapter in feed.data])
        except Exception as e:
            print(f"error: Could not serialize feed into string {e}")
            return

        with self._write() as conn:
            conn.execute(self._upsert["manga_feed"], (identifier, feed_blob))


    def get_manga_feed(self, identifier) -> Optional[ChapterList]:
        row = self._fetchone("SELECT feed FROM manga_feed WHERE muuid = ?", (identifier,))
        if not row:
            return None
        return from_database_row(ChapterList, ("", "", row[0], 0, 0, 0))