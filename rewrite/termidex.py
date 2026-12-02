from __future__ import annotations

import argparse
import base64
import importlib.util
import io
import json
import locale
import math
import os
import queue
import re
import struct
import sys
import textwrap
import threading
import time
import traceback
import unicodedata
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    import curses
except ImportError:
    print("Termidex needs curses. On Windows install it with: pip install windows-curses")
    raise SystemExit(1)

from rewrite.backend.connection import MangaDownloadJob, MangaDownloader
from rewrite.backend.schemas import COVER_ART_256_SIZE, MangaIdentifier, ChapterIdentifier
from rewrite.backend.utils import get_relationships

CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.IGNORECASE)
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(map(char_width, text))


def clip(text: str, width: int) -> str:
    """Cuts text to `width` terminal cells, ending with an ellipsis when something was cut"""
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        w = char_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def pad(text: str, width: int, align: str = "left") -> str:
    text = clip(text, width)
    gap = " " * max(0, width - text_width(text))
    return gap + text if align == "right" else text + gap


def single_line(text) -> str:
    return " ".join(CONTROL_RE.sub(" ", str(text or "")).split())


def clean_description(text) -> str:
    """MangaDex descriptions are markdown, strip what does not read well in a terminal"""
    text = str(text or "").replace("\r", "")
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?m)^\s*[-*_]{3,}\s*$", "", text)
    text = CONTROL_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def wrap_text(text: str, width: int) -> List[str]:
    lines: List[str] = []
    for paragraph in text.split("\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            if lines and lines[-1]:
                lines.append("")
            continue
        lines.extend(clip(line, width) for line in textwrap.wrap(paragraph, max(width, 1)))
    return lines


def chapter_label(volume, chapter, title=None) -> str:
    parts = []
    if volume and volume != "none":
        parts.append(f"Vol. {volume}")
    parts.append(f"Ch. {chapter}" if chapter else "Oneshot")
    label = " ".join(parts)
    title = single_line(title)
    return f"{label} – {title}" if title else label


def extract_uuid(text: str) -> Optional[str]:
    match = UUID_RE.search(text or "")
    return match.group(0).lower() if match else None


LEVEL_PREFIXES = {"Debug": "debug", "Info": "info", "Success": "ok", "Warning": "warn", "Error": "err",
                  "Critical": "err", "Traceback": "err"}


@dataclass
class LogLine:
    seq: int
    stamp: str
    level: str
    text: str


class LogStore:
    def __init__(self, capacity: int = 5000):
        self.lines: deque = deque(maxlen=capacity)
        self.lock = threading.Lock()
        self.seq = 0

    def append(self, text: str, default_level: str):
        prefix = text.split(":", 1)[0].strip()
        level = LEVEL_PREFIXES.get(prefix, default_level)
        with self.lock:
            self.seq += 1
            self.lines.append(LogLine(self.seq, time.strftime("%H:%M:%S"), level, text))

    def snapshot(self) -> List[LogLine]:
        with self.lock:
            return list(self.lines)

    def since(self, seq: int) -> List[LogLine]:
        with self.lock:
            return [line for line in self.lines if line.seq > seq]

    def clear(self):
        with self.lock:
            self.lines.clear()


class LogWriter(io.TextIOBase):
    """File-like object that is put in place of sys.stdout / sys.stderr"""

    def __init__(self, store: LogStore, default_level: str):
        super().__init__()
        self.store = store
        self.default_level = default_level
        self.partial = ""
        self.lock = threading.Lock()

    def writable(self):
        return True

    def write(self, text):
        text = ANSI_RE.sub("", str(text))
        with self.lock:
            *done, self.partial = (self.partial + text).split("\n")
        for line in done:
            line = line.rstrip()
            if line.strip():
                self.store.append(line, self.default_level)
        return len(text)

    def flush(self):
        pass


STATUS_STYLES = {"ongoing": "ok", "completed": "info", "hiatus": "warn", "cancelled": "err"}


class TuiState:
    """Small json file with what only termidex needs: reading progress and reader settings per manga"""
    PATH = "termidex.json"  # next to settings.json, main() runs in the rewrite folder
    READER_DEFAULTS = {"fit": "page", "direction": "ltr", "spread": False}

    def __init__(self, path: Optional[str] = None):
        self.path = path or self.PATH
        self.dirty = False
        self.saved_at = 0.0
        try:
            with open(self.path, encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, ValueError):
            data = {}
        self.data: dict = data if isinstance(data, dict) else {}
        self.data.setdefault("manga", {})

    def _manga(self, muuid: str) -> dict:
        return self.data["manga"].setdefault(muuid, {})

    def progress(self, muuid: str) -> Optional[dict]:
        """{"cuuid", "page", "pages"} of the chapter that was read last"""
        progress = self.data["manga"].get(muuid, {}).get("progress")
        return progress if isinstance(progress, dict) and progress.get("cuuid") else None

    def unfinished(self, muuid: str, cuuid: Optional[str] = None) -> Optional[dict]:
        """The progress when the last read chapter was left in the middle"""
        progress = self.progress(muuid)
        if progress is None or (cuuid and progress["cuuid"] != cuuid):
            return None
        return progress if 1 < progress.get("page", 1) < progress.get("pages", 0) else None

    def set_progress(self, muuid: str, cuuid: str, page: int, pages: int):
        manga = self._manga(muuid)
        previous = manga.get("progress") or {}
        if (previous.get("cuuid"), previous.get("page"), previous.get("pages")) != (cuuid, page, pages):
            manga["progress"] = {"cuuid": cuuid, "page": page, "pages": pages, "at": time.time()}
            self.dirty = True

    def last_read(self, muuid: str) -> float:
        return (self.progress(muuid) or {}).get("at", 0.0)

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value):
        if self.data.get(key) != value:
            self.data[key] = value
            self.dirty = True

    def reader(self, muuid: str) -> dict:
        return {**self.READER_DEFAULTS, **self.data["manga"].get(muuid, {}).get("reader", {})}

    def set_reader(self, muuid: str, key: str, value):
        self._manga(muuid).setdefault("reader", {})[key] = value
        self.dirty = True

    def save(self, force: bool = False):
        """Writes at most every two seconds unless forced, page turns should not hit the disk every time"""
        if not self.dirty or (not force and time.time() - self.saved_at < 2):
            return
        temporary = self.path + ".tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as file:
                json.dump(self.data, file, indent=1)
            os.replace(temporary, self.path)
            self.dirty = False
        except OSError as e:
            print(f"Warning: could not save {self.path}: {e}", file=sys.stderr)
        self.saved_at = time.time()


@dataclass
class MangaSummary:
    muuid: str
    title: str
    description: str = ""
    status: Optional[str] = None
    year: Optional[int] = None
    rating: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    authors: List[str] = field(default_factory=list)
    downloaded: int = 0
    read: int = 0
    in_library: bool = False
    updated: str = ""  # when the newest chapter came out, from the downloader

    @property
    def unread(self) -> int:
        return max(0, self.downloaded - self.read)


@dataclass
class ChapterRow:
    id: str
    volume: Optional[str]
    chapter: Optional[str]
    title: Optional[str]
    group: str
    local: bool
    read: bool
    published: str = ""

    @property
    def label(self) -> str:
        parts = []
        if self.volume and self.volume != "none":
            parts.append(f"Vol. {self.volume}")
        parts.append(f"Ch. {self.chapter}" if self.chapter else "Oneshot")
        return " ".join(parts)

    def sort_key(self):
        def number(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return -1.0

        # chapters without a volume are usually the newest ones that were not collected into a volume yet
        volume = number(self.volume) if self.volume and self.volume != "none" else math.inf
        return volume, number(self.chapter)


def summary_from_attributes(repo, muuid: str, attributes) -> MangaSummary:
    return MangaSummary(
        muuid=muuid,
        title=single_line(repo.localize(attributes.title, attributes.altTitles)) or muuid,
        description=clean_description(repo.localize(attributes.description)),
        status=attributes.status,
        year=attributes.year,
        rating=attributes.contentRating,
        tags=[single_line(repo.localize(tag.attributes.name)) for tag in attributes.tags],
    )


def library_ids(repo) -> set:
    return {row[0] for row in repo.database.all_manga_in_db() or [] if repo.database.get_downloaded_chapters(row[0])}


def load_library(repo) -> List[MangaSummary]:
    entries = []
    updated = {latest.muuid: latest.updatedAt or "" for latest in repo.database.get_latest_chapters() or []}
    for muuid, title, alt_titles, description in repo.database.all_manga_in_db() or []:
        downloaded = repo.database.get_downloaded_chapters(muuid)
        if not downloaded:
            continue
        try:
            attributes = repo.database.get_manga_attributes(muuid)
        except Exception:
            attributes = None
        if attributes is not None:
            entry = summary_from_attributes(repo, muuid, attributes)
        else:
            try:
                title = json.loads(title)
            except (TypeError, json.JSONDecodeError):
                pass
            name = title if isinstance(title, str) else repo.localize(title, json.loads(alt_titles))
            entry = MangaSummary(muuid, single_line(name) or muuid,
                                 clean_description(repo.localize(json.loads(description))))
        read = set(repo.database.get_manga_read_chapters(muuid) or [])
        entry.downloaded = len(downloaded)
        entry.read = len({row[0] for row in downloaded} & read)
        entry.in_library = True
        entry.updated = updated.get(muuid, "")
        entries.append(entry)
    entries.sort(key=lambda e: e.title.casefold())
    return entries


def summary_from_search(manga: dict, in_library: bool) -> MangaSummary:
    attributes = manga["attributes"]
    return MangaSummary(
        muuid=manga["id"],
        title=single_line(attributes.get("title")) or manga["id"],
        description=clean_description(attributes.get("description")),
        status=attributes.get("status"),
        year=attributes.get("year"),
        rating=attributes.get("contentRating"),
        tags=[single_line(tag["attributes"]["name"]) for tag in attributes.get("tags", []) if tag["attributes"]["name"]],
        authors=list(dict.fromkeys(person["name"] for person in attributes.get("authors", []) +
                                   attributes.get("artists", []))),
        in_library=in_library,
    )


def load_chapters(repo, muuid: str, online: bool = True) -> Tuple[List[ChapterRow], bool]:
    feed = repo.get_manga_feed(muuid, force_latest=True) if online else None
    offline = feed is None
    if feed is None:
        feed = repo.get_manga_feed(muuid)

    downloaded = {row[0]: row for row in repo.database.get_downloaded_chapters(muuid) or []}
    read = set(repo.database.get_manga_read_chapters(muuid) or [])

    rows, seen = [], set()
    for chapter in feed.data if feed else []:
        attributes = chapter.attributes
        groups = get_relationships(chapter.relationships, "scanlation_group") or []
        group = groups[0].attributes.get("name", "") if groups and groups[0].attributes else ""
        rows.append(ChapterRow(chapter.id, attributes.volume, attributes.chapter, attributes.title, single_line(group),
                               chapter.id in downloaded, chapter.id in read, (attributes.readableAt or "")[:10]))
        seen.add(chapter.id)

    # chapters that were downloaded but are no longer in the feed (other language, removed, ...)
    groups = repo.database.get_user_and_groups([cuuid for cuuid in downloaded if cuuid not in seen]) or {}
    for cuuid, title, volume, chapter_no in downloaded.values():
        if cuuid in seen:
            continue
        group = (groups.get(cuuid, {}).get("scanlation_group") or {}).get("name", "")
        rows.append(ChapterRow(cuuid, volume, chapter_no, title, single_line(group), True, cuuid in read))

    rows.sort(key=ChapterRow.sort_key, reverse=True)
    return rows, offline


def queue_manga(repo, muuid: str) -> str:
    """Adds the whole manga to the download queue (the same as the web ui download button)"""
    working = repo.downloader.currently_working_on
    if working and working["id"] == muuid:
        return "Already downloading"
    if any(job.identifier == muuid for job in repo.downloader.queue.snapshot()):
        return "Already in the queue"
    chapter_list = repo.get_chapter_list(muuid)
    if chapter_list is None:
        raise RuntimeError("could not fetch the chapter list")
    attributes = repo.get_manga_attributes(muuid)
    if attributes is None:
        raise RuntimeError("could not fetch the manga")
    repo.downloader.queue.put(
        MangaDownloadJob(muuid, attributes, chapter_list, repo.database.get_manga_job(muuid), repo.settings))
    return "Added to the download queue"


def set_read(repo, muuid: str, cuuid: str, state: bool):
    has_record = repo.database.get_chapter_read_status(cuuid)
    if state and has_record is None:
        repo.database.add_read_record(muuid, cuuid)
    elif not state and has_record:
        repo.database.remove_read_record(muuid, cuuid)


def download_chapter(repo, muuid: str, cuuid: str):
    if not repo.database.is_chapter_downloaded(cuuid) and not repo.download_chapter(muuid, cuuid):
        raise RuntimeError("could not download the chapter")


def disk_usage(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path, followlinks=True):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def format_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def time_ago(stamp: Optional[str]) -> str:
    if not stamp:
        return ""
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp[:10]
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = max(0, (datetime.now(timezone.utc) - moment).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            if unit == "d" and seconds >= 30 * 86400:
                return moment.strftime("%Y-%m-%d")
            return f"{int(seconds // size)}{unit} ago"
    return "just now"


@dataclass
class UpdateRow:
    muuid: str
    manga: str
    chapter: ChapterRow
    when: str
    same_manga: bool = False  # the row above is the same manga, its title is not repeated


def load_updates(repo, library: bool, limit: int, offset: int) -> Tuple[List[UpdateRow], int]:
    """New chapters of the synced library (needs MangaDex credentials) or of all of MangaDex"""
    if library:
        feed = repo.get_updates(limit, offset)
        if feed is None:
            # the sync list is created on the first sync, the web ui does that when the library is opened
            repo.sync_libraries()
            feed = repo.get_updates(limit, offset)
    else:
        feed = repo.get_latest_updated_chapters()
    if feed is None:
        raise RuntimeError("MangaDex did not answer")

    titles: Dict[str, str] = {}
    rows: List[UpdateRow] = []
    for chapter in feed.data:
        mangas = get_relationships(chapter.relationships, "manga") or []
        if not mangas:
            continue
        muuid = mangas[0].id
        if muuid not in titles:
            attributes = mangas[0].attributes
            title = repo.localize(attributes.get("title"), attributes.get("altTitles")) if attributes else None
            if not title:
                local = repo.get_manga_attributes(muuid, local_only=True)
                title = repo.localize(local.title, local.altTitles) if local else None
            titles[muuid] = single_line(title) or muuid
        attributes = chapter.attributes
        groups = get_relationships(chapter.relationships, "scanlation_group") or []
        group = groups[0].attributes.get("name", "") if groups and groups[0].attributes else ""
        row = ChapterRow(chapter.id, attributes.volume, attributes.chapter, attributes.title, single_line(group),
                         bool(repo.database.is_chapter_downloaded(chapter.id)),
                         bool(repo.database.get_chapter_read_status(chapter.id)), (attributes.readableAt or "")[:10])
        rows.append(UpdateRow(muuid, titles[muuid], row, attributes.readableAt or attributes.updatedAt or "",
                              same_manga=bool(rows) and rows[-1].muuid == muuid))
    return rows, feed.total


def read_chapter(view: "View", muuid: str, cuuid: str, manga_title: str, label: str, local: bool,
                 on_downloaded: Optional[Callable[[], None]] = None):
    """Opens the reader, downloading the chapter first when it is not local. `view.opening` is the chapter
    being fetched (for the spinner), only one chapter per view is fetched at a time.
    A chapter that was left in the middle opens at that page"""
    app = view.app
    unfinished = app.state.unfinished(muuid, cuuid)
    page = unfinished["page"] if unfinished else 1
    if local:
        app.push(ReaderView(app, muuid, cuuid, manga_title, page))
        return
    if view.opening:
        app.toast("Already fetching a chapter", "warn")
        return
    view.opening = cuuid

    def done(_):
        view.opening = None
        if on_downloaded is not None:
            on_downloaded()
        if app.view is view:
            app.push(ReaderView(app, muuid, cuuid, manga_title, page))

    def failed(err):
        view.opening = None
        app.toast(f"Could not download {label}: {err}", "err")

    app.tasks.run(f"Fetching {label}", lambda: download_chapter(view.repo, muuid, cuuid), done, failed)



class Theme:
    # style name -> (256 color fg, 8 color fg, extra attributes)
    STYLES = {
        "text": (-1, -1, 0),
        "bold": (-1, -1, curses.A_BOLD),
        "accent": (75, curses.COLOR_CYAN, curses.A_BOLD),
        "dim": (244, -1, 0),
        "ok": (114, curses.COLOR_GREEN, 0),
        "warn": (179, curses.COLOR_YELLOW, 0),
        "err": (203, curses.COLOR_RED, 0),
        "info": (110, curses.COLOR_BLUE, 0),
    }
    SELECTED_BG = 237
    # name -> 256 color overrides: style foregrounds plus "selected", "chip" and "brand" backgrounds
    PALETTES = {
        "default": {},
        "light": {"accent": 25, "dim": 243, "ok": 28, "warn": 130, "err": 160, "info": 25, "selected": 253,
                  "chip": 25, "brand": 133, "chip_fg": 231},
        "contrast": {"accent": 51, "dim": 250, "ok": 46, "warn": 226, "err": 196, "info": 81, "selected": 240,
                     "chip": 51, "brand": 213},
        "mono": None,
    }

    def __init__(self, name: str = "default"):
        self.attrs: Dict[Tuple[str, bool], int] = {}
        self.chip = curses.A_REVERSE | curses.A_BOLD
        self.brand = curses.A_REVERSE | curses.A_BOLD
        self.name = name if name in self.PALETTES else "default"

    def setup(self, name: Optional[str] = None):
        if name is not None:
            self.name = name if name in self.PALETTES else "default"
        palette = self.PALETTES[self.name]
        if not curses.has_colors() or palette is None:
            self._monochrome()
            return
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        rich = curses.COLORS >= 256
        selected_bg = palette.get("selected", self.SELECTED_BG) if rich else curses.COLOR_BLUE
        pair = 1
        for name, (fg256, fg8, extra) in self.STYLES.items():
            fg = palette.get(name, fg256) if rich else fg8
            if name == "dim" and not rich:
                extra |= curses.A_DIM
            for selected in (False, True):
                try:
                    curses.init_pair(pair, fg, selected_bg if selected else background)
                    self.attrs[name, selected] = curses.color_pair(pair) | extra
                except curses.error:
                    self.attrs[name, selected] = extra | (curses.A_REVERSE if selected else 0)
                pair += 1
        try:
            chip_fg = palette.get("chip_fg", 16) if rich else curses.COLOR_BLACK
            curses.init_pair(pair, chip_fg, palette.get("chip", 75) if rich else curses.COLOR_CYAN)
            self.chip = curses.color_pair(pair) | curses.A_BOLD
            curses.init_pair(pair + 1, chip_fg, palette.get("brand", 176) if rich else curses.COLOR_MAGENTA)
            self.brand = curses.color_pair(pair + 1) | curses.A_BOLD
        except curses.error:
            pass

    def _monochrome(self):
        self.chip = self.brand = curses.A_REVERSE | curses.A_BOLD
        for name, (_, _, extra) in self.STYLES.items():
            if name == "dim":
                extra = curses.A_DIM
            self.attrs[name, False] = extra
            self.attrs[name, True] = extra | curses.A_REVERSE

    def __call__(self, style: str, selected: bool = False) -> int:
        return self.attrs.get((style, selected), 0)


Segment = Tuple[str, str]  # (text, style)


def put(win, y: int, x: int, text: str, attr: int = 0, width: Optional[int] = None) -> int:
    """Writes clipped text, returns the number of cells written. Never raises on the screen edge"""
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return 0
    limit = max_x - x if width is None else min(width, max_x - x)
    text = clip(text, limit)
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass  # writing into the bottom right cell raises even though it works
    return text_width(text)


def put_segments(win, y: int, x: int, segments: Sequence[Segment], theme: Theme, width: int,
                 selected: bool = False) -> int:
    used = 0
    for text, style in segments:
        if used >= width:
            break
        used += put(win, y, x + used, text, theme(style, selected), width - used)
    return used


def draw_box(win, y: int, x: int, h: int, w: int, attr: int, title: str = ""):
    if h < 2 or w < 2:
        return
    put(win, y, x, "╭" + "─" * (w - 2) + "╮", attr)
    for row in range(1, h - 1):
        put(win, y + row, x, "│" + " " * (w - 2) + "│", attr)
    put(win, y + h - 1, x, "╰" + "─" * (w - 2) + "╯", attr)
    if title:
        put(win, y, x + 2, f" {title} ", attr | curses.A_BOLD, w - 4)


def draw_bar(win, y: int, x: int, w: int, fraction: float, theme: Theme):
    fraction = min(max(fraction, 0.0), 1.0)
    filled = int(round(w * fraction))
    put(win, y, x, "━" * filled, theme("accent"))
    put(win, y, x + filled, "─" * (w - filled), theme("dim"))


def center_text(win, y: int, x: int, w: int, text: str, attr: int):
    text = clip(text, w)
    put(win, y, x + max(0, (w - text_width(text)) // 2), text, attr)


SPECIAL_KEYS = {
    curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN", curses.KEY_LEFT: "LEFT", curses.KEY_RIGHT: "RIGHT",
    curses.KEY_PPAGE: "PGUP", curses.KEY_NPAGE: "PGDN", curses.KEY_HOME: "HOME", curses.KEY_END: "END",
    curses.KEY_ENTER: "ENTER", curses.KEY_BACKSPACE: "BACKSPACE", curses.KEY_DC: "DEL", curses.KEY_BTAB: "BTAB",
    curses.KEY_RESIZE: "RESIZE", curses.KEY_MOUSE: "MOUSE",
}
CHAR_KEYS = {"\n": "ENTER", "\r": "ENTER", "\x1b": "ESC", "\x7f": "BACKSPACE", "\x08": "BACKSPACE", "\t": "TAB"}


def normalize_key(raw) -> Optional[str]:
    if isinstance(raw, int):
        return SPECIAL_KEYS.get(raw)
    if raw in CHAR_KEYS:
        return CHAR_KEYS[raw]
    if len(raw) == 1 and ord(raw) < 32:
        return "^" + chr(ord(raw) + 64)
    return raw


class LineInput:
    def __init__(self, text: str = "", placeholder: str = ""):
        self.text = text
        self.cursor = len(text)
        self.placeholder = placeholder

    def set(self, text: str):
        self.text = text
        self.cursor = len(text)

    def handle(self, key: str) -> Optional[str]:
        if key == "ENTER":
            return "submit"
        if key == "ESC":
            return "cancel"
        if key == "BACKSPACE":
            if self.cursor:
                self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
                self.cursor -= 1
            return "edit"
        if key in ("DEL", "^D"):
            self.text = self.text[:self.cursor] + self.text[self.cursor + 1:]
            return "edit"
        if key == "^U":
            self.text, self.cursor = self.text[self.cursor:], 0
            return "edit"
        if key == "^W":
            start = self.text[:self.cursor].rstrip().rfind(" ") + 1
            self.text, self.cursor = self.text[:start] + self.text[self.cursor:], start
            return "edit"
        if key == "LEFT":
            self.cursor = max(0, self.cursor - 1)
            return "move"
        if key == "RIGHT":
            self.cursor = min(len(self.text), self.cursor + 1)
            return "move"
        if key in ("HOME", "^A"):
            self.cursor = 0
            return "move"
        if key in ("END", "^E"):
            self.cursor = len(self.text)
            return "move"
        if len(key) == 1 and key.isprintable():
            self.text = self.text[:self.cursor] + key + self.text[self.cursor:]
            self.cursor += 1
            return "edit"
        return None

    def draw(self, win, y: int, x: int, width: int, theme: Theme, ghost: str = "") -> Tuple[int, int]:
        """Draws the input and returns the screen position of the cursor"""
        if not self.text and self.placeholder:
            put(win, y, x, self.placeholder, theme("dim"), width)
            return y, x
        start = 0
        while text_width(self.text[start:self.cursor]) >= width - 1 and start < self.cursor:
            start += 1
        shown = self.text[start:]
        used = put(win, y, x, shown, theme("text"), width)
        if ghost and self.cursor == len(self.text):
            put(win, y, x + used, ghost, theme("dim"), width - used)
        return y, x + text_width(self.text[start:self.cursor])


DRAWN_LISTS: List["ListView"] = []  # lists drawn in the current frame, for mouse clicks


class ListView:
    def __init__(self):
        self.items: list = []
        self.index = 0
        self.top = 0
        self.height = 1
        self.rect = (0, 0, 0, 0)  # y, x, h, w of the last draw

    def row_at(self, y: int, x: int) -> Optional[int]:
        top, left, h, w = self.rect
        if top <= y < top + h and left <= x < left + w and self.top + y - top < len(self.items):
            return self.top + y - top
        return None

    @property
    def selected(self):
        return self.items[self.index] if 0 <= self.index < len(self.items) else None

    def set_items(self, items, key: Optional[Callable] = None):
        previous = self.selected
        self.items = list(items)
        if key is not None and previous is not None:
            wanted = key(previous)
            for i, item in enumerate(self.items):
                if key(item) == wanted:
                    self.index = i
                    break
        self.index = min(max(self.index, 0), max(len(self.items) - 1, 0))

    def select(self, index: int):
        self.index = min(max(index, 0), max(len(self.items) - 1, 0))

    def handle_key(self, key: str) -> bool:
        moves = {"UP": -1, "k": -1, "DOWN": 1, "j": 1, "PGUP": -max(self.height - 1, 1),
                 "PGDN": max(self.height - 1, 1)}
        if key in moves:
            self.select(self.index + moves[key])
        elif key in ("HOME", "g"):
            self.select(0)
        elif key in ("END", "G"):
            self.select(len(self.items) - 1)
        else:
            return False
        return True

    def draw(self, win, y: int, x: int, h: int, w: int, theme: Theme,
             render: Callable[[object, int], Sequence[Segment]]):
        self.height = max(h, 1)
        self.rect = (y, x, h, w)
        DRAWN_LISTS.append(self)
        if self.index < self.top:
            self.top = self.index
        if self.index >= self.top + h:
            self.top = self.index - h + 1
        self.top = max(0, min(self.top, len(self.items) - h))
        scrollbar = len(self.items) > h
        row_w = w - 1 if scrollbar else w
        for row in range(min(h, len(self.items) - self.top)):
            i = self.top + row
            selected = i == self.index
            if selected:
                put(win, y + row, x, " " * row_w, theme("text", True))
                put(win, y + row, x, "▌", theme("accent", True))
            put_segments(win, y + row, x + 1, render(self.items[i], row_w - 2), theme, row_w - 2, selected)
        if scrollbar:
            thumb_h = max(1, h * h // len(self.items))
            thumb_y = (h - thumb_h) * self.top // max(1, len(self.items) - h)
            for row in range(h):
                is_thumb = thumb_y <= row < thumb_y + thumb_h
                put(win, y + row, x + w - 1, "┃" if is_thumb else "│", theme("accent" if is_thumb else "dim"))


class Tasks:
    """Runs blocking backend calls off the ui thread, callbacks are run back on the ui thread"""

    def __init__(self, app: "App"):
        self.app = app
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="termidex")
        self.done: "queue.SimpleQueue" = queue.SimpleQueue()
        self.active: Dict[int, str] = {}
        self.lock = threading.Lock()
        self.counter = 0

    def run(self, label: str, work: Callable, on_done: Optional[Callable] = None,
            on_error: Optional[Callable] = None) -> int:
        with self.lock:
            self.counter += 1
            task_id = self.counter
            self.active[task_id] = label

        def runner():
            try:
                self.done.put((task_id, on_done, work(), None, on_error))
            except Exception as e:  # reported on the ui thread
                for line in traceback.format_exc().splitlines():
                    print("Debug: " + line)
                self.done.put((task_id, None, None, e, on_error))

        self.pool.submit(runner)
        return task_id

    def relabel(self, task_id: int, label: str):
        """Changes the label of a running task, safe to call from the task itself"""
        with self.lock:
            if task_id in self.active:
                self.active[task_id] = label

    def drain(self):
        while True:
            try:
                task_id, on_done, result, err, on_error = self.done.get_nowait()
            except queue.Empty:
                return
            with self.lock:
                label = self.active.pop(task_id, "Task")
            if err is not None:
                if on_error:
                    on_error(err)
                else:
                    self.app.toast(f"{label} failed: {err}", "err")
            elif on_done:
                on_done(result)

    def busy(self) -> Optional[str]:
        with self.lock:
            labels = [label for label in self.active.values() if label]
        return labels[-1] if labels else None

    def shutdown(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


@dataclass
class PreparedImage:
    b64: bytes
    width: int
    height: int


FAILED = PreparedImage(b"", 0, 0)


def prepare_image(data: bytes, max_w: int, max_h: int, upscale: bool) -> PreparedImage:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        image = image.convert("RGB")
        scale = min(max_w / image.width, max_h / image.height)
        if not upscale:
            scale = min(scale, 1.0)
        size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
        if size != image.size:
            image = image.resize(size, Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, "PNG", compress_level=1)
    return PreparedImage(base64.standard_b64encode(buffer.getvalue()), size[0], size[1])


def encode_image(image) -> PreparedImage:
    buffer = io.BytesIO()
    image.save(buffer, "PNG", compress_level=1)
    return PreparedImage(base64.standard_b64encode(buffer.getvalue()), image.width, image.height)


class PageImages:
    """Decoded pages shared by the frame builders, so scrolling through a page does not decode it every time"""
    SIZE = 12

    def __init__(self, repo):
        self.repo = repo
        self.lock = threading.Lock()
        self.images: "OrderedDict[tuple, object]" = OrderedDict()
        self.sizes: Dict[tuple, Optional[Tuple[int, int]]] = {}

    def get(self, cuuid: str, page: int):
        key = (cuuid, page)
        with self.lock:
            if key in self.images:
                self.images.move_to_end(key)
                return self.images[key]
        from PIL import Image
        data = self.repo.database.get_page(cuuid, page)
        if not data:
            return None
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGB")
        with self.lock:
            self.images[key] = image
            self.sizes[key] = image.size
            while len(self.images) > self.SIZE:
                self.images.popitem(last=False)
        return image

    def size(self, cuuid: str, page: int) -> Optional[Tuple[int, int]]:
        """Width and height without decoding the image, only its header is read"""
        key = (cuuid, page)
        if key in self.sizes:
            return self.sizes[key]
        size = None
        path = self.repo.database.get_page_path(cuuid, page)
        if path:
            try:
                from PIL import Image
                with Image.open(path) as image:
                    size = image.size
            except Exception:
                size = None
        self.sizes[key] = size
        return size


def build_fit(pages: PageImages, cuuid: str, numbers: Sequence[int], gap: int = 8):
    """One page, or a spread of pages side by side, fitted into the area"""
    def build(max_w: int, max_h: int) -> PreparedImage:
        from PIL import Image
        images = [pages.get(cuuid, number) for number in numbers]
        if not images or any(image is None for image in images):
            return FAILED
        room_w = (max_w - gap * (len(images) - 1)) / len(images)
        scaled = []
        for image in images:
            scale = min(room_w / image.width, max_h / image.height)
            size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
            scaled.append(image.resize(size, Image.LANCZOS) if size != image.size else image)
        if len(scaled) == 1:
            return encode_image(scaled[0])
        canvas = Image.new("RGBA", (sum(i.width for i in scaled) + gap * (len(scaled) - 1),
                                    max(i.height for i in scaled)), (0, 0, 0, 0))
        x = 0
        for image in scaled:
            canvas.paste(image, (x, (canvas.height - image.height) // 2))
            x += image.width + gap
        return encode_image(canvas)

    return build


def build_strip(pages: PageImages, cuuid: str, page: int, last_page: int, offset_px: int, continuous: bool):
    """Pages scaled to the area width, starting `offset_px` into `page`. Continuous strips go on with the
    following pages (webtoon), otherwise the frame ends with the page"""
    def build(max_w: int, max_h: int) -> PreparedImage:
        from PIL import Image
        canvas = None
        y, number, skip = 0, page, offset_px
        while y < max_h and number <= last_page:
            image = pages.get(cuuid, number)
            if image is None:
                return FAILED
            height = max(1, round(image.height * max_w / image.width))
            if skip >= height:
                skip -= height
                number += 1
                continue
            scaled = image.resize((max_w, height), Image.LANCZOS) if (max_w, height) != image.size else image
            part = scaled.crop((0, skip, max_w, min(height, skip + max_h - y)))
            if canvas is None:
                canvas = Image.new("RGB", (max_w, max_h), (0, 0, 0))
            canvas.paste(part, (0, y))
            y += part.height
            skip = 0
            number += 1
            if not continuous:
                break
        if canvas is None:
            return FAILED
        return encode_image(canvas.crop((0, 0, max_w, y)) if y < max_h else canvas)

    return build


def write_all(fd: int, data: bytes):
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            time.sleep(0.001)
            continue
        view = view[written:]


class NoImages:
    """Used when the terminal can not draw images"""
    supported = False
    cell_w, cell_h = 8.0, 16.0

    def begin_frame(self, suppressed: bool):
        pass

    def show(self, *args, **kwargs):
        return "off", 0, 0

    def prefetch(self, *args, **kwargs):
        pass

    def show_built(self, *args, **kwargs):
        return "off", 0, 0

    def prefetch_built(self, *args, **kwargs):
        pass

    def end_frame(self):
        pass

    def invalidate(self):
        pass

    def shutdown(self):
        pass


class KittyImages:
    """
    Draws images with the kitty graphics protocol. Views declare the images they want each frame
    and only the difference to what is on the screen is sent to the terminal.
    """
    supported = True
    CACHE_SIZE = 32

    def __init__(self, fd: int):
        self.fd = fd
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="termidex-img")
        self.cache: "OrderedDict[tuple, PreparedImage]" = OrderedDict()
        self.pending: set = set()
        self.lock = threading.Lock()
        self.placed: Dict[tuple, int] = {}
        self.wanted: List[Tuple[tuple, PreparedImage]] = []
        self.next_id = 1
        self.dirty = True
        self.suppressed = False
        self.cell_w, self.cell_h = 8.0, 16.0
        self.update_cell_size()

    def update_cell_size(self):
        try:
            import fcntl
            import termios
            rows, cols, x_px, y_px = struct.unpack("HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, b"\0" * 8))
            if rows and cols and x_px and y_px:
                self.cell_w, self.cell_h = x_px / cols, y_px / rows
        except (ImportError, OSError):
            pass

    def invalidate(self):
        """The screen was cleared or resized, everything has to be placed again"""
        self.update_cell_size()
        self.dirty = True

    def begin_frame(self, suppressed: bool):
        self.wanted = []
        self.suppressed = suppressed

    def _key(self, key, h: int, w: int, upscale: bool) -> tuple:
        return key, int(w * self.cell_w), int(h * self.cell_h), upscale

    def _get(self, cache_key: tuple, loader: Callable[[], Optional[bytes]]) -> Optional[PreparedImage]:
        _, max_w, max_h, upscale = cache_key

        def build(width: int, height: int) -> PreparedImage:
            data = loader()
            return prepare_image(data, width, height, upscale) if data else FAILED

        return self._get_built(cache_key, build, max_w, max_h)

    def _get_built(self, cache_key: tuple, build: Callable[[int, int], PreparedImage], max_w: int,
                   max_h: int) -> Optional[PreparedImage]:
        with self.lock:
            if cache_key in self.cache:
                self.cache.move_to_end(cache_key)
                return self.cache[cache_key]
            if cache_key in self.pending:
                return None
            self.pending.add(cache_key)
        self.pool.submit(self._prepare, cache_key, build, max_w, max_h)
        return None

    def _prepare(self, cache_key: tuple, build, max_w: int, max_h: int):
        try:
            prepared = build(max_w, max_h)
        except Exception as e:
            print(f"Warning: could not prepare image {cache_key[0]}: {e}", file=sys.stderr)
            prepared = FAILED
        with self.lock:
            self.pending.discard(cache_key)
            self.cache[cache_key] = prepared
            while len(self.cache) > self.CACHE_SIZE:
                self.cache.popitem(last=False)

    def prefetch(self, key, loader, h: int, w: int, upscale: bool = True):
        self._get(self._key(key, h, w, upscale), loader)

    def show(self, key, loader, y: int, x: int, h: int, w: int, upscale: bool = True,
             align: str = "center") -> Tuple[str, int, int]:
        """Returns (state, rows, cols) - state is one of ready, loading, failed or off"""
        if self.suppressed or h <= 0 or w <= 0:
            return "off", 0, 0
        cache_key = self._key(key, h, w, upscale)
        prepared = self._get(cache_key, loader)
        if prepared is None:
            return "loading", 0, 0
        if prepared is FAILED:
            return "failed", 0, 0
        cols = min(w, math.ceil(prepared.width / self.cell_w))
        rows = min(h, math.ceil(prepared.height / self.cell_h))
        col = x + (w - cols) // 2 if align == "center" else x
        self.wanted.append(((cache_key, y, col), prepared))
        return "ready", rows, cols

    def _built_key(self, key, h: int, w: int) -> tuple:
        return ("built", key), int(w * self.cell_w), int(h * self.cell_h)

    def prefetch_built(self, key, build: Callable[[int, int], PreparedImage], h: int, w: int):
        if h > 0 and w > 0:
            cache_key = self._built_key(key, h, w)
            self._get_built(cache_key, build, cache_key[1], cache_key[2])

    def show_built(self, key, build: Callable[[int, int], PreparedImage], y: int, x: int, h: int, w: int,
                   align: str = "center") -> Tuple[str, int, int]:
        """Like show, but the image is made by `build(max_width_px, max_height_px)` on a worker thread.
        `key` must change whenever the result of build would"""
        if self.suppressed or h <= 0 or w <= 0:
            return "off", 0, 0
        cache_key = self._built_key(key, h, w)
        prepared = self._get_built(cache_key, build, cache_key[1], cache_key[2])
        if prepared is None:
            return "loading", 0, 0
        if prepared is FAILED:
            return "failed", 0, 0
        cols = min(w, math.ceil(prepared.width / self.cell_w))
        rows = min(h, math.ceil(prepared.height / self.cell_h))
        col = x + (w - cols) // 2 if align == "center" else x
        self.wanted.append(((cache_key, y, col), prepared))
        return "ready", rows, cols

    @staticmethod
    def _place(prepared: PreparedImage, image_id: int, row: int, col: int) -> bytes:
        out = bytearray(b"\x1b7")  # save the cursor so curses does not lose track of it
        out += f"\x1b[{row + 1};{col + 1}H".encode()
        data, size = prepared.b64, 4096
        for start in range(0, len(data), size):
            more = int(start + size < len(data))
            control = f"a=T,f=100,i={image_id},q=2,C=1,m={more}" if start == 0 else f"m={more},q=2"
            out += b"\x1b_G" + control.encode() + b";" + data[start:start + size] + b"\x1b\\"
        out += b"\x1b8"
        return bytes(out)

    def end_frame(self):
        out = bytearray()
        if self.dirty:
            out += b"\x1b_Ga=d,d=A,q=2\x1b\\"
            self.placed.clear()
            self.dirty = False
        placed = {}
        # new images go up before the old ones are removed, so flipping pages does not flash
        for signature, prepared in self.wanted:
            if signature in self.placed:
                placed[signature] = self.placed[signature]
                continue
            image_id = self.next_id
            self.next_id = self.next_id % 4_000_000_000 + 1
            out += self._place(prepared, image_id, signature[1], signature[2])
            placed[signature] = image_id
        for signature, image_id in self.placed.items():
            if signature not in placed:
                out += f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\".encode()
        self.placed = placed
        if out:
            write_all(self.fd, bytes(out))

    def shutdown(self):
        try:
            write_all(self.fd, b"\x1b_Ga=d,d=A,q=2\x1b\\")
        except OSError:
            pass
        self.pool.shutdown(wait=False, cancel_futures=True)


class WindowReader:
    """Separate pygame-ce window for terminals without image support"""

    def __init__(self):
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        import pygame
        self.pg = pygame
        self.screen = None
        self.shown = None
        self.surface = None

    @property
    def is_open(self) -> bool:
        return self.screen is not None

    def open(self, caption: str):
        pg = self.pg
        if self.screen is None:
            pg.display.init()
            height = int((pg.display.Info().current_h or 1100) * 0.85)
            self.screen = pg.display.set_mode((int(height * 0.72), height), pg.RESIZABLE)
            self.shown = None
        pg.display.set_caption(caption)

    def show(self, key, loader: Callable[[], Optional[bytes]]):
        if key == self.shown or self.screen is None:
            return
        self.shown = key
        data = loader()
        self.surface = None
        if data:
            try:
                from PIL import Image
                with Image.open(io.BytesIO(data)) as image:
                    image = image.convert("RGB")
                    self.surface = self.pg.image.frombytes(image.tobytes(), image.size, "RGB")
            except Exception:
                self.surface = self.pg.image.load(io.BytesIO(data))
        self.redraw()

    def redraw(self):
        if self.screen is None:
            return
        self.screen.fill((18, 18, 20))
        if self.surface is not None:
            sw, sh = self.screen.get_size()
            iw, ih = self.surface.get_size()
            scale = min(sw / iw, sh / ih)
            scaled = self.pg.transform.smoothscale(self.surface, (max(1, int(iw * scale)), max(1, int(ih * scale))))
            self.screen.blit(scaled, ((sw - scaled.get_width()) // 2, (sh - scaled.get_height()) // 2))
        self.pg.display.flip()

    def poll(self) -> List[str]:
        """Window events translated to termidex key names"""
        pg = self.pg
        keys = []
        names = {pg.K_RIGHT: "RIGHT", pg.K_LEFT: "LEFT", pg.K_UP: "UP", pg.K_DOWN: "DOWN", pg.K_ESCAPE: "ESC",
                 pg.K_PAGEUP: "PGUP", pg.K_PAGEDOWN: "PGDN", pg.K_HOME: "HOME", pg.K_END: "END",
                 pg.K_BACKSPACE: "BACKSPACE"}
        for event in pg.event.get():
            if event.type == pg.QUIT:
                keys.append("CLOSE")
            elif event.type in (pg.VIDEORESIZE, pg.WINDOWSIZECHANGED, pg.WINDOWEXPOSED):
                self.redraw()
            elif event.type == pg.KEYDOWN:
                if event.key in names:
                    keys.append(names[event.key])
                elif event.unicode and event.unicode.isprintable():
                    keys.append(event.unicode)
            elif event.type == pg.MOUSEBUTTONDOWN and event.button == 1:
                keys.append("LEFT" if event.pos[0] < self.screen.get_width() / 2 else "RIGHT")
            elif event.type == pg.MOUSEWHEEL:
                keys.append("RIGHT" if event.y < 0 else "LEFT")
        return keys

    def close(self):
        if self.screen is not None:
            self.pg.display.quit()
        self.screen = None
        self.shown = None
        self.surface = None


def detect_graphics(requested: str) -> str:
    has_pil = importlib.util.find_spec("PIL") is not None
    has_pygame = importlib.util.find_spec("pygame") is not None
    if requested == "kitty":
        return "kitty" if has_pil else "none"
    if requested == "window":
        return "window" if has_pygame else "none"
    if requested == "none":
        return "none"
    term = os.environ.get("TERM", "")
    program = os.environ.get("TERM_PROGRAM", "").lower()
    kitty_like = ("kitty" in term or "ghostty" in term or os.environ.get("KITTY_WINDOW_ID")
                  or program in ("ghostty", "wezterm") or os.environ.get("WEZTERM_PANE"))
    if kitty_like and has_pil and not os.environ.get("TMUX") and not term.startswith("screen"):
        return "kitty"
    return "window" if has_pygame else "none"


class View:
    title = ""
    tick_interval = 100
    wants_tab = False  # TAB and shift-TAB go to the view instead of switching screens

    def __init__(self, app: "App"):
        self.app = app
        self.shown = False

    @property
    def repo(self):
        return self.app.repo

    @property
    def theme(self) -> Theme:
        return self.app.theme

    def crumb(self) -> str:
        return self.title

    def status(self) -> List[Segment]:
        return []

    def hints(self) -> List[Tuple[str, str]]:
        return []

    def capturing_text(self) -> bool:
        return False

    def on_show(self):
        """Called the first time the view is on top"""

    def on_resume(self):
        """Called when a view above this one was closed"""

    def tick(self):
        pass

    def draw(self, win, y: int, x: int, h: int, w: int):
        pass

    def handle_key(self, key: str) -> bool:
        return False


def cover_loader(repo, muuid: str):
    return lambda: repo.get_cover_art(muuid, COVER_ART_256_SIZE, size_any=True)


def draw_manga_details(app: "App", win, y: int, x: int, h: int, w: int, manga: MangaSummary,
                       extra: Sequence[Segment] = ()):
    theme = app.theme
    images = app.images
    text_x, text_w, top = x, w, y

    cover_rows = 0
    if images.supported and w >= 40 and h >= 10:
        rows = min(16, max(8, h // 2))
        cols = min(w // 2, int(rows * images.cell_h / images.cell_w * 0.72) + 1)
        state, used_rows, used_cols = images.show(("cover", manga.muuid), cover_loader(app.repo, manga.muuid),
                                                  y, x, rows, cols, upscale=True, align="left")
        if state == "ready":
            cover_rows, cols = used_rows, used_cols
        else:
            cover_rows = rows
            draw_box(win, y, x, rows, cols, theme("dim"))
            center_text(win, y + rows // 2, x + 1, cols - 2, "loading…" if state == "loading" else "no cover",
                        theme("dim"))
        text_x, text_w = x + cols + 2, w - cols - 2

    row = top
    for line in wrap_text(manga.title, text_w)[:3]:
        put(win, row, text_x, line, theme("accent"))
        row += 1
    if manga.authors:
        put(win, row, text_x, ", ".join(manga.authors), theme("text"), text_w)
        row += 1
    row += 1

    meta: List[Segment] = []
    if manga.status:
        meta += [("● ", STATUS_STYLES.get(manga.status, "dim")), (manga.status.capitalize(), "text")]
    if manga.year:
        meta += [("  ·  ", "dim"), (str(manga.year), "text")]
    if manga.rating and manga.rating != "safe":
        meta += [("  ·  ", "dim"), (manga.rating, "warn")]
    if meta:
        put_segments(win, row, text_x, meta, theme, text_w)
        row += 1
    if extra:
        put_segments(win, row, text_x, extra, theme, text_w)
        row += 1
    if manga.downloaded:
        put_segments(win, row, text_x, [(f"{manga.read}", "ok"), (f" / {manga.downloaded} read", "dim")], theme, text_w)
        row += 1
        draw_bar(win, row, text_x, min(text_w, 30), manga.read / manga.downloaded, theme)
        row += 1
    if manga.tags:
        row += 1
        for line in wrap_text("  ".join(manga.tags), text_w)[:3]:
            put(win, row, text_x, line, theme("dim"))
            row += 1

    row = max(row, top + cover_rows) + 1
    for line in wrap_text(manga.description or "No description.", w):
        if row >= y + h:
            break
        put(win, row, x, line, theme("text" if manga.description else "dim"))
        row += 1


def split_panes(w: int, minimum: int = 90) -> Optional[int]:
    return max(34, int(w * 0.42)) if w >= minimum else None


def draw_divider(win, y: int, x: int, h: int, theme: Theme):
    for row in range(h):
        put(win, y + row, x, "│", theme("dim"))


LIBRARY_SORTS = (("title", "title"), ("read", "last read"), ("unread", "most unread"), ("updated", "newest chapter"))


class LibraryView(View):
    title = "Library"

    def __init__(self, app):
        super().__init__(app)
        self.list = ListView()
        self.marked: set = set()
        self.sort = app.state.get("library_sort", "title")
        if self.sort not in dict(LIBRARY_SORTS):
            self.sort = "title"
        self.entries: List[MangaSummary] = []
        self.filter: Optional[LineInput] = None
        self.filter_text = ""
        self.loading = False
        self.loaded = False
        self.reload_again = False
        self.disk_bytes: Optional[int] = None

    def on_show(self):
        self.load()
        self.app.tasks.run("", lambda: disk_usage(self.repo.database._pages_dir), self._measured,
                           lambda err: None)

    def _measured(self, size: int):
        self.disk_bytes = size

    def on_resume(self):
        self.load()

    def on_chapter_downloaded(self, muuid: str, cuuid: str):
        if self.shown:
            self.load()

    def load(self):
        if self.loading:
            # the running load may already be outdated, load once more when it finishes
            self.reload_again = True
            return
        self.loading, self.reload_again = True, False
        self.app.tasks.run("" if self.loaded else "Loading library", lambda: load_library(self.repo),
                           self._loaded, self._failed)

    def _loaded(self, entries):
        self.entries, self.loading, self.loaded = entries, False, True
        self.apply_filter()
        if self.reload_again:
            self.load()

    def _failed(self, err):
        self.loading = False
        self.app.toast(f"Could not load the library: {err}", "err")

    def apply_filter(self):
        query = self.filter_text.casefold().strip()
        items = [e for e in self.entries if query in e.title.casefold()] if query else list(self.entries)
        state = self.app.state
        if self.sort == "read":
            items.sort(key=lambda e: -state.last_read(e.muuid))
        elif self.sort == "unread":
            items.sort(key=lambda e: -e.unread)
        elif self.sort == "updated":
            items.sort(key=lambda e: e.updated, reverse=True)
        self.marked &= {e.muuid for e in self.entries}
        self.list.set_items(items, key=lambda e: e.muuid)

    def targets(self) -> List[MangaSummary]:
        """The marked manga, or the selected one when nothing is marked"""
        if self.marked:
            return [e for e in self.entries if e.muuid in self.marked]
        return [self.list.selected] if self.list.selected is not None else []

    def capturing_text(self):
        return self.filter is not None

    def status(self):
        if not self.loaded:
            return []
        unread = sum(1 for e in self.entries if e.unread)
        segments = [(f"by {dict(LIBRARY_SORTS)[self.sort]}", "dim"), ("  ·  ", "dim"),
                    (f"{len(self.entries)} manga", "dim")]
        if unread:
            segments += [("  ·  ", "dim"), (f"{unread} with unread chapters", "accent")]
        if self.marked:
            segments = [(f"{len(self.marked)} marked", "warn"), ("  ·  ", "dim")] + segments
        return segments

    def hints(self):
        if self.filter is not None:
            return [("⏎", "keep filter"), ("esc", "clear")]
        if self.marked:
            return [("space", "mark"), ("*", "all/none"), ("d", "update marked"), ("x", "delete marked"),
                    ("esc", "unmark")]
        return [("⏎", "open"), ("c", "continue reading"), ("/", "filter"), ("o", "sort"), ("space", "mark"),
                ("d", "update"), ("u", "update all"), ("x", "delete"), ("r", "reload")]

    def handle_key(self, key):
        if self.filter is not None:
            result = self.filter.handle(key)
            if result == "cancel":
                self.filter, self.filter_text = None, ""
                self.apply_filter()
            elif result == "submit":
                self.filter = None
            elif result == "edit":
                self.filter_text = self.filter.text
                self.apply_filter()
            elif key in ("UP", "DOWN", "PGUP", "PGDN"):
                self.list.handle_key(key)
            return True

        if key == "/":
            self.filter = LineInput(self.filter_text, "type to filter…")
            return True
        if key == "ESC" and self.marked:
            self.marked.clear()
            return True
        if key == "ESC" and self.filter_text:
            self.filter_text = ""
            self.apply_filter()
            return True
        if self.list.handle_key(key):
            return True
        entry: Optional[MangaSummary] = self.list.selected
        if key == "r":
            self.load()
            return True
        if key == "o":
            sorts = [name for name, _ in LIBRARY_SORTS]
            self.sort = sorts[(sorts.index(self.sort) + 1) % len(sorts)]
            self.app.state.set("library_sort", self.sort)
            self.apply_filter()
            self.list.select(0)
            return True
        if key == "*":
            shown = {e.muuid for e in self.list.items}
            self.marked = set() if shown <= self.marked else self.marked | shown
            return True
        if key == "u":
            self.app.update_library()
            return True
        if entry is None:
            return False
        if key in ("ENTER", "l", "RIGHT"):
            self.app.push(MangaView(self.app, entry.muuid, entry))
            return True
        if key == "c":
            self.app.push(MangaView(self.app, entry.muuid, entry, autostart=True))
            return True
        if key == " ":
            self.marked ^= {entry.muuid}
            self.list.select(self.list.index + 1)
            return True
        if key == "d":
            for target in self.targets():
                self.app.queue_download(target.muuid, target.title)
            self.marked.clear()
            return True
        if key == "x":
            targets = self.targets()
            name = f"“{clip(targets[0].title, 40)}”" if len(targets) == 1 else f"{len(targets)} manga"
            self.app.confirm(f"Delete the downloaded pages of {name}?", lambda: self._delete(targets))
            return True
        return False

    def _delete(self, targets: List[MangaSummary]):
        def work():
            failed = [e.title for e in targets if not self.repo.database.delete_manga(e.muuid)]
            if failed:
                raise RuntimeError("database error for " + ", ".join(failed))

        def done(_):
            self.app.toast(f"Deleted {targets[0].title}" if len(targets) == 1 else f"Deleted {len(targets)} manga",
                           "ok")
            self.marked.clear()
            self.load()

        self.app.tasks.run("Deleting", work, done)

    def render_row(self, entry: MangaSummary, width: int) -> List[Segment]:
        counter = f"{entry.read}/{entry.downloaded}"
        marker = ("● ", "accent") if entry.unread else ("  ", "dim")
        if entry.muuid in self.marked:
            marker = ("◼ ", "warn")
        return [marker, (pad(entry.title, width - len(counter) - 3), "bold" if entry.unread else "text"),
                (" " + counter, "ok" if not entry.unread else "dim")]

    def draw(self, win, y, x, h, w):
        theme = self.theme
        if not self.loaded:
            center_text(win, y + h // 2, x, w, "Loading library…", theme("dim"))
            return
        if not self.entries:
            center_text(win, y + h // 2 - 1, x, w, "Your library is empty", theme("bold"))
            center_text(win, y + h // 2 + 1, x, w, "Press 3 to search MangaDex, then d to download a manga",
                        theme("dim"))
            return

        list_w = split_panes(w) or w
        list_y, list_h = y, h
        if self.filter is not None or self.filter_text:
            put(win, y, x + 1, "/", theme("accent"))
            if self.filter is not None:
                self.app.cursor = self.filter.draw(win, y, x + 3, list_w - 4, theme)
            else:
                put(win, y, x + 3, self.filter_text, theme("text"), list_w - 4)
            list_y, list_h = y + 2, h - 2
        if not self.list.items:
            put(win, list_y, x + 2, "Nothing matches the filter", theme("dim"))
        stats = [(f"{sum(e.downloaded for e in self.entries):,} chapters", "dim"), ("  ·  ", "dim"),
                 (f"{sum(e.read for e in self.entries):,} read", "dim")]
        if self.disk_bytes is not None:
            stats += [("  ·  ", "dim"), (format_size(self.disk_bytes) + " on disk", "dim")]
        list_h -= 2
        put_segments(win, y + h - 1, x + 1, stats, theme, list_w - 2)
        self.list.draw(win, list_y, x, list_h, list_w, theme, self.render_row)

        if list_w < w and self.list.selected is not None:
            draw_divider(win, y, x + list_w + 1, h, theme)
            draw_manga_details(self.app, win, y, x + list_w + 3, h, w - list_w - 4, self.list.selected)


SEARCH_ORDERS = (("relevance.desc", "Relevance (with a title)"), ("followedCount.desc", "Most followed"),
                 ("rating.desc", "Best rated"), ("latestUploadedChapter.desc", "Latest upload"),
                 ("createdAt.desc", "Recently added"), ("title.asc", "Title A–Z"), ("year.desc", "Year, newest"))
SEARCH_CHOICES = (
    ("status[]", "Status", ("ongoing", "completed", "hiatus", "cancelled")),
    ("publicationDemographic[]", "Demographic", ("shounen", "shoujo", "seinen", "josei", "none")),
    ("contentRating[]", "Content rating  (none ticked: your settings)", ("safe", "suggestive", "erotica",
                                                                          "pornographic")),
)
TAG_GROUPS = (("genre", "Genres"), ("theme", "Themes"), ("format", "Format"), ("content", "Content warnings"))


@dataclass
class SearchFilters:
    order: str = ""  # "" = relevance when searching a title, most followed otherwise
    tags: Dict[str, str] = field(default_factory=dict)  # tag id -> "+" include / "-" exclude
    tag_names: Dict[str, str] = field(default_factory=dict)
    choices: Dict[str, set] = field(default_factory=dict)  # mangadex list param -> ticked values
    authors: Dict[str, str] = field(default_factory=dict)  # author id -> name
    available_only: bool = False

    def to_params(self, title: str, languages: Sequence[str]) -> dict:
        params: dict = {}
        if title:
            params["title"] = title
        included = [tag for tag, mode in self.tags.items() if mode == "+"]
        excluded = [tag for tag, mode in self.tags.items() if mode == "-"]
        if included:
            params["includedTags[]"] = included
        if excluded:
            params["excludedTags[]"] = excluded
        for key, values in self.choices.items():
            if values:
                params[key] = sorted(values)
        if len(self.authors) == 1:
            # matching the author or the artist is what people expect, mangadex allows that only for one person
            params["authorOrArtist"] = next(iter(self.authors))
        elif self.authors:
            params["authors[]"] = list(self.authors)
        if self.available_only:
            params["hasAvailableChapters"] = "true"
            if languages:
                params["availableTranslatedLanguage[]"] = list(languages)
        order = self.order or ("relevance.desc" if title else "followedCount.desc")
        if order.startswith("relevance") and not title:
            order = "followedCount.desc"  # mangadex rejects relevance without a title
        field_name, _, direction = order.partition(".")
        params[f"order[{field_name}]"] = direction
        return params

    def active(self) -> int:
        return (len(self.tags) + sum(len(values) for values in self.choices.values()) + len(self.authors) +
                int(self.available_only) + int(bool(self.order)))

    def summary(self) -> List[Segment]:
        segments: List[Segment] = []

        def add(text: str, style: str):
            if segments:
                segments.append(("  ", "dim"))
            segments.append((text, style))

        if self.order:
            add("↕ " + dict(SEARCH_ORDERS)[self.order], "accent")
        for tag, mode in self.tags.items():
            add(mode + self.tag_names.get(tag, tag), "ok" if mode == "+" else "err")
        for values in self.choices.values():
            for value in sorted(values):
                add(value, "text")
        for name in self.authors.values():
            add("✎ " + name, "text")
        if self.available_only:
            add("readable in your languages", "text")
        return segments


@dataclass
class FilterRow:
    kind: str  # header, order, choice, tag, available, author-find, author
    label: str
    key: str = ""
    value: str = ""


class FilterView(View):
    """Edits the SearchFilters of the search view, leaving the view runs the search again"""

    def __init__(self, app, filters: SearchFilters):
        super().__init__(app)
        self.filters = filters
        self.list = ListView()
        self.tags: Optional[dict] = None
        self.found_authors: Dict[str, str] = dict(filters.authors)
        self.find: Optional[LineInput] = None  # narrows the rows by their label
        self.find_text = ""
        self.author_input: Optional[LineInput] = None

    def crumb(self):
        return "Filters"

    def capturing_text(self):
        return self.find is not None or self.author_input is not None

    def on_show(self):
        self.rebuild()

        def failed(err):
            self.tags = {}
            self.app.toast(f"Could not load the tags: {err}", "err")

        self.app.tasks.run("Loading tags", self.repo.get_tags, self._tags_loaded, failed)

    def _tags_loaded(self, tags):
        self.tags = tags or {}
        for group in self.tags.values():
            for tag in group:
                self.filters.tag_names[tag["id"]] = tag["name"] or tag["id"]
        self.rebuild()

    def rows(self) -> List[FilterRow]:
        rows = [FilterRow("header", "Sort by")]
        rows += [FilterRow("order", label, value=value) for value, label in SEARCH_ORDERS]
        for key, title, values in SEARCH_CHOICES:
            rows.append(FilterRow("header", title))
            rows += [FilterRow("choice", value.capitalize(), key, value) for value in values]
        rows.append(FilterRow("header", "Chapters"))
        rows.append(FilterRow("available", "Only manga readable in your languages"))
        rows.append(FilterRow("header", "Authors and artists"))
        rows.append(FilterRow("author-find", "find an author…"))
        rows += [FilterRow("author", name, value=author) for author, name in self.found_authors.items()]
        if self.tags is None:
            rows.append(FilterRow("header", "Tags  (loading…)"))
        for group, title in TAG_GROUPS:
            if self.tags and self.tags.get(group):
                rows.append(FilterRow("header", title + "  (space: include → exclude → off)"))
                rows += [FilterRow("tag", tag["name"] or tag["id"], value=tag["id"]) for tag in self.tags[group]]

        query = self.find_text.casefold().strip()
        if not query:
            return rows
        # keep a header only when something under it matches
        narrowed, header = [], None
        for row in rows:
            if row.kind == "header":
                header = row
            elif query in row.label.casefold():
                if header is not None:
                    narrowed.append(header)
                    header = None
                narrowed.append(row)
        return narrowed

    def rebuild(self):
        self.list.set_items(self.rows(), key=lambda row: (row.kind, row.key, row.value, row.label))
        self.skip_headers(1)

    def skip_headers(self, direction: int):
        items = self.list.items
        index = self.list.index
        while 0 <= index < len(items) and items[index].kind == "header":
            index += direction
        if not 0 <= index < len(items):
            index = self.list.index
            while 0 <= index < len(items) and items[index].kind == "header":
                index -= direction
        self.list.select(index)

    def status(self):
        active = self.filters.active()
        return [(f"{active} active" if active else "no filters", "accent" if active else "dim")]

    def hints(self):
        if self.find is not None:
            return [("⏎", "keep"), ("esc", "clear")]
        if self.author_input is not None:
            return [("⏎", "find"), ("esc", "cancel")]
        return [("space", "toggle"), ("/", "find"), ("c", "clear all")]

    def toggle(self, row: FilterRow):
        filters = self.filters
        if row.kind == "order":
            filters.order = "" if filters.order == row.value else row.value
        elif row.kind == "choice":
            values = filters.choices.setdefault(row.key, set())
            values.symmetric_difference_update({row.value})
        elif row.kind == "tag":
            mode = {None: "+", "+": "-", "-": None}[filters.tags.get(row.value)]
            if mode:
                filters.tags[row.value] = mode
            else:
                filters.tags.pop(row.value, None)
        elif row.kind == "available":
            filters.available_only = not filters.available_only
        elif row.kind == "author":
            if row.value in filters.authors:
                del filters.authors[row.value]
            else:
                filters.authors[row.value] = row.label
        elif row.kind == "author-find":
            self.author_input = LineInput(placeholder="author or artist name")

    def find_authors(self, name: str):
        def work():
            found = self.repo.search_authors(name)
            if found is None:
                raise RuntimeError("MangaDex did not answer")
            return found

        def done(found):
            if not found:
                self.app.toast(f"No author called “{name}”", "warn")
                return
            # keep the ticked ones, replace the rest with the new results
            self.found_authors = {**self.filters.authors, **{a["id"]: single_line(a["name"]) for a in found}}
            self.rebuild()
            for i, row in enumerate(self.list.items):
                if row.kind == "author" and row.value == found[0]["id"]:
                    self.list.select(i)

        self.app.tasks.run(f"Finding “{name}”", work, done,
                           lambda err: self.app.toast(f"Could not search authors: {err}", "err"))

    def handle_key(self, key):
        if self.author_input is not None:
            result = self.author_input.handle(key)
            if result == "submit":
                name, self.author_input = self.author_input.text.strip(), None
                if name:
                    # the results would be hidden when they do not match the find text
                    self.find, self.find_text = None, ""
                    self.find_authors(name)
            elif result == "cancel":
                self.author_input = None
            return True
        if self.find is not None:
            result = self.find.handle(key)
            if result == "cancel":
                self.find, self.find_text = None, ""
                self.rebuild()
            elif result == "submit":
                self.find = None
            elif result == "edit":
                self.find_text = self.find.text
                self.list.select(0)
                self.rebuild()
            elif key in ("UP", "DOWN", "PGUP", "PGDN"):
                self.move(key)
            return True

        if key == "/":
            self.find = LineInput(self.find_text, "type to find a filter…")
            return True
        if key == "ESC" and self.find_text:
            self.find_text = ""
            self.rebuild()
            return True
        if key == "c":
            self.filters.order, self.filters.available_only = "", False
            self.filters.tags.clear()
            self.filters.choices.clear()
            self.filters.authors.clear()
            self.app.toast("Filters cleared", "ok")
            return True
        if self.move(key):
            return True
        row: Optional[FilterRow] = self.list.selected
        if row is not None and key in (" ", "ENTER", "x"):
            self.toggle(row)
            return True
        return False

    def move(self, key: str) -> bool:
        before = self.list.index
        if not self.list.handle_key(key):
            return False
        self.skip_headers(1 if self.list.index >= before else -1)
        return True

    def render_row(self, row: FilterRow, width: int) -> List[Segment]:
        filters = self.filters
        if row.kind == "header":
            return [(row.label, "accent")]
        if row.kind == "order":
            on = filters.order == row.value
            return [("  (•) " if on else "  ( ) ", "accent" if on else "dim"), (row.label, "bold" if on else "text")]
        if row.kind == "tag":
            mode = filters.tags.get(row.value)
            mark = {"+": ("  [+] ", "ok"), "-": ("  [−] ", "err")}.get(mode, ("  [ ] ", "dim"))
            return [mark, (row.label, {"+": "ok", "-": "err"}.get(mode, "text"))]
        if row.kind == "author-find":
            return [("  ⌕ ", "accent"), (row.label, "dim")]
        if row.kind == "choice":
            on = row.value in filters.choices.get(row.key, ())
        elif row.kind == "available":
            on = filters.available_only
        else:
            on = row.value in filters.authors
        return [("  [x] " if on else "  [ ] ", "accent" if on else "dim"), (row.label, "bold" if on else "text")]

    def draw(self, win, y, x, h, w):
        theme = self.theme
        top = y
        if self.find is not None or self.find_text:
            put(win, y, x + 1, "/", theme("accent"))
            if self.find is not None:
                self.app.cursor = self.find.draw(win, y, x + 3, w - 4, theme)
            else:
                put(win, y, x + 3, self.find_text, theme("text"), w - 4)
            top += 2
        if self.author_input is not None:
            put(win, top, x + 1, "author ", theme("accent"))
            self.app.cursor = self.author_input.draw(win, top, x + 8, w - 9, theme)
            top += 2
        list_w = min(w, 70)
        if not self.list.items:
            put(win, top, x + 2, "Nothing matches", theme("dim"))
        self.list.draw(win, top, x, y + h - top, list_w, theme, self.render_row)
        if w - list_w > 24:
            draw_divider(win, y, x + list_w + 1, h, theme)
            put_segments(win, y, x + list_w + 3, [("Active", "accent"), ("   esc searches with these", "dim")],
                         theme, w - list_w - 4)
            summary = self.filters.summary() or [("nothing – every manga matches", "dim")]
            line, used, row_y = [], 0, y + 2
            room = w - list_w - 4
            for text, style in summary:
                if text.strip() and used + text_width(text) > room and line:
                    put_segments(win, row_y, x + list_w + 3, line, theme, room)
                    line, used, row_y = [], 0, row_y + 1
                    if row_y >= y + h:
                        break
                if not line and not text.strip():
                    continue
                line.append((text, style))
                used += text_width(text)
            if line and row_y < y + h:
                put_segments(win, row_y, x + list_w + 3, line, theme, room)


class SearchView(View):
    title = "Search"
    LIMIT = 30

    def __init__(self, app):
        super().__init__(app)
        self.input = LineInput(placeholder="Search MangaDex – empty search lists everything matching the filters")
        self.focus = False
        self.list = ListView()
        self.query: Optional[str] = None  # None while showing the popular new titles
        self.offset = 0
        self.total = 0
        self.loading = False
        self.filters = SearchFilters()
        self.filters_before: Optional[dict] = None

    @property
    def languages(self) -> List[str]:
        return self.repo.settings.web_client.translatedLanguage or []

    def capturing_text(self):
        return self.focus

    def on_show(self):
        if self.query is None and not self.list.items:
            self.popular()

    def on_resume(self):
        if self.filters_before is not None and self.filters.to_params("", self.languages) != self.filters_before:
            self.search(self.input.text.strip())
        self.filters_before = None

    def popular(self):
        if self.app.offline:
            self.focus = True
            return
        self.loading, self.query = True, None

        def work():
            result = self.repo.connection.get_popular_new_titles()
            if result is None:
                raise RuntimeError("MangaDex did not answer")
            local = library_ids(self.repo)
            items = [summary_from_search(self.repo.localize_manga(manga), manga.id in local) for manga in result.data]
            return {"total": len(items)}, items

        def failed(err):
            self._failed(err)
            self.focus = True

        self.app.tasks.run("Loading popular new titles", work, self._done, failed)

    def search(self, query: str, offset: int = 0):
        self.input.set(query)
        if self.app.offline:
            self.focus = False
            self.app.toast("Searching needs the internet – termidex was started with --offline", "warn")
            return
        self.query, self.offset, self.loading, self.focus = query, max(0, offset), True, False
        params = {"limit": self.LIMIT, "offset": self.offset, **self.filters.to_params(query, self.languages)}

        def work():
            result = self.repo.search_manga(params)
            if result is None:
                raise RuntimeError("MangaDex did not answer")
            local = library_ids(self.repo)
            return result, [summary_from_search(manga, manga["id"] in local) for manga in result["data"]]

        self.app.tasks.run(f"Searching “{query}”" if query else "Searching", work, self._done, self._failed)

    def _done(self, payload):
        result, items = payload
        self.loading = False
        self.total = result["total"]
        self.list.set_items(items)
        self.list.select(0)

    def _failed(self, err):
        self.loading = False
        self.app.toast(f"Search failed: {err}", "err")

    def status(self):
        if self.loading:
            return []
        if self.query is None:
            return [("popular new titles this month", "dim")] if self.list.items else []
        if not self.total:
            return [("no results", "dim")]
        page, pages = self.offset // self.LIMIT + 1, math.ceil(min(self.total, 10_000) / self.LIMIT)
        return [(f"{self.total:,} results", "dim"), ("  ·  ", "dim"), (f"page {page}/{pages}", "dim")]

    def hints(self):
        if self.focus:
            return [("⏎", "search"), ("↓", "results"), ("esc", "leave")]
        return [("⏎", "open"), ("/", "search"), ("f", "filters"), ("d", "download"), ("[ ]", "page"),
                ("p", "popular")]

    def handle_key(self, key):
        if self.focus:
            result = self.input.handle(key)
            if result == "submit":
                self.search(self.input.text.strip())
            elif result == "cancel" or (key == "DOWN" and self.list.items):
                self.focus = False
            return True
        if key in ("/", "i", "s"):
            self.focus = True
            return True
        if key == "f":
            self.filters_before = self.filters.to_params("", self.languages)
            self.app.push(FilterView(self.app, self.filters))
            return True
        if key == "p":
            self.input.set("")
            self.popular()
            return True
        if key in ("UP", "k") and self.list.index == 0:
            self.focus = True
            return True
        if self.list.handle_key(key):
            return True
        if key == "]" and self.query is not None and self.offset + self.LIMIT < min(self.total, 10_000):
            self.search(self.query, self.offset + self.LIMIT)
            return True
        if key == "[" and self.query is not None and self.offset > 0:
            self.search(self.query, self.offset - self.LIMIT)
            return True
        manga: Optional[MangaSummary] = self.list.selected
        if manga is None:
            return False
        if key in ("ENTER", "l", "RIGHT"):
            self.app.push(MangaView(self.app, manga.muuid, manga))
            return True
        if key == "d":
            self.app.queue_download(manga.muuid, manga.title)
            return True
        return False

    def render_row(self, manga: MangaSummary, width: int) -> List[Segment]:
        right = str(manga.year or "")
        marker = ("◆ ", "ok") if manga.in_library else ("  ", "dim")
        return [marker, (pad(manga.title, width - 8), "text"), (pad(right, 6, "right"), "dim")]

    def draw(self, win, y, x, h, w):
        theme = self.theme
        box_w = min(w, 100)
        draw_box(win, y, x, 3, box_w, theme("accent" if self.focus else "dim"))
        put(win, y + 1, x + 2, "⌕", theme("accent"))
        if self.focus:
            self.app.cursor = self.input.draw(win, y + 1, x + 4, box_w - 6, theme)
        elif self.query is None:
            put(win, y + 1, x + 4, "popular new titles – press / to search", theme("dim"), box_w - 6)
        else:
            put(win, y + 1, x + 4, self.input.text or "everything", theme("text"), box_w - 6)

        body_y, body_h = y + 4, h - 4
        summary = self.filters.summary()
        if summary:
            put_segments(win, y + 3, x + 1, [("f ", "accent")] + summary, theme, w - 2)
            body_y, body_h = y + 5, h - 5
        if self.loading:
            center_text(win, body_y + body_h // 2, x, w, "Searching…", theme("dim"))
            return
        if self.query is None and not self.list.items:
            lines = ["Type a title and press enter, or press f for filters.", "",
                     "◆ marks manga that are already in your library"]
            for i, line in enumerate(lines):
                center_text(win, body_y + body_h // 2 - 1 + i, x, w, line, theme("dim"))
            return
        if not self.list.items:
            center_text(win, body_y + body_h // 2, x, w, "Nothing found", theme("dim"))
            return
        list_w = split_panes(w) or w
        self.list.draw(win, body_y, x, body_h, list_w, theme, self.render_row)
        if list_w < w and self.list.selected is not None:
            draw_divider(win, body_y, x + list_w + 1, body_h, theme)
            draw_manga_details(self.app, win, body_y, x + list_w + 3, body_h, w - list_w - 4, self.list.selected)


class UpdatesView(View):
    title = "Updates"
    LIMIT = 50

    def __init__(self, app):
        super().__init__(app)
        self.list = ListView()
        self.library: Optional[bool] = None  # None: the library feed when signed in, otherwise all of MangaDex
        self.authenticated = False
        self.offset = 0
        self.total = 0
        self.loading = False
        self.loaded = False
        self.opening: Optional[str] = None

    def on_show(self):
        self.load()

    def on_resume(self):
        self.refresh_local_state()

    def on_chapter_downloaded(self, muuid: str, cuuid: str):
        for update in self.list.items:
            if update.chapter.id == cuuid:
                update.chapter.local = True

    def load(self, offset: int = 0):
        if self.loading:
            return
        if self.app.offline:
            self.loaded = True
            return
        self.loading = True
        wanted, limit = self.library, self.LIMIT

        def work():
            authenticated = self.repo.is_authenticated()
            library = authenticated if wanted is None else wanted and authenticated
            rows, total = load_updates(self.repo, library, limit, offset)
            return authenticated, library, offset, rows, total

        self.app.tasks.run("Loading updates", work, self._loaded, self._failed)

    def _loaded(self, payload):
        self.authenticated, self.library, self.offset, rows, self.total = payload
        self.loading, self.loaded = False, True
        self.list.set_items(rows)
        self.list.select(0)

    def _failed(self, err):
        self.loading = False
        self.loaded = True
        self.app.toast(f"Could not load updates: {err}", "err")

    def refresh_local_state(self):
        database = self.repo.database
        for update in self.list.items:
            update.chapter.local = bool(database.is_chapter_downloaded(update.chapter.id))
            update.chapter.read = bool(database.get_chapter_read_status(update.chapter.id))

    @property
    def pages(self) -> int:
        return max(1, math.ceil(min(self.total, 10_000) / self.LIMIT)) if self.library else 1

    def status(self):
        if not self.loaded or self.loading:
            return []
        source = ("your library", "accent") if self.library else ("all of MangaDex", "accent")
        segments = [source, ("  ·  ", "dim"), (f"{len(self.list.items)} chapters", "dim")]
        if self.pages > 1:
            segments += [("  ·  ", "dim"), (f"page {self.offset // self.LIMIT + 1}/{self.pages}", "dim")]
        return segments

    def hints(self):
        hints = [("⏎", "read"), ("o", "open manga"), ("m", "read/unread"), ("d", "download manga"),
                 ("a", "library/all"), ("r", "reload")]
        if self.pages > 1:
            hints.append(("[ ]", "page"))
        return hints

    def handle_key(self, key):
        if self.list.handle_key(key):
            return True
        if key == "r":
            self.load(self.offset)
            return True
        if key == "a":
            if not self.authenticated:
                self.app.toast("Updates of your library need a MangaDex login (:login)", "warn")
                return True
            self.library = not self.library
            self.load()
            return True
        if key == "]" and self.offset // self.LIMIT + 1 < self.pages:
            self.load(self.offset + self.LIMIT)
            return True
        if key == "[" and self.offset > 0:
            self.load(max(0, self.offset - self.LIMIT))
            return True
        update: Optional[UpdateRow] = self.list.selected
        if update is None:
            return False
        if key in ("ENTER", "l", "RIGHT"):
            def downloaded():
                update.chapter.local = True

            read_chapter(self, update.muuid, update.chapter.id, update.manga, update.chapter.label,
                         update.chapter.local, downloaded)
            return True
        if key == "o":
            self.app.push(MangaView(self.app, update.muuid, MangaSummary(update.muuid, update.manga)))
            return True
        if key == "d":
            self.app.queue_download(update.muuid, update.manga)
            return True
        if key == "m":
            chapter = update.chapter
            chapter.read = not chapter.read
            set_read(self.repo, update.muuid, chapter.id, chapter.read)
            self.list.select(self.list.index + 1)
            return True
        return False

    def render_row(self, update: UpdateRow, width: int) -> List[Segment]:
        chapter = update.chapter
        mark = ("✓ ", "dim") if chapter.read else ("● ", "accent")
        if self.opening == chapter.id:
            mark = (SPINNER[int(time.time() * 10) % len(SPINNER)] + " ", "accent")
        manga_w = min(40, max(12, width * 2 // 7))
        label_w = 16
        age_w = 12
        group_w = min(22, width // 5) if width > 100 else 0
        title_w = max(0, width - 2 - manga_w - 1 - label_w - group_w - age_w - 3)
        style = "dim" if chapter.read else "text"
        manga = ("" if update.same_manga else update.manga, "dim" if chapter.read else "bold")
        segments = [mark, (pad(manga[0], manga_w), manga[1]), (" ", "dim"),
                    (pad(chapter.label, label_w), style), (pad(single_line(chapter.title), title_w), style)]
        if group_w:
            segments.append((pad(chapter.group, group_w, "right"), "dim"))
        segments += [(pad(time_ago(update.when), age_w, "right"), "dim"), ("  ↓" if chapter.local else "   ", "ok")]
        return segments

    def draw(self, win, y, x, h, w):
        theme = self.theme
        if not self.loaded:
            center_text(win, y + h // 2, x, w, "Loading updates…", theme("dim"))
            return
        if not self.list.items:
            text = "Updates need the internet – termidex was started with --offline" if self.app.offline else \
                "Loading updates…" if self.loading else "No new chapters"
            center_text(win, y + h // 2, x, w, text, theme("dim"))
            return
        put_segments(win, y, x + 1, [("✓", "dim"), (" read  ", "dim"), ("●", "accent"), (" unread  ", "dim"),
                                     ("↓", "ok"), (" downloaded", "dim")], theme, w - 2)
        if not self.authenticated:
            note = "showing all of MangaDex – :login to see your library"
            put(win, y, x + w - min(text_width(note), w // 2) - 1, note, theme("dim"), w // 2)
        self.list.draw(win, y + 2, x, h - 2, w, theme, self.render_row)


class MangaView(View):
    def __init__(self, app, muuid: str, summary: Optional[MangaSummary] = None, autostart: bool = False):
        super().__init__(app)
        self.autostart = autostart  # continue reading as soon as the chapters are loaded
        self.marked: set = set()
        self.downloading: set = set()  # chapters waiting in a D batch
        self.muuid = muuid
        self.summary = summary or MangaSummary(muuid, "…")
        self.rows: List[ChapterRow] = []
        self.list = ListView()
        self.ascending = False
        self.loading = True
        self.offline = False
        self.opening: Optional[str] = None

    def crumb(self):
        return self.summary.title

    def on_show(self):
        self.load(online=True)

    def on_resume(self):
        self.refresh_local_state()

    def on_chapter_downloaded(self, muuid: str, cuuid: str):
        if muuid == self.muuid:
            self.refresh_local_state()

    def load(self, online: bool = True):
        self.loading = True

        def work():
            attributes = self.repo.get_manga_attributes(self.muuid)
            rows, offline = load_chapters(self.repo, self.muuid, online)
            return attributes, rows, offline

        self.app.tasks.run("Loading chapters", work, self._loaded, self._failed)

    def _loaded(self, payload):
        attributes, rows, offline = payload
        if attributes is not None:
            fresh = summary_from_attributes(self.repo, self.muuid, attributes)
            fresh.authors = self.summary.authors
            self.summary = fresh
        self.rows, self.offline, self.loading = rows, offline, False
        self.update_counts()
        self.refresh_list()
        if self.list.index == 0 and not self.ascending:
            self.select_continue()
        if self.autostart:
            self.autostart = False
            self.continue_reading()

    def _failed(self, err):
        self.loading = False
        self.app.toast(f"Could not load chapters: {err}", "err")

    def refresh_local_state(self):
        downloaded = {row[0] for row in self.repo.database.get_downloaded_chapters(self.muuid) or []}
        read = set(self.repo.database.get_manga_read_chapters(self.muuid) or [])
        for row in self.rows:
            row.local, row.read = row.id in downloaded, row.id in read
        self.update_counts()

    def update_counts(self):
        local = [row for row in self.rows if row.local]
        self.summary.downloaded = len(local)
        self.summary.read = sum(1 for row in local if row.read)

    def refresh_list(self):
        rows = list(reversed(self.rows)) if self.ascending else self.rows
        self.list.set_items(rows, key=lambda row: row.id)

    def next_unread(self) -> Optional[ChapterRow]:
        oldest_first = list(reversed(self.rows))
        last_read = max((i for i, row in enumerate(oldest_first) if row.read), default=-1)
        for row in oldest_first[last_read + 1:]:
            if not row.read:
                return row
        return None

    def select_continue(self) -> Optional[ChapterRow]:
        unfinished = self.app.state.unfinished(self.muuid)
        row = next((row for row in self.rows if unfinished and row.id == unfinished["cuuid"]), None)
        row = row or self.next_unread()
        if row is not None:
            self.list.select(self.list.items.index(row))
        return row

    def status(self):
        segments: List[Segment] = [(f"{len(self.marked)} marked", "warn"), ("  ·  ", "dim")] if self.marked else []
        if self.offline:
            segments += [("offline – cached chapters", "warn"), ("  ·  ", "dim")]
        if self.rows:
            segments += [(f"{len(self.rows)} chapters", "dim"), ("  ·  ", "dim"),
                         (f"{self.summary.downloaded} downloaded", "dim")]
        return segments

    def hints(self):
        if self.marked:
            return [("space", "mark"), ("*", "all/none"), ("m", "read/unread marked"), ("D", "download marked"),
                    ("esc", "unmark")]
        return [("⏎", "read"), ("c", "continue"), ("m", "read/unread"), ("M", "all"), ("space", "mark"),
                ("D", "download chapter"), ("d", "download all"), ("s", "sort"), ("R", "similar"), ("r", "refresh")]

    def targets(self) -> List[ChapterRow]:
        if self.marked:
            return [row for row in self.rows if row.id in self.marked]
        return [self.list.selected] if self.list.selected is not None else []

    def download_chapters(self, rows: List[ChapterRow]):
        rows = [row for row in rows if not row.local and row.id not in self.downloading]
        if not rows:
            self.app.toast("Already downloaded", "info")
            return
        self.downloading |= {row.id for row in rows}
        app, repo, muuid = self.app, self.repo, self.muuid
        task: List[int] = []

        def work():
            failed = 0
            for i, row in enumerate(rows):
                app.tasks.relabel(task[0], f"Downloading {i + 1}/{len(rows)} chapters")
                try:
                    download_chapter(repo, muuid, row.id)
                    app.post(lambda cuuid=row.id: app.chapter_downloaded(muuid, cuuid))
                except Exception:
                    failed += 1
                finally:
                    app.post(lambda cuuid=row.id: self.downloading.discard(cuuid))
            return failed

        def done(failed):
            if failed:
                app.toast(f"{failed} of {len(rows)} chapters could not be downloaded", "warn")
            else:
                app.toast(f"Downloaded {len(rows)} chapter" + ("s" if len(rows) > 1 else ""), "ok")

        task.append(app.tasks.run(f"Downloading {len(rows)} chapters", work, done))
        self.marked.clear()

    def handle_key(self, key):
        if self.list.handle_key(key):
            return True
        if key == "ESC" and self.marked:
            self.marked.clear()
            return True
        if key == "*":
            shown = {row.id for row in self.rows}
            self.marked = set() if shown <= self.marked else shown
            return True
        if key == " " and self.list.selected is not None:
            self.marked ^= {self.list.selected.id}
            self.list.select(self.list.index + 1)
            return True
        if key == "D":
            self.download_chapters(self.targets())
            return True
        if key == "m" and self.marked:
            rows = self.targets()
            state = not all(row.read for row in rows)
            for row in rows:
                row.read = state
                set_read(self.repo, self.muuid, row.id, state)
            self.update_counts()
            self.marked.clear()
            self.app.toast(f"Marked {len(rows)} chapters as " + ("read" if state else "unread"), "ok")
            return True
        if key == "r":
            self.load(online=True)
            return True
        if key == "s":
            self.ascending = not self.ascending
            self.refresh_list()
            return True
        if key == "d":
            self.app.queue_download(self.muuid, self.summary.title)
            return True
        if key == "R":
            muuid, repo = self.muuid, self.repo
            self.app.push(MangaListView(
                self.app, "Similar", "Finding similar manga",
                lambda: [(manga, f"{score:.0%}") for manga, score in load_recommendations(repo, muuid)],
                "MangaDex has no recommendations for this manga"))
            return True
        if key == "c":
            self.continue_reading()
            return True
        if key == "M" and self.rows:
            state = not all(row.read for row in self.rows)
            rows = list(self.rows)

            def work():
                for row in rows:
                    set_read(self.repo, self.muuid, row.id, state)

            def done(_):
                self.refresh_local_state()
                self.app.toast("Marked everything as read" if state else "Marked everything as unread", "ok")

            for row in rows:
                row.read = state
            self.update_counts()
            self.app.tasks.run("Saving read status", work, done)
            return True
        row: Optional[ChapterRow] = self.list.selected
        if row is None:
            return False
        if key in ("ENTER", "l", "RIGHT"):
            self.read(row)
            return True
        if key == "m":
            row.read = not row.read
            set_read(self.repo, self.muuid, row.id, row.read)
            self.update_counts()
            self.list.select(self.list.index + 1)
            return True
        return False

    def continue_reading(self):
        row = self.select_continue()
        if row is None:
            self.app.toast("You are all caught up", "ok")
        else:
            self.read(row)

    def read(self, row: ChapterRow):
        def downloaded():
            row.local = True
            self.update_counts()

        read_chapter(self, self.muuid, row.id, self.summary.title, row.label, row.local, downloaded)

    def render_row(self, row: ChapterRow, width: int) -> List[Segment]:
        read_mark = ("✓ ", "dim") if row.read else ("● ", "accent")
        if row.id in self.marked:
            read_mark = ("◼ ", "warn")
        if self.opening == row.id or row.id in self.downloading:
            read_mark = (SPINNER[int(time.time() * 10) % len(SPINNER)] + " ", "accent")
        label_w = 18
        group_w = min(24, max(0, width // 4)) if width > 70 else 0
        date_w = 11 if width > 90 else 0
        title_w = max(0, width - 2 - label_w - group_w - date_w - 3)
        style = "dim" if row.read else "text"
        unfinished = self.app.state.unfinished(self.muuid, row.id)
        resume = f"▸ p.{unfinished['page']}/{unfinished['pages']}  " if unfinished else ""
        segments = [read_mark, (pad(row.label, label_w), "dim" if row.read else "bold"), (resume, "accent"),
                    (pad(single_line(row.title), max(0, title_w - text_width(resume))), style)]
        if group_w:
            segments.append((pad(row.group, group_w, "right"), "dim"))
        if date_w:
            segments.append((pad(row.published, date_w, "right"), "dim"))
        segments.append(("  ↓" if row.local else "   ", "ok"))
        return segments

    def draw(self, win, y, x, h, w):
        theme = self.theme
        info_w = 38 if w >= 110 else 0
        list_x, list_w = x, w
        if info_w:
            draw_manga_details(self.app, win, y, x, h, info_w, self.summary)
            draw_divider(win, y, x + info_w + 1, h, theme)
            list_x, list_w = x + info_w + 3, w - info_w - 3
        else:
            put(win, y, x + 1, self.summary.title, theme("accent"), w - 2)
            meta = [(f"{self.summary.read}/{self.summary.downloaded} read", "dim")]
            if self.summary.status:
                meta = [("● ", STATUS_STYLES.get(self.summary.status, "dim")),
                        (self.summary.status.capitalize(), "text"), ("  ·  ", "dim")] + meta
            put_segments(win, y + 1, x + 1, meta, theme, w - 2)
            y, h = y + 3, h - 3

        put_segments(win, y, list_x + 1, [("✓", "dim"), (" read  ", "dim"), ("●", "accent"), (" unread  ", "dim"),
                                          ("↓", "ok"), (" downloaded", "dim"),
                                          ("   oldest first" if self.ascending else "   newest first", "dim")],
                     theme, list_w - 2)
        if self.loading and not self.rows:
            center_text(win, y + h // 2, list_x, list_w, "Loading chapters…", theme("dim"))
            return
        if not self.rows:
            center_text(win, y + h // 2, list_x, list_w, "No chapters in your languages", theme("dim"))
            return
        self.list.draw(win, y + 2, list_x, h - 2, list_w, theme, self.render_row)


def load_recommendations(repo, muuid: str) -> List[Tuple[MangaSummary, float]]:
    result = repo.connection.get_recommendation(muuid)
    if result is None:
        raise RuntimeError("MangaDex did not answer")
    local = library_ids(repo)
    found: Dict[str, Tuple[MangaSummary, float]] = {}
    for recommendation in sorted(result.data, key=lambda r: r.attributes.score, reverse=True):
        for manga in get_relationships(recommendation.relationships, "manga") or []:
            attributes = manga.attributes
            if manga.id == muuid or manga.id in found or attributes is None:
                continue
            tags = [repo.localize(tag["attributes"]["name"]) for tag in attributes.get("tags") or []]
            found[manga.id] = (MangaSummary(
                muuid=manga.id,
                title=single_line(repo.localize(attributes.get("title"), attributes.get("altTitles"))) or manga.id,
                description=clean_description(repo.localize(attributes.get("description"))),
                status=attributes.get("status"),
                year=attributes.get("year"),
                rating=attributes.get("contentRating"),
                tags=[single_line(tag) for tag in tags if tag],
                in_library=manga.id in local,
            ), recommendation.attributes.score)
    return list(found.values())


class MangaListView(View):
    """A loaded list of manga with a details pane: similar manga, followed manga, ..."""

    def __init__(self, app, crumb: str, loading_text: str, loader: Callable[[], List[Tuple[MangaSummary, str]]],
                 empty_text: str = "Nothing here"):
        super().__init__(app)
        self.crumb_text, self.loading_text, self.loader, self.empty_text = crumb, loading_text, loader, empty_text
        self.list = ListView()
        self.loading = True

    def crumb(self):
        return self.crumb_text

    def on_show(self):
        def done(rows):
            self.loading = False
            self.list.set_items(rows)

        def failed(err):
            self.loading = False
            self.app.toast(f"{self.loading_text} failed: {err}", "err")

        self.app.tasks.run(self.loading_text, self.loader, done, failed)

    def status(self):
        return [] if self.loading else [(f"{len(self.list.items)} manga", "dim")]

    def hints(self):
        return [("⏎", "open"), ("d", "download")]

    def handle_key(self, key):
        if self.list.handle_key(key):
            return True
        if self.list.selected is None:
            return False
        manga, _ = self.list.selected
        if key in ("ENTER", "l", "RIGHT"):
            self.app.push(MangaView(self.app, manga.muuid, manga))
            return True
        if key == "d":
            self.app.queue_download(manga.muuid, manga.title)
            return True
        return False

    def render_row(self, row, width: int) -> List[Segment]:
        manga, right = row
        marker = ("◆ ", "ok") if manga.in_library else ("  ", "dim")
        return [marker, (pad(manga.title, width - 9), "text"), (pad(right, 7, "right"), "dim")]

    def draw(self, win, y, x, h, w):
        theme = self.theme
        if self.loading:
            center_text(win, y + h // 2, x, w, self.loading_text + "…", theme("dim"))
            return
        if not self.list.items:
            center_text(win, y + h // 2, x, w, self.empty_text, theme("dim"))
            return
        list_w = split_panes(w) or w
        self.list.draw(win, y, x, h, list_w, theme, self.render_row)
        if list_w < w and self.list.selected is not None:
            draw_divider(win, y, x + list_w + 1, h, theme)
            draw_manga_details(self.app, win, y, x + list_w + 3, h, w - list_w - 4, self.list.selected[0])


def load_followed(repo) -> List[Tuple[MangaSummary, str]]:
    if not repo.is_authenticated():
        raise RuntimeError("not signed in to MangaDex (:login)")
    result = repo.connection.get_followed_manga()
    if result is None:
        raise RuntimeError("MangaDex did not answer")
    local = library_ids(repo)
    rows = [(summary_from_search(repo.localize_manga(manga), manga.id in local), str(manga.attributes.year or ""))
            for manga in result.data]
    rows.sort(key=lambda row: row[0].title.casefold())
    return rows


@dataclass
class FormField:
    label: str
    input: LineInput
    secret: bool = False


class LoginView(View):
    """MangaDex credentials, the same ones the web ui asks for. They are stored in the system keyring"""

    wants_tab = True  # moves between the fields instead of switching screens

    def __init__(self, app):
        super().__init__(app)
        self.fields = [FormField("Username", LineInput()), FormField("Password", LineInput(), True),
                       FormField("Client id", LineInput(placeholder="personal-client-…")),
                       FormField("Client secret", LineInput(), True)]
        self.focus = 0
        self.checking = False

    def crumb(self):
        return "MangaDex login"

    def capturing_text(self):
        return True

    def hints(self):
        return [("⏎ / tab", "next field"), ("⏎ on the last", "sign in"), ("esc", "cancel")]

    def handle_key(self, key):
        if self.checking:
            return True
        if key == "ESC":
            self.app.pop()
            return True
        if key in ("TAB", "DOWN") or (key == "ENTER" and self.focus < len(self.fields) - 1):
            self.focus = (self.focus + 1) % len(self.fields)
            return True
        if key in ("BTAB", "UP"):
            self.focus = (self.focus - 1) % len(self.fields)
            return True
        if key == "ENTER":
            self.submit()
            return True
        self.fields[self.focus].input.handle(key)
        return True

    def submit(self):
        values = [field.input.text.strip() for field in self.fields]
        if not all(values):
            self.focus = next(i for i, value in enumerate(values) if not value)
            self.app.toast("Fill in every field", "warn")
            return
        from rewrite.backend.settings import MangadexCredentials, load_credentials, save_credentials
        credentials = MangadexCredentials(*values)
        self.checking = True

        def work():
            manager = self.repo.credential_manager
            manager.set_credentials(credentials)
            if not self.repo.is_authenticated():
                # go back to the stored account, a typo must not sign out until the next start
                stored = load_credentials()
                if stored.is_valid():
                    manager.set_credentials(stored)
                else:
                    manager.clear_credentials()
                raise RuntimeError("MangaDex refused the credentials")
            save_credentials(credentials)

        def done(_):
            self.checking = False
            self.app.pop()
            self.app.signed_in_changed()
            self.app.toast("Signed in to MangaDex", "ok")

        def failed(err):
            self.checking = False
            self.app.toast(f"Sign in failed: {err}", "err")

        self.app.tasks.run("Signing in", work, done, failed)

    def draw(self, win, y, x, h, w):
        theme = self.theme
        box_w = min(w, 72)
        put(win, y, x + 1, "Sign in to MangaDex", theme("accent"))
        lines = ["Needs a personal API client: mangadex.org → Settings → API Clients.",
                 "The credentials are kept in the system keyring, shared with the web app."]
        for i, line in enumerate(lines):
            put(win, y + 1 + i, x + 1, line, theme("dim"), w - 2)
        top = y + 4
        for i, form_field in enumerate(self.fields):
            row = top + i * 3
            focused = i == self.focus
            put(win, row + 1, x + 1, form_field.label, theme("bold" if focused else "dim"))
            draw_box(win, row, x + 16, 3, box_w - 16, theme("accent" if focused else "dim"))
            text_x, text_w = x + 18, box_w - 20
            if form_field.secret:
                masked = LineInput("•" * len(form_field.input.text), form_field.input.placeholder)
                masked.cursor = form_field.input.cursor
                cursor = masked.draw(win, row + 1, text_x, text_w, theme)
            else:
                cursor = form_field.input.draw(win, row + 1, text_x, text_w, theme)
            if focused:
                self.app.cursor = cursor
        if self.checking:
            spinner = SPINNER[int(time.time() * 10) % len(SPINNER)]
            put(win, top + len(self.fields) * 3, x + 1, f"{spinner} checking with MangaDex…", theme("accent"))


@dataclass
class SettingRow:
    kind: str  # header, languages, rating, database, theme, notify
    label: str
    value: str = ""


class SettingsView(View):
    """The settings shared with the web app (settings.json) and termidex's own. Changes are saved right away"""
    title = "Settings"

    def __init__(self, app):
        super().__init__(app)
        self.list = ListView()
        self.editing: Optional[LineInput] = None

    @property
    def settings(self):
        return self.repo.settings

    def crumb(self):
        return "Settings"

    def capturing_text(self):
        return self.editing is not None

    def on_show(self):
        self.rebuild()

    def rebuild(self):
        rows = [SettingRow("header", "MangaDex  (shared with the web app)"),
                SettingRow("languages", "Chapter languages"),
                SettingRow("header", "Content rating")]
        rows += [SettingRow("rating", value.capitalize(), value)
                 for value in ("safe", "suggestive", "erotica", "pornographic")]
        rows += [SettingRow("header", "Storage"), SettingRow("database", "Database folder"),
                 SettingRow("header", "Termidex"), SettingRow("theme", "Theme"),
                 SettingRow("notify", "Desktop notification when downloads finish")]
        self.list.set_items(rows, key=lambda row: (row.kind, row.value))
        if self.list.selected is not None and self.list.selected.kind == "header":
            self.list.select(self.list.index + 1)

    def hints(self):
        if self.editing is not None:
            return [("⏎", "save"), ("esc", "cancel")]
        return [("⏎ / space", "change")]

    def save(self, message: str):
        from rewrite.backend.settings import save_settings
        if save_settings(self.settings):
            self.repo.connection.apply_settings(self.settings)
            self.app.toast(message, "ok")
        else:
            self.app.toast("Could not save settings.json", "err")

    def change(self, row: SettingRow):
        web = self.settings.web_client
        if row.kind == "languages":
            self.editing = LineInput(", ".join(web.translatedLanguage), "en, ja, es-la …")
        elif row.kind == "database":
            self.editing = LineInput(self.settings.server.databasePath)
        elif row.kind == "rating":
            ratings = list(web.contentRating)
            if row.value in ratings:
                ratings.remove(row.value)
            else:
                ratings.append(row.value)
            order = ["safe", "suggestive", "erotica", "pornographic"]
            web.contentRating = sorted(ratings, key=order.index)
            self.save("Content rating saved")
        elif row.kind == "theme":
            self.app.run_command("theme")
        elif row.kind == "notify":
            self.app.run_command("notify")

    def submit(self, text: str):
        from rewrite.backend.utils import validate_language_code
        row = self.list.selected
        if row.kind == "languages":
            codes = [code.strip().lower() for code in text.replace(" ", ",").split(",") if code.strip()]
            wrong = [code for code in codes if not validate_language_code(code)]
            if wrong or not codes:
                self.app.toast(f"Not a language code: {', '.join(wrong)}" if wrong else "Give at least one language",
                               "warn")
                return
            self.settings.web_client.translatedLanguage = list(dict.fromkeys(codes))
            self.save("Languages saved – chapter lists use them from now on")
        elif row.kind == "database":
            if not text or not os.path.isdir(text):
                self.app.toast("That folder does not exist", "warn")
                return
            self.settings.server.databasePath = text
            self.save("Database folder saved – restart termidex and the web app to use it")

    def handle_key(self, key):
        if self.editing is not None:
            result = self.editing.handle(key)
            if result == "submit":
                text, self.editing = self.editing.text.strip(), None
                self.submit(text)
            elif result == "cancel":
                self.editing = None
            return True
        before = self.list.index
        if self.list.handle_key(key):
            items = self.list.items
            step = 1 if self.list.index >= before else -1
            while 0 <= self.list.index < len(items) and items[self.list.index].kind == "header":
                if not 0 <= self.list.index + step < len(items):
                    self.list.select(before)
                    break
                self.list.select(self.list.index + step)
            return True
        if key in ("ENTER", " ", "x") and self.list.selected is not None:
            self.change(self.list.selected)
            return True
        return False

    def value(self, row: SettingRow) -> Tuple[str, str]:
        web = self.settings.web_client
        if row.kind == "languages":
            return ", ".join(web.translatedLanguage) or "all", "bold"
        if row.kind == "rating":
            on = row.value in web.contentRating
            return ("[x]" if on else "[ ]"), ("accent" if on else "dim")
        if row.kind == "database":
            return self.settings.server.databasePath, "bold"
        if row.kind == "theme":
            return self.app.theme.name, "bold"
        if row.kind == "notify":
            on = self.app.state.get("notify", True)
            return ("[x]" if on else "[ ]"), ("accent" if on else "dim")
        return "", "dim"

    def render_row(self, row: SettingRow, width: int) -> List[Segment]:
        if row.kind == "header":
            return [(row.label, "accent")]
        value, style = self.value(row)
        if row.kind in ("rating", "notify"):
            return [("  " + value + " ", style), (row.label, "text")]
        return [("  " + pad(row.label, 26), "text"), (value, style)]

    def draw(self, win, y, x, h, w):
        theme = self.theme
        list_w = min(w, 90)
        list_h = h
        if self.editing is not None:
            row = self.list.selected
            put(win, y + h - 1, x + 1, row.label + "  ", theme("accent"))
            label_w = text_width(row.label) + 3
            self.app.cursor = self.editing.draw(win, y + h - 1, x + label_w, list_w - label_w - 1, theme)
            list_h -= 2
        self.list.draw(win, y, x, list_h, list_w, theme, self.render_row)


FIT_LABELS = {"page": "fit page", "width": "fit width"}
DIRECTION_LABELS = {"ltr": "left to right", "rtl": "right to left", "webtoon": "webtoon strip"}


class ReaderView(View):
    def __init__(self, app, muuid: str, cuuid: str, manga_title: str, page: int = 1):
        super().__init__(app)
        self.muuid, self.cuuid, self.manga_title = muuid, cuuid, manga_title
        attributes = self.repo.get_chapter_attributes(cuuid)
        self.pages = attributes.pages if attributes else 0
        self.label = chapter_label(attributes.volume, attributes.chapter, attributes.title) if attributes else "?"
        self.short_label = chapter_label(attributes.volume, attributes.chapter) if attributes else "?"
        self.page = self.pages if page < 0 else min(max(page, 1), max(self.pages, 1))
        self.offset = 0  # rows scrolled into the page in fit width and webtoon mode
        self.start_at_bottom = page < 0
        self.adjacent: Optional[Tuple[Optional[dict], Optional[dict]]] = None
        self.next_label: Optional[str] = None
        self.fetching: Optional[str] = None
        self.mode = app.graphics
        prefs = app.state.reader(muuid)
        self.fit, self.direction, self.spread = prefs["fit"], prefs["direction"], prefs["spread"]
        self.groups: Optional[List[Tuple[int, ...]]] = None  # spreads, computed when needed
        self.end_card = False
        self.jump: Optional[LineInput] = None
        self.thumbnails = False
        self.area = (1, 1)  # rows and columns of the page area at the last draw

    # ---------- layout helpers ----------

    @property
    def tick_interval(self):
        return 30 if self.mode == "window" else 100

    @property
    def images(self):
        return self.app.images

    @property
    def scrolling(self) -> bool:
        """Pages are scaled to the width and scrolled, only the terminal reader can do that"""
        return self.mode == "kitty" and (self.direction == "webtoon" or self.fit == "width")

    @property
    def spreading(self) -> bool:
        return self.mode == "kitty" and self.spread and not self.scrolling

    def page_rows(self, page: int) -> int:
        """Height of a page scaled to the area width, in rows"""
        size = self.app.pages.size(self.cuuid, page)
        area_h, area_w = self.area
        if not size:
            return area_h
        width_px = int(area_w * self.images.cell_w)
        return max(1, math.ceil(size[1] * width_px / size[0] / self.images.cell_h))

    def spreads(self) -> List[Tuple[int, ...]]:
        """The first page and wide pages stand alone, the rest are paired"""
        if self.groups is None:
            groups: List[Tuple[int, ...]] = []
            page = 1
            while page <= self.pages:
                size = self.app.pages.size(self.cuuid, page)
                wide = bool(size and size[0] > size[1])
                nxt = self.app.pages.size(self.cuuid, page + 1) if page < self.pages else None
                if page == 1 or wide or page == self.pages or (nxt and nxt[0] > nxt[1]):
                    groups.append((page,))
                    page += 1
                else:
                    groups.append((page, page + 1))
                    page += 2
            self.groups = groups
        return self.groups

    def group_index(self) -> int:
        groups = self.spreads()
        return next((i for i, group in enumerate(groups) if self.page in group), 0)

    def shown_pages(self) -> Tuple[int, ...]:
        if self.spreading:
            return self.spreads()[self.group_index()]
        return (self.page,)

    # ---------- state ----------

    def crumb(self):
        return self.short_label

    def capturing_text(self):
        return self.jump is not None

    def status(self):
        shown = self.shown_pages()
        pages = f"{shown[0]}–{shown[-1]}" if len(shown) > 1 else str(self.page)
        segments: List[Segment] = [(f"page {pages} / {self.pages}", "dim")]
        if self.mode == "kitty":
            mode = DIRECTION_LABELS[self.direction] if self.direction == "webtoon" else \
                f"{FIT_LABELS[self.fit]} · {DIRECTION_LABELS[self.direction]}" + (" · spread" if self.spread else "")
            segments = [(mode, "dim"), ("  ·  ", "dim")] + segments
        elif self.direction == "rtl":
            segments = [("right to left", "dim"), ("  ·  ", "dim")] + segments
        return segments

    def hints(self):
        if self.jump is not None:
            return [("⏎", "go to the page"), ("esc", "cancel")]
        if self.end_card:
            return [("→ / space", "next chapter"), ("←", "back to the pages"), ("q", "close")]
        turn = "→ ←" if self.direction == "rtl" else "← →"
        hints = [(turn, "page"), ("n p", "chapter"), ("#", "go to page")]
        if self.mode == "kitty":
            hints += [("f", "fit"), ("D", "direction"), ("2", "spread"), ("t", "thumbnails")]
        else:
            hints.append(("D", "direction"))
        return hints + [("g G", "first/last"), ("q", "close")]

    def on_show(self):
        if not self.pages:
            self.app.toast("This chapter has no pages", "err")
            return
        set_read(self.repo, self.muuid, self.cuuid, True)
        self.save_progress()
        self.app.tasks.run("", lambda: self.repo.get_next_prev(self.cuuid, True), self._adjacent,
                           lambda err: self._adjacent((None, None)))

    def _adjacent(self, adjacent):
        self.adjacent = adjacent
        entry = adjacent[0] if adjacent else None
        if entry and entry.get("uuid"):
            attributes = self.repo.get_chapter_attributes(entry["uuid"])
            self.next_label = chapter_label(attributes.volume, attributes.chapter, attributes.title) \
                if attributes else None

    def save_progress(self):
        if self.pages:
            self.app.state.set_progress(self.muuid, self.cuuid, self.shown_pages()[-1], self.pages)

    def set_pref(self, key: str, value):
        setattr(self, key, value)
        self.app.state.set_reader(self.muuid, key, value)

    def loader(self, page: int):
        repo, cuuid = self.repo, self.cuuid
        return lambda: repo.database.get_page(cuuid, page)

    # ---------- keys ----------

    def handle_key(self, key):
        if self.jump is not None:
            result = self.jump.handle(key)
            if result == "submit":
                text, self.jump = self.jump.text.strip(), None
                if text.isdigit() and 1 <= int(text) <= self.pages:
                    self.go(int(text))
                elif text:
                    self.app.toast(f"Pages go from 1 to {self.pages}", "warn")
            elif result == "cancel":
                self.jump = None
            return True

        forward, backward = ("LEFT", "h", "a"), ("RIGHT", "l", "d")
        if self.direction != "rtl":
            forward, backward = backward, forward
        if self.end_card:
            if key in forward + (" ", "ENTER", "n", "]", "PGDN", "DOWN", "j"):
                self.end_card = False
                self.change_chapter(0)
            elif key in backward + ("PGUP", "UP", "k", "BACKSPACE"):
                self.end_card = False
            elif key == "CLOSE":
                self.app.pop()
            else:
                return False
            return True

        area_h = self.area[0]
        if key in forward:
            self.turn(1)
        elif key in backward:
            self.turn(-1)
        elif key in ("DOWN", "j"):
            self.scroll(max(1, area_h // 3)) if self.scrolling else self.turn(1)
        elif key in ("UP", "k"):
            self.scroll(-max(1, area_h // 3)) if self.scrolling else self.turn(-1)
        elif key in (" ", "PGDN"):
            self.scroll(max(1, area_h - 2)) if self.scrolling else self.turn(1)
        elif key == "PGUP":
            self.scroll(-max(1, area_h - 2)) if self.scrolling else self.turn(-1)
        elif key in ("HOME", "g"):
            self.go(1)
        elif key in ("END", "G"):
            self.go(self.pages)
        elif key in ("n", "]"):
            self.change_chapter(0)
        elif key in ("p", "["):
            self.change_chapter(1)
        elif key == "#":
            self.jump = LineInput(placeholder=f"1 – {self.pages}")
        elif key in ("f", "D", "2", "t"):
            self.change_mode(key)
        elif key == "CLOSE":
            self.app.pop()
        else:
            return False
        return True

    def change_mode(self, key: str):
        if key == "D":
            order = ["ltr", "rtl", "webtoon"] if self.mode == "kitty" else ["ltr", "rtl"]
            current = order.index(self.direction) if self.direction in order else -1
            self.set_pref("direction", order[(current + 1) % len(order)])
            self.offset = 0
            self.app.toast(f"Reading {DIRECTION_LABELS[self.direction]}", "info")
            return
        if self.mode != "kitty":
            self.app.toast("Only the terminal reader (kitty graphics) can do that", "warn")
            return
        if key == "f":
            if self.direction == "webtoon":
                self.app.toast("The webtoon strip always fits the width (D changes the direction)", "info")
                return
            self.set_pref("fit", "width" if self.fit == "page" else "page")
            self.offset = 0
            self.app.toast(FIT_LABELS[self.fit].capitalize(), "info")
        elif key == "2":
            if self.scrolling:
                self.app.toast("Spreads need fit page and left to right or right to left", "info")
                return
            self.set_pref("spread", not self.spread)
            self.app.toast("Two pages side by side" if self.spread else "One page at a time", "info")
        elif key == "t":
            self.thumbnails = not self.thumbnails

    def go(self, page: int):
        self.page = min(max(page, 1), self.pages)
        self.offset = 0
        self.save_progress()

    def turn(self, delta: int):
        if self.spreading:
            groups = self.spreads()
            index = self.group_index() + delta
            if index >= len(groups):
                self.end_card = True
            elif index < 0:
                self.change_chapter(1, at_end=True)
            else:
                self.go(groups[index][0])
            return
        target = self.page + delta
        if target > self.pages:
            self.end_card = True
        elif target < 1:
            self.change_chapter(1, at_end=True)
        else:
            self.go(target)
            if delta < 0 and self.scrolling and self.direction != "webtoon":
                self.offset = max(0, self.page_rows(self.page) - self.area[0])

    def strip_heights(self) -> List[int]:
        return [self.page_rows(page) for page in range(1, self.pages + 1)]

    def strip_top(self, heights: List[int]) -> int:
        """Rows from the top of the first page to the top of the screen"""
        return sum(heights[:self.page - 1]) + self.offset

    def set_strip_top(self, top: int, heights: List[int]):
        page = 1
        while page < self.pages and top >= heights[page - 1]:
            top -= heights[page - 1]
            page += 1
        self.page, self.offset = page, top
        self.save_progress()

    def scroll(self, rows: int):
        area_h = self.area[0]
        if self.direction == "webtoon":
            heights = self.strip_heights()
            top, bottom = self.strip_top(heights), max(0, sum(heights) - area_h)
            if rows > 0 and top >= bottom:
                self.end_card = True
            elif rows < 0 and top <= 0:
                self.change_chapter(1, at_end=True)
            else:
                self.set_strip_top(min(max(0, top + rows), bottom), heights)
            return
        bottom = max(0, self.page_rows(self.page) - area_h)
        if rows > 0 and self.offset >= bottom:
            self.turn(1)
        elif rows < 0 and self.offset <= 0:
            self.turn(-1)
        else:
            self.offset = min(max(0, self.offset + rows), bottom)

    def change_chapter(self, which: int, at_end: bool = False):
        if self.fetching:
            return
        if self.adjacent is None:
            self.app.toast("Still looking up the neighbouring chapters…", "info")
            return
        entry = self.adjacent[which]
        if not entry or not entry.get("uuid"):
            self.app.toast("This is the last chapter" if which == 0 else "This is the first chapter", "info")
            return
        cuuid = entry["uuid"]
        open_reader = lambda: self.app.replace(
            ReaderView(self.app, self.muuid, cuuid, self.manga_title, -1 if at_end else 1))
        if self.repo.database.is_chapter_downloaded(cuuid):
            open_reader()
            return
        self.fetching = cuuid

        def done(_):
            self.fetching = None
            if self.app.view is self:
                open_reader()

        def failed(err):
            self.fetching = None
            self.app.toast(f"Could not download the chapter: {err}", "err")

        self.app.tasks.run("Fetching the " + ("next" if which == 0 else "previous") + " chapter",
                           lambda: download_chapter(self.repo, self.muuid, cuuid), done, failed)

    # ---------- drawing ----------

    def tick(self):
        if self.mode != "window" or not self.pages:
            return
        window = self.app.window_reader()
        if window is None:
            return
        window.open(f"{self.manga_title} – {self.short_label} – {self.page}/{self.pages}")
        window.show((self.cuuid, self.page), self.loader(self.page))
        for key in window.poll():
            if key == "CLOSE":
                self.app.pop()
                return
            self.app.handle_key(key)

    def frame(self, page: int, offset: int) -> Tuple[tuple, Callable[[int, int], PreparedImage]]:
        """Key and builder of what the page area shows at `page` scrolled `offset` rows"""
        pages = self.app.pages
        if self.scrolling:
            continuous = self.direction == "webtoon"
            offset_px = int(offset * self.images.cell_h)
            return (("strip", self.cuuid, page, offset_px, continuous),
                    build_strip(pages, self.cuuid, page, self.pages, offset_px, continuous))
        shown = self.spreads()[next((i for i, g in enumerate(self.spreads()) if page in g), 0)] \
            if self.spreading else (page,)
        if self.direction == "rtl":
            shown = tuple(reversed(shown))
        return ("fit", self.cuuid, shown), build_fit(pages, self.cuuid, shown)

    def draw_end_card(self, win, y: int, x: int, h: int, w: int):
        theme = self.theme
        lines: List[Tuple[str, str]] = [(f"End of {self.label}", "bold"), ("", "dim")]
        entry = self.adjacent[0] if self.adjacent else None
        if self.adjacent is None:
            lines.append(("Looking up the next chapter…", "dim"))
        elif not entry or not entry.get("uuid"):
            lines += [("That was the last chapter.", "accent"), ("", "dim"), ("q closes the reader", "dim")]
        else:
            lines += [("Next: " + (self.next_label or "the next chapter"), "accent"),
                      ("" if entry.get("local") else "it will be downloaded first", "dim"), ("", "dim"),
                      ("→ / space continues   ·   ← goes back to the pages", "dim")]
        top = y + (h - len(lines)) // 2
        for i, (text, style) in enumerate(lines):
            center_text(win, top + i, x, w, text, theme(style))

    def draw_thumbnails(self, win, y: int, x: int, h: int, w: int):
        theme = self.theme
        thumb_h = h - 1
        thumb_w = max(4, int(thumb_h * self.images.cell_h * 0.72 / self.images.cell_w))
        count = max(1, (w + 1) // (thumb_w + 1))
        first = min(max(1, self.page - count // 2), max(1, self.pages - count + 1))
        for i in range(count):
            page = first + i
            if page > self.pages:
                break
            col = x + i * (thumb_w + 1)
            self.images.show_built(("thumb", self.cuuid, page), build_fit(self.app.pages, self.cuuid, (page,)),
                                   y, col, thumb_h, thumb_w)
            current = page in self.shown_pages()
            label = f"▲ {page}" if current else str(page)
            center_text(win, y + thumb_h, col, thumb_w, label, theme("accent" if current else "dim"))

    def draw(self, win, y, x, h, w):
        theme = self.theme
        put(win, y, x + 1, self.manga_title, theme("accent"), w // 2)
        shown = self.shown_pages()
        right = f"{shown[0]}–{shown[-1]} / {self.pages}" if len(shown) > 1 else f"{self.page} / {self.pages}"
        label_w = w - min(text_width(self.manga_title), w // 2) - len(right) - 6
        put(win, y, x + min(text_width(self.manga_title), w // 2) + 3, self.label, theme("text"), label_w)
        put(win, y, x + w - len(right) - 1, right, theme("bold"))
        progress = shown[-1] / max(self.pages, 1)
        if self.scrolling and self.direction == "webtoon":
            progress = (self.page - 1 + min(1.0, self.offset / max(1, self.page_rows(self.page)))) / max(self.pages, 1)
        draw_bar(win, y + h - 1, x, w, 1.0 if self.end_card else progress, theme)

        area_y, area_h = y + 1, h - 2
        if self.jump is not None:
            put(win, y + h - 2, x + 1, "go to page ", theme("accent"))
            self.app.cursor = self.jump.draw(win, y + h - 2, x + 12, 20, theme)
            area_h -= 1
        elif self.fetching:
            spinner = SPINNER[int(time.time() * 10) % len(SPINNER)]
            put(win, y + h - 2, x + 1, f"{spinner} downloading the chapter…", theme("accent"))
            area_h -= 1
        if not self.pages:
            center_text(win, area_y + area_h // 2, x, w, "This chapter has no pages", theme("err"))
            return

        if self.mode == "kitty" and self.thumbnails and area_h > 16:
            strip_h = max(5, area_h // 5)
            area_h -= strip_h + 1
            self.draw_thumbnails(win, area_y + area_h + 1, x, strip_h, w)
        if self.area != (area_h, w):
            self.area = (area_h, w)
            if self.start_at_bottom and self.scrolling:
                if self.direction == "webtoon":
                    heights = self.strip_heights()
                    self.set_strip_top(max(0, sum(heights) - area_h), heights)
                else:
                    self.offset = max(0, self.page_rows(self.page) - area_h)
            self.start_at_bottom = False

        if self.end_card:
            self.draw_end_card(win, area_y, x, area_h, w)
            return

        if self.mode == "kitty":
            key, build = self.frame(self.page, self.offset)
            state, _, _ = self.images.show_built(key, build, area_y, x, area_h, w)
            if state == "loading":
                center_text(win, area_y + area_h // 2, x, w, "Loading page…", theme("dim"))
            elif state == "failed":
                center_text(win, area_y + area_h // 2, x, w, f"Could not load page {self.page}", theme("err"))
            # what the next key presses will most likely show
            if self.scrolling:
                step = max(1, area_h // 3)
                upcoming = [(self.page, self.offset + step), (self.page, self.offset + area_h - 2)]
                if self.direction != "webtoon" and self.page < self.pages:
                    upcoming.append((self.page + 1, 0))
            else:
                after = shown[-1] + 1
                upcoming = [(page, 0) for page in (after, after + (2 if self.spreading else 1), shown[0] - 1)
                            if 1 <= page <= self.pages]
            for page, offset in upcoming:
                self.images.prefetch_built(*self.frame(page, offset), area_h, w)
        elif self.mode == "window":
            center_text(win, area_y + area_h // 2 - 1, x, w, "Reading in a separate window", theme("bold"))
            center_text(win, area_y + area_h // 2 + 1, x, w,
                        "Keys work in both places · click the left or right half of the page to turn it",
                        theme("dim"))
        else:
            lines = ["This terminal can not show images.",
                     "Use a terminal with the kitty graphics protocol (kitty, Ghostty, WezTerm)",
                     "or install pygame-ce to read in a separate window:  pip install pygame-ce pillow"]
            for i, line in enumerate(lines):
                center_text(win, area_y + area_h // 2 - 1 + i, x, w, line, theme("bold" if i == 0 else "dim"))


DOWNLOADER_STATES = {
    "DOWNLOADING": ("downloading", "ok"),
    "AWAITING": ("idle – waiting for jobs", "info"),
    "STARTING": ("starting", "info"),
    "OFF": ("paused", "warn"),
    "RATELIMITED": ("rate limited – waiting", "warn"),
}


class DownloadsView(View):
    title = "Downloads"

    def __init__(self, app):
        super().__init__(app)
        self.list = ListView()

    def hints(self):
        return [("s", "pause/resume"), ("x", "remove"), ("t", "move to top"), ("u", "update library")]

    def handle_key(self, key):
        downloader = self.repo.downloader
        if self.list.handle_key(key):
            return True
        if key == "s":
            if downloader.get_downloader_state()["state"] == "OFF":
                downloader.start()
                self.app.toast("Downloader resumed", "ok")
            else:
                downloader.stop()
                self.app.toast("Downloader pauses after the current chapter", "info")
            return True
        if key == "u":
            self.app.update_library()
            return True
        job = self.list.selected
        if job is None:
            return False
        if key in ("x", "DEL"):
            downloader.queue.remove_job(job[0])
            self.app.toast(f"Removed {job[1] or job[0]}", "ok")
            return True
        if key == "t":
            downloader.queue.push_to_front(job[0])
            self.list.select(0)
            return True
        return False

    def draw(self, win, y, x, h, w):
        theme = self.theme
        repo = self.repo
        state = repo.downloader.get_downloader_state()
        label, style = DOWNLOADER_STATES.get(state["state"], (state["state"].lower(), "dim"))
        row = y
        put_segments(win, row, x + 1, [("Downloader  ", "bold"), ("● ", style), (label, style)], theme, w - 2)
        row += 2

        content_w = min(w - 2, 100)
        working = state["currently_working_on"]
        draw_box(win, row, x, 5, content_w + 2, theme("dim"), "Now")
        if working:
            done, total = working["chapter_status"]
            fraction = done / total if total else 0
            put(win, row + 1, x + 2, working["title"] or working["id"], theme("accent"), content_w - 2)
            counter = f"{done}/{total} chapters  {int(fraction * 100):3d}%"
            draw_bar(win, row + 3, x + 2, content_w - len(counter) - 3, fraction, theme)
            put(win, row + 3, x + content_w - len(counter), counter, theme("text"))
        else:
            put(win, row + 2, x + 2, "Nothing is downloading", theme("dim"))
        row += 6

        chapter = repo.connection.currently_downloading_chapter
        if chapter:
            done, total = chapter["progress"]
            counter = f"single chapter  {done}/{total} pages"
            put(win, row, x + 2, counter, theme("text"))
            draw_bar(win, row, x + 4 + len(counter), max(10, content_w - len(counter) - 4), done / max(total, 1),
                     theme)
            row += 2

        jobs = list(state["queue"].items())
        self.list.set_items(jobs, key=lambda job: job[0])
        put_segments(win, row, x + 1, [("Queue", "bold"), (f"  {len(jobs)} waiting", "dim")], theme, w - 2)
        row += 1
        if not jobs:
            put(win, row + 1, x + 2, "The queue is empty. Press d on a manga to download it.", theme("dim"))
            return
        self.list.draw(win, row + 1, x, y + h - row - 1, content_w + 2, theme,
                       lambda job, width: [(f"{jobs.index(job) + 1:>3}  ", "dim"), (pad(job[1] or job[0], width - 5),
                                                                                    "text")])



LOG_STYLES = {"debug": "dim", "info": "info", "ok": "ok", "warn": "warn", "err": "err"}


class LogView(View):
    title = "Log"

    def __init__(self, app):
        super().__init__(app)
        self.list = ListView()
        self.follow = True
        self.show_debug = False

    def status(self):
        return [("following" if self.follow else "paused – G to follow", "dim"),
                ("  ·  debug " + ("shown" if self.show_debug else "hidden"), "dim")]

    def hints(self):
        return [("v", "toggle debug"), ("c", "clear"), ("G", "follow")]

    def handle_key(self, key):
        if key == "v":
            self.show_debug = not self.show_debug
            return True
        if key == "c":
            self.app.logs.clear()
            return True
        if self.list.handle_key(key):
            self.follow = self.list.index >= len(self.list.items) - 1
            return True
        return False

    def draw(self, win, y, x, h, w):
        theme = self.theme
        lines = [line for line in self.app.logs.snapshot() if self.show_debug or line.level != "debug"]
        self.list.set_items(lines, key=lambda line: line.seq)
        if self.follow:
            self.list.select(len(lines) - 1)
        if not lines:
            center_text(win, y + h // 2, x, w, "Nothing logged yet", theme("dim"))
            return
        self.list.draw(win, y, x, h, w, theme, lambda line, width: [
            (line.stamp + "  ", "dim"), (line.text, LOG_STYLES.get(line.level, "text"))])


COMMANDS = {
    "search": ("<title>", "search MangaDex"),
    "open": ("<id or url>", "open a manga by its MangaDex id or link"),
    "download": ("<id or url>", "add a manga to the download queue"),
    "update": ("", "download new chapters of every manga in the library"),
    "library": ("", "go to the library"),
    "updates": ("", "go to the new chapters"),
    "downloads": ("", "go to the downloads"),
    "log": ("", "go to the log"),
    "login": ("", "sign in to MangaDex (updates of your library, sync, follows)"),
    "logout": ("", "forget the MangaDex credentials"),
    "sync": ("", "sync the library to your MangaDex list"),
    "follows": ("", "manga you follow on MangaDex"),
    "theme": ("<name>", "colours: " + ", ".join(Theme.PALETTES) + " (no name cycles them)"),
    "notify": ("", "turn desktop notifications for finished downloads on or off"),
    "settings": ("", "languages, content rating, theme, notifications"),
    "help": ("", "show the key bindings"),
    "quit": ("", "leave termidex"),
}


def complete_command(text: str) -> str:
    name, space, _ = text.partition(" ")
    if not space:
        matches = [command for command in COMMANDS if command.startswith(name.lower())] if name else []
        if matches:
            rest = matches[0][len(name):]
            return rest + (" " + COMMANDS[matches[0]][0] if COMMANDS[matches[0]][0] else "")
        return ""
    if name in COMMANDS and not text[len(name) + 1:]:
        return COMMANDS[name][0]
    return ""


TABS = (("Library", LibraryView), ("Updates", UpdatesView), ("Search", SearchView), ("Downloads", DownloadsView),
        ("Log", LogView))
TOAST_ICONS = {"ok": "✓", "info": "•", "warn": "!", "err": "✗"}
GLOBAL_HINTS = [(f"1-{len(TABS)} / tab", "switch screen"), (":", "command palette"), ("?", "this help"),
                ("esc / q", "back, or quit on a main screen"), ("^L", "redraw the screen")]


class App:
    def __init__(self, stdscr, repo, logs: LogStore, graphics: str, tty_fd: int, mouse: bool = True,
                 offline: bool = False):
        self.stdscr = stdscr
        self.offline = offline
        self.log_seen = 0  # errors logged after this sequence number are counted on the Log tab
        self.mouse = mouse
        self.tty_fd = tty_fd
        self.watched: Dict[str, List] = {}  # manga queued or downloading -> [title, checks it was missing in]
        self.finished_batch: List[str] = []  # titles finished since the queue was last empty
        self.tab_hits: List[Tuple[int, int, int]] = []  # x from, x to, tab index
        self.repo = repo
        self.logs = logs
        self.graphics = graphics
        self.state = TuiState()
        self.theme = Theme(self.state.get("theme", "default"))
        self.tasks = Tasks(self)
        self.images = KittyImages(tty_fd) if graphics == "kitty" else NoImages()
        self.pages = PageImages(repo)
        self._window: Optional[WindowReader] = None
        self.stacks: List[List[View]] = [[view_class(self)] for _, view_class in TABS]
        self.tab = 0
        self.running = True
        self.cursor: Optional[Tuple[int, int]] = None
        self.toast_message: Optional[Tuple[str, str, float]] = None
        self.pending_confirm: Optional[Tuple[str, Callable]] = None
        self.palette: Optional[LineInput] = None
        self.help_open = False
        self.seen_log = logs.seq
        self.posted: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()

    @property
    def view(self) -> View:
        return self.stacks[self.tab][-1]

    def show_view(self):
        view = self.view
        if not view.shown:
            view.shown = True
            view.on_show()

    def switch_tab(self, index: int):
        self.tab = index % len(TABS)
        self.show_view()

    def go_to(self, view_class) -> View:
        """Switches to the tab of `view_class` and returns its root view"""
        index = next(i for i, (_, tab_class) in enumerate(TABS) if tab_class is view_class)
        self.switch_tab(index)
        return self.stacks[index][0]

    def push(self, view: View):
        self.stacks[self.tab].append(view)
        self.show_view()

    def pop(self):
        stack = self.stacks[self.tab]
        if len(stack) > 1:
            stack.pop()
            stack[-1].on_resume()

    def replace(self, view: View):
        self.stacks[self.tab][-1] = view
        self.show_view()

    def window_reader(self) -> Optional[WindowReader]:
        if self._window is None:
            try:
                self._window = WindowReader()
            except Exception as e:
                self.graphics = "none"
                self.toast(f"Could not open the reader window: {e}", "err")
                return None
        return self._window

    def post(self, callback: Callable[[], None]):
        """Runs `callback` on the ui thread. The only App method that is safe to call from other threads"""
        self.posted.put(callback)

    def drain_posted(self):
        while True:
            try:
                callback = self.posted.get_nowait()
            except queue.Empty:
                return
            callback()

    def chapter_downloaded(self, muuid: str, cuuid: str):
        for stack in self.stacks:
            for view in stack:
                handler = getattr(view, "on_chapter_downloaded", None)
                if handler is not None:
                    handler(muuid, cuuid)

    def toast(self, message: str, level: str = "info"):
        self.toast_message = (single_line(message), level, time.time())

    def confirm(self, question: str, action: Callable):
        self.pending_confirm = (question, action)

    def queue_download(self, muuid: str, title: Optional[str] = None):
        name = title or muuid
        def queued(message: str):
            self.watch(muuid, name)
            self.toast(f"{name}: {message}", "ok")

        self.tasks.run(f"Queueing {clip(name, 30)}", lambda: queue_manga(self.repo, muuid), queued,
                       lambda err: self.toast(f"Could not queue {name}: {err}", "err"))

    def update_library(self):
        def work():
            ids = library_ids(self.repo)
            failed = 0
            for muuid in ids:
                try:
                    queue_manga(self.repo, muuid)
                except Exception:
                    failed += 1
            return len(ids), failed

        def done(result):
            total, failed = result
            if failed:
                self.toast(f"Checked {total} manga for new chapters, {failed} failed", "warn")
            else:
                self.toast(f"Checking {total} manga for new chapters", "ok")

        self.confirm("Check every manga in the library for new chapters?",
                     lambda: self.tasks.run("Queueing the library", work, done))

    def signed_in_changed(self):
        """Views that show different things when signed in load again"""
        for stack in self.stacks:
            for view in stack:
                if isinstance(view, UpdatesView) and view.shown:
                    view.library = None
                    view.load()

    def logout(self):
        from rewrite.backend.settings import clear_keyring

        def work():
            clear_keyring()
            self.repo.credential_manager.clear_credentials()

        def done(_):
            self.signed_in_changed()
            self.toast("Signed out of MangaDex", "ok")

        self.tasks.run("Signing out", work, done, lambda err: self.toast(f"Could not sign out: {err}", "err"))

    def sync_library(self):
        def work():
            if not self.repo.is_authenticated():
                raise RuntimeError("not signed in to MangaDex (:login)")
            ids = list(library_ids(self.repo))
            if not self.repo.connection.sync_custom_list(ids):
                raise RuntimeError("MangaDex refused the list")
            return len(ids)

        self.tasks.run("Syncing the library", work, lambda count: self.toast(f"Synced {count} manga", "ok"),
                       lambda err: self.toast(f"Sync failed: {err}", "err"))

    def request_quit(self):
        downloader = self.repo.downloader
        if downloader.currently_working_on or downloader.queue.len():
            self.confirm("Downloads are still running. Quit? (the queue continues on the next start)", self.quit)
        else:
            self.quit()

    def quit(self):
        self.running = False

    def run_command(self, text: str):
        name, _, argument = text.strip().partition(" ")
        name, argument = name.lower(), argument.strip()
        matches = [command for command in COMMANDS if command.startswith(name)] if name else []
        if len(matches) != 1 and name not in COMMANDS:
            self.toast(f"Unknown command “{name}”" if not matches else f"“{name}” could be {', '.join(matches)}",
                       "warn")
            return
        name = name if name in COMMANDS else matches[0]
        if name == "search":
            view = self.go_to(SearchView)
            del self.stacks[self.tab][1:]
            view.search(argument)
        elif name in ("open", "download"):
            muuid = extract_uuid(argument)
            if muuid is None:
                self.toast("That is not a MangaDex id or link", "warn")
            elif name == "download":
                self.queue_download(muuid)
            else:
                if not isinstance(self.stacks[self.tab][0], (LibraryView, UpdatesView, SearchView)):
                    self.go_to(SearchView)
                self.push(MangaView(self, muuid))
        elif name == "update":
            self.update_library()
        elif name == "library":
            self.go_to(LibraryView)
        elif name == "updates":
            self.go_to(UpdatesView)
        elif name == "downloads":
            self.go_to(DownloadsView)
        elif name == "log":
            self.go_to(LogView)
        elif name in ("login", "sync", "follows", "update") and self.offline:
            self.toast(f"{name} needs the internet – termidex was started with --offline", "warn")
        elif name == "login":
            self.push(LoginView(self))
        elif name == "logout":
            self.confirm("Forget the MangaDex credentials (also for the web app)?", self.logout)
        elif name == "sync":
            self.sync_library()
        elif name == "follows":
            if not isinstance(self.stacks[self.tab][0], (LibraryView, UpdatesView, SearchView)):
                self.go_to(SearchView)
            self.push(MangaListView(self, "Follows", "Loading followed manga", lambda: load_followed(self.repo),
                                    "You do not follow any manga"))
        elif name == "theme":
            names = list(Theme.PALETTES)
            if argument and argument not in names:
                self.toast(f"Themes: {', '.join(names)}", "warn")
                return
            chosen = argument or names[(names.index(self.theme.name) + 1) % len(names)]
            self.theme.setup(chosen)
            self.state.set("theme", chosen)
            self.stdscr.clear()
            self.toast(f"Theme {chosen}", "ok")
        elif name == "notify":
            enabled = not self.state.get("notify", True)
            self.state.set("notify", enabled)
            self.toast("Desktop notifications " + ("on" if enabled else "off"), "ok")
        elif name == "settings":
            if not isinstance(self.view, SettingsView):
                self.push(SettingsView(self))
        elif name == "help":
            self.help_open = True
        elif name == "quit":
            self.request_quit()

    def handle_key(self, key: str):
        if key == "RESIZE":
            curses.update_lines_cols()
            self.stdscr.clear()
            self.images.invalidate()
            return
        if self.pending_confirm:
            _, action = self.pending_confirm
            self.pending_confirm = None
            if key in ("y", "Y"):
                action()
            return
        if self.help_open:
            self.help_open = False
            return
        if self.palette is not None:
            if key == "TAB":
                text = self.palette.text
                if " " not in text:
                    text += complete_command(text).split(" ")[0]
                    if text in COMMANDS and COMMANDS[text][0]:
                        text += " "
                    self.palette.set(text)
                return
            result = self.palette.handle(key)
            if result == "submit":
                text, self.palette = self.palette.text, None
                if text.strip():
                    self.run_command(text)
            elif result == "cancel":
                self.palette = None
            return

        view = self.view
        if (key not in ("TAB", "BTAB") or view.wants_tab) and (view.handle_key(key) or view.capturing_text()):
            return
        if len(key) == 1 and key.isdigit() and 1 <= int(key) <= len(TABS):
            self.switch_tab(int(key) - 1)
        elif key == "TAB":
            self.switch_tab(self.tab + 1)
        elif key == "BTAB":
            self.switch_tab(self.tab - 1)
        elif key == ":":
            self.palette = LineInput(placeholder="search · open · download · update · login · sync · follows · settings · theme · "
                                                 "help · quit   (tab completes)")
        elif key == "?":
            self.help_open = True
        elif key in ("q", "ESC", "BACKSPACE", "h", "LEFT"):
            if len(self.stacks[self.tab]) > 1:
                self.pop()
            elif key == "q":
                self.request_quit()
        elif key == "Q":
            self.request_quit()
        elif key == "^L":
            self.stdscr.clear()
            self.images.invalidate()


    def draw_header(self, w: int):
        theme = self.theme
        x = put(self.stdscr, 0, 0, " termidex ", theme.brand) + 1
        self.tab_hits = []
        if isinstance(self.view, LogView):
            self.log_seen = self.logs.seq
        errors = sum(1 for line in self.logs.since(self.log_seen) if line.level == "err")
        for i, (name, view_class) in enumerate(TABS):
            label = f" {i + 1} {name} "
            if view_class is LogView and errors:
                label = f" {i + 1} {name} ✗{errors} "
            width = put(self.stdscr, 0, x, label, theme.chip if i == self.tab else theme("dim"))
            self.tab_hits.append((x, x + width, i))
            x += width + 1

        right: List[Segment] = []
        busy = self.tasks.busy()
        if busy:
            right += [(SPINNER[int(time.time() * 10) % len(SPINNER)] + " ", "accent"), (busy, "dim")]
        if self.offline:
            right += [("   offline", "warn")]
        downloader = self.repo.downloader
        working = downloader.currently_working_on
        chapter = self.repo.connection.currently_downloading_chapter
        if working:
            done, total = working["chapter_status"]
            right += [("   ↓ ", "ok"), (clip(working["title"] or "", 24), "text"), (f" {done}/{total}", "dim")]
        elif chapter:
            right += [("   ↓ ", "ok"), (f"chapter {chapter['progress'][0]}/{chapter['progress'][1]}", "dim")]
        elif downloader.get_downloader_state()["state"] == "OFF" and not self.offline:
            right += [("   ⏸ downloads paused", "warn")]
        width = sum(text_width(text) for text, _ in right)
        available = w - x - 1
        if right and available > 10:
            width = min(width, available)
            put_segments(self.stdscr, 0, w - width - 1, right, theme, width)

    def draw_crumbs(self, y: int, w: int):
        theme = self.theme
        stack = self.stacks[self.tab]
        segments: List[Segment] = [(" ", "dim")]
        for i, view in enumerate(stack):
            if i:
                segments.append(("  ›  ", "dim"))
            segments.append((clip(view.crumb(), 40), "bold" if i == len(stack) - 1 else "dim"))
        status = self.view.status()
        status_w = sum(text_width(text) for text, _ in status)
        put_segments(self.stdscr, y, 0, segments, theme, max(0, w - status_w - 3))
        if status:
            put_segments(self.stdscr, y, w - status_w - 1, status, theme, status_w)

    def draw_footer(self, y: int, w: int):
        theme = self.theme
        win = self.stdscr
        if self.pending_confirm:
            question, _ = self.pending_confirm
            put_segments(win, y, 0, [(" ? ", "warn"), (question, "bold"), ("  y", "accent"), ("/", "dim"),
                                     ("N", "accent")], theme, w)
            return
        if self.palette is not None:
            put(win, y, 0, " :", theme("accent"))
            self.cursor = self.palette.draw(win, y, 3, w - 4, theme, complete_command(self.palette.text))
            return

        toast: List[Segment] = []
        if self.toast_message and time.time() - self.toast_message[2] < 5:
            message, level, _ = self.toast_message
            toast = [(TOAST_ICONS.get(level, "•") + " ", level), (clip(message, max(20, w // 2)), level)]
        toast_w = sum(text_width(text) for text, _ in toast)

        hints = self.view.hints()
        always = [("?", "help")]
        if len(self.stacks[self.tab]) > 1:
            always.append(("esc", "back"))
        elif not self.view.capturing_text():
            always.append(("q", "quit"))
        hint_w = lambda entries: sum(text_width(key) + text_width(label) + 3 for key, label in entries)
        while hints and hint_w(hints + always) > w - toast_w - 3:
            hints.pop()

        x = 1
        for key, label in hints + always:
            if x + hint_w([(key, label)]) > w - toast_w - 2:
                break
            x += put(win, y, x, key, theme("accent"))
            x += put(win, y, x, " " + label + "  ", theme("dim"))
        if toast:
            put_segments(win, y, w - toast_w - 1, toast, theme, toast_w)

    def draw_help(self, h: int, w: int):
        theme = self.theme
        sections = [("Everywhere", GLOBAL_HINTS), (self.view.crumb(), self.view.hints()),
                    ("Lists", [("↑↓ / j k", "move"), ("PgUp PgDn", "page"), ("g / G", "first / last")]),
                    ("Commands  (press :)", [(f"{name} {arg}".strip(), text) for name, (arg, text) in COMMANDS.items()])]
        lines: List[List[Segment]] = []
        for title, entries in sections:
            if not entries:
                continue
            lines.append([(title, "accent")])
            for key, label in entries:
                lines.append([(pad(key, 22), "bold"), (label, "dim")])
            lines.append([])
        box_w = min(w - 4, 74)
        box_h = min(h - 2, len(lines) + 2)
        top, left = (h - box_h) // 2, (w - box_w) // 2
        draw_box(self.stdscr, top, left, box_h, box_w, theme("accent"), "Keys")
        for i, segments in enumerate(lines[:box_h - 2]):
            put_segments(self.stdscr, top + 1 + i, left + 3, segments, theme, box_w - 6)

    def draw(self):
        win = self.stdscr
        h, w = win.getmaxyx()
        win.erase()
        DRAWN_LISTS.clear()
        self.cursor = None
        self.images.begin_frame(suppressed=self.help_open)

        if self._window is not None and self._window.is_open and not (
                isinstance(self.view, ReaderView) and self.view.mode == "window"):
            self._window.close()

        if h < 12 or w < 50:
            center_text(win, h // 2, 0, w, "Make the terminal a bit bigger", self.theme("warn"))
        else:
            self.draw_header(w)
            self.draw_crumbs(1, w)
            self.view.draw(win, 3, 1, h - 5, w - 2)
            self.draw_footer(h - 1, w)
            if self.help_open:
                self.draw_help(h, w)

        if self.cursor:
            try:
                curses.curs_set(1)
                win.move(*self.cursor)
            except curses.error:
                pass
        else:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
        win.noutrefresh()
        curses.doupdate()
        self.images.end_frame()


    def surface_errors(self):
        for line in self.logs.since(self.seen_log):
            self.seen_log = line.seq
            if line.level == "err":
                self.toast(line.text.split(":", 1)[-1].strip() if ":" in line.text else line.text, "err")

    def watch(self, muuid: str, title: str):
        self.watched.setdefault(muuid, [title, 0])

    def watch_downloads(self):
        """Toasts every manga the downloader finishes and sends one desktop notification when the queue is empty.
        A manga counts as finished after two checks without it, between taking a job from the queue and
        starting it the downloader has it in neither place"""
        downloader = self.repo.downloader
        present = {job.identifier: job.title for job in downloader.queue.snapshot()}
        working = downloader.currently_working_on
        if working:
            present[working["id"]] = working.get("title")
        for muuid, title in present.items():
            entry = self.watched.setdefault(muuid, [title or "", 0])
            entry[1] = 0
            entry[0] = title or entry[0]
        for muuid in [muuid for muuid in self.watched if muuid not in present]:
            entry = self.watched[muuid]
            entry[1] += 1
            if entry[1] >= 2:
                del self.watched[muuid]
                title = entry[0] or "A manga"
                self.finished_batch.append(title)
                self.toast(f"{title}: download finished", "ok")
        if not self.watched and self.finished_batch:
            batch, self.finished_batch = self.finished_batch, []
            if self.state.get("notify", True):
                self.notify(f"{batch[0]} finished downloading" if len(batch) == 1 else
                            f"{len(batch)} manga finished downloading")

    def notify(self, text: str):
        """Desktop notification through the terminal (OSC 9: Ghostty, kitty, WezTerm, iTerm2)"""
        if os.name == "nt":
            return  # writing escapes next to the windows console curses would garble the screen
        text = CONTROL_RE.sub("", text).replace("\x1b", "")[:200]
        try:
            write_all(self.tty_fd, f"\x1b]9;termidex: {text}\x07".encode())
        except OSError:
            pass

    def handle_mouse(self):
        # a press and its release can arrive together but come with one KEY_MOUSE, read the whole queue
        for _ in range(16):
            try:
                _, mx, my, _, state = curses.getmouse()
            except curses.error:
                return
            self.handle_mouse_event(mx, my, state)

    def handle_mouse_event(self, mx: int, my: int, state: int):
        wheel_up = state & curses.BUTTON4_PRESSED
        wheel_down = state & getattr(curses, "BUTTON5_PRESSED", 0x200000)
        click = state & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
        if self.pending_confirm or self.palette is not None:
            return
        if self.help_open:
            self.help_open = not click
            return
        reader = isinstance(self.view, ReaderView)
        if wheel_up or wheel_down:
            for _ in range(1 if reader else 3):
                self.handle_key("UP" if wheel_up else "DOWN")
            return
        if not click:
            return
        if my == 0:
            for start, end, index in self.tab_hits:
                if start <= mx < end:
                    self.switch_tab(index)
            return
        if reader:
            h, w = self.stdscr.getmaxyx()
            if 3 < my < h - 2:
                self.handle_key("LEFT" if mx < w // 2 else "RIGHT")
            return
        for shown in reversed(DRAWN_LISTS):
            row = shown.row_at(my, mx)
            if row is None:
                continue
            if row == shown.index:
                self.handle_key("ENTER")
            else:
                shown.select(row)
            return

    def run(self):
        self.theme.setup()
        self.stdscr.keypad(True)
        self.resume_queue()
        if self.mouse:
            curses.mousemask(curses.ALL_MOUSE_EVENTS)
            curses.mouseinterval(0)
        self.show_view()
        while self.running:
            try:
                self.tasks.drain()
                self.drain_posted()
                self.surface_errors()
                self.watch_downloads()
                self.state.save()
                self.view.tick()
                if not self.running:
                    break
                self.draw()
                self.stdscr.timeout(self.view.tick_interval)
                try:
                    raw = self.stdscr.get_wch()
                except curses.error:
                    continue
                key = normalize_key(raw)
                if key == "MOUSE":
                    self.handle_mouse()
                elif key:
                    self.handle_key(key)
            except KeyboardInterrupt:
                self.request_quit()

    def save_queue(self):
        """The downloader forgets its queue on exit, termidex queues the same manga again on the next start"""
        downloader = self.repo.downloader
        working = downloader.currently_working_on
        ids = ([working["id"]] if working else []) + [job.identifier for job in downloader.queue.snapshot()]
        self.state.set("queue", list(dict.fromkeys(ids)))

    def resume_queue(self):
        saved = [muuid for muuid in self.state.get("queue") or [] if isinstance(muuid, str)]
        if not saved:
            return
        # the list stays until the next clean quit replaces it, a crash must not lose the queue

        def work():
            resumed = []
            for muuid in saved:
                try:
                    queue_manga(self.repo, muuid)
                    resumed.append(muuid)
                except Exception as e:
                    print(f"Warning: could not queue {muuid} again: {e}", file=sys.stderr)
            return resumed

        def done(resumed):
            for muuid in resumed:
                self.watch(muuid, "")
            if resumed:
                self.toast(f"Continuing {len(resumed)} download" + ("s" if len(resumed) > 1 else "") +
                           " from last time", "ok")

        self.tasks.run("Resuming downloads", work, done)

    def shutdown(self):
        self.save_queue()
        self.state.save(force=True)
        self.images.shutdown()
        if self._window is not None:
            self._window.close()
        self.tasks.shutdown()


def go_offline(repo):
    """Every MangaDex request fails at once instead of timing out, the callers already fall back to what is cached"""
    repo.connection.safe_request = lambda *args, **kwargs: None
    repo.credential_manager.set_credentials = lambda credentials: None
    repo.is_authenticated = lambda: False
    repo.downloader.stop()


def shutdown_downloader(repo):
    downloader = repo.downloader
    downloader.exit()
    downloader.queue.put(None)
    if downloader.currently_working_on:
        print("Waiting for the downloader to finish the current chapter… (Ctrl+C to force)")
    try:
        downloader.worker_thread.join()
    except KeyboardInterrupt:
        os._exit(1)


def main(argv: Optional[List[str]] = None):
    parser = argparse.ArgumentParser(prog="termidex", description="Terminal client for LMDX")
    parser.add_argument("--graphics", choices=("auto", "kitty", "window", "none"),
                        default=os.environ.get("TERMIDEX_GRAPHICS", "auto"),
                        help="how pages are shown (default: auto detect, env TERMIDEX_GRAPHICS)")
    parser.add_argument("--offline", action="store_true",
                        help="read what is downloaded without touching the network, the downloader stays paused")
    parser.add_argument("--no-mouse", action="store_true",
                        help="leave the mouse to the terminal (text selection without shift)")
    args = parser.parse_args(argv)

    # settings.json and the database are relative to the rewrite folder, same as for the server
    os.chdir(Path(__file__).resolve().parent)
    graphics = detect_graphics(args.graphics)
    os.environ.setdefault("ESCDELAY", "25")
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    logs = LogStore()
    tty_fd = sys.__stdout__.fileno()
    real_stdout, real_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = LogWriter(logs, "info"), LogWriter(logs, "err")
    repo = None
    unfinished: List[str] = []
    try:
        from rewrite.backend.repository import MangaRepository
        repo = MangaRepository()
        if args.offline:
            go_offline(repo)

        def run(stdscr):
            app = App(stdscr, repo, logs, graphics, tty_fd, mouse=not args.no_mouse, offline=args.offline)

            store_pages = repo.downloader.on_finish_callback

            def on_chapter_downloaded(muuid: MangaIdentifier, cuuid: ChapterIdentifier, downloader: MangaDownloader):
                store_pages(muuid, cuuid, downloader)
                app.post(lambda: app.chapter_downloaded(muuid, cuuid))

            repo.downloader.on_finish_callback = on_chapter_downloaded

            try:
                app.run()
            finally:
                busy = app.tasks.busy()
                if busy:
                    unfinished.append(busy)
                app.shutdown()

        curses.wrapper(run)
    finally:
        sys.stdout, sys.stderr = real_stdout, real_stderr
        if unfinished:
            print(f"Waiting for “{unfinished[0]}” to finish…")
        if repo is not None:
            shutdown_downloader(repo)
        errors = [line for line in logs.snapshot() if line.level == "err"]
        if errors:
            print(f"termidex logged {len(errors)} error line(s), the last ones:")
            for line in errors[-5:]:
                print(f"  {line.stamp}  {line.text}")


if __name__ == "__main__":
    main()
