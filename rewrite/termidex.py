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



class Theme:
    # style name -> (256 colour fg, 8 colour fg, extra attributes)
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

    def __init__(self):
        self.attrs: Dict[Tuple[str, bool], int] = {}
        self.chip = curses.A_REVERSE | curses.A_BOLD
        self.brand = curses.A_REVERSE | curses.A_BOLD

    def setup(self):
        if not curses.has_colors():
            self._monochrome()
            return
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        rich = curses.COLORS >= 256
        selected_bg = self.SELECTED_BG if rich else curses.COLOR_BLUE
        pair = 1
        for name, (fg256, fg8, extra) in self.STYLES.items():
            fg = fg256 if rich else fg8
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
            curses.init_pair(pair, 16 if rich else curses.COLOR_BLACK, 75 if rich else curses.COLOR_CYAN)
            self.chip = curses.color_pair(pair) | curses.A_BOLD
            curses.init_pair(pair + 1, 16 if rich else curses.COLOR_BLACK, 176 if rich else curses.COLOR_MAGENTA)
            self.brand = curses.color_pair(pair + 1) | curses.A_BOLD
        except curses.error:
            pass

    def _monochrome(self):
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
    curses.KEY_RESIZE: "RESIZE",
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


class ListView:
    def __init__(self):
        self.items: list = []
        self.index = 0
        self.top = 0
        self.height = 1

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
            on_error: Optional[Callable] = None):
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

    def begin_frame(self, suppressed: bool):
        pass

    def show(self, *args, **kwargs):
        return "off", 0, 0

    def prefetch(self, *args, **kwargs):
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
        with self.lock:
            if cache_key in self.cache:
                self.cache.move_to_end(cache_key)
                return self.cache[cache_key]
            if cache_key in self.pending:
                return None
            self.pending.add(cache_key)
        self.pool.submit(self._prepare, cache_key, loader)
        return None

    def _prepare(self, cache_key: tuple, loader):
        _, max_w, max_h, upscale = cache_key
        try:
            data = loader()
            prepared = prepare_image(data, max_w, max_h, upscale) if data else FAILED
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


class LibraryView(View):
    title = "Library"

    def __init__(self, app):
        super().__init__(app)
        self.list = ListView()
        self.entries: List[MangaSummary] = []
        self.filter: Optional[LineInput] = None
        self.filter_text = ""
        self.loading = False
        self.loaded = False
        self.reload_again = False

    def on_show(self):
        self.load()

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
        items = [e for e in self.entries if query in e.title.casefold()] if query else self.entries
        self.list.set_items(items, key=lambda e: e.muuid)

    def capturing_text(self):
        return self.filter is not None

    def status(self):
        if not self.loaded:
            return []
        unread = sum(1 for e in self.entries if e.unread)
        segments = [(f"{len(self.entries)} manga", "dim")]
        if unread:
            segments += [("  ·  ", "dim"), (f"{unread} with unread chapters", "accent")]
        return segments

    def hints(self):
        if self.filter is not None:
            return [("⏎", "keep filter"), ("esc", "clear")]
        return [("⏎", "open"), ("/", "filter"), ("d", "update"), ("u", "update all"), ("x", "delete"),
                ("r", "reload")]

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
        if key == "u":
            self.app.update_library()
            return True
        if entry is None:
            return False
        if key in ("ENTER", "l", "RIGHT"):
            self.app.push(MangaView(self.app, entry.muuid, entry))
            return True
        if key == "d":
            self.app.queue_download(entry.muuid, entry.title)
            return True
        if key == "x":
            self.app.confirm(f"Delete the downloaded pages of “{clip(entry.title, 40)}”?",
                             lambda: self._delete(entry))
            return True
        return False

    def _delete(self, entry: MangaSummary):
        def work():
            if not self.repo.database.delete_manga(entry.muuid):
                raise RuntimeError("database error")

        def done(_):
            self.app.toast(f"Deleted {entry.title}", "ok")
            self.load()

        self.app.tasks.run("Deleting", work, done)

    def render_row(self, entry: MangaSummary, width: int) -> List[Segment]:
        counter = f"{entry.read}/{entry.downloaded}"
        marker = ("● ", "accent") if entry.unread else ("  ", "dim")
        return [marker, (pad(entry.title, width - len(counter) - 3), "bold" if entry.unread else "text"),
                (" " + counter, "ok" if not entry.unread else "dim")]

    def draw(self, win, y, x, h, w):
        theme = self.theme
        if not self.loaded:
            center_text(win, y + h // 2, x, w, "Loading library…", theme("dim"))
            return
        if not self.entries:
            center_text(win, y + h // 2 - 1, x, w, "Your library is empty", theme("bold"))
            center_text(win, y + h // 2 + 1, x, w, "Press 2 to search MangaDex, then d to download a manga",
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
        self.list.draw(win, list_y, x, list_h, list_w, theme, self.render_row)

        if list_w < w and self.list.selected is not None:
            draw_divider(win, y, x + list_w + 1, h, theme)
            draw_manga_details(self.app, win, y, x + list_w + 3, h, w - list_w - 4, self.list.selected)


class SearchView(View):
    title = "Search"
    LIMIT = 30

    def __init__(self, app):
        super().__init__(app)
        self.input = LineInput(placeholder="Search MangaDex – empty search shows the most followed")
        self.focus = True
        self.list = ListView()
        self.query: Optional[str] = None
        self.offset = 0
        self.total = 0
        self.loading = False

    def capturing_text(self):
        return self.focus

    def search(self, query: str, offset: int = 0):
        self.input.set(query)
        self.query, self.offset, self.loading, self.focus = query, max(0, offset), True, False
        params = {"limit": self.LIMIT, "offset": self.offset}
        if query:
            params["title"] = query
        else:
            params["order[followedCount]"] = "desc"

        def work():
            result = self.repo.search_manga(params)
            if result is None:
                raise RuntimeError("MangaDex did not answer")
            local = library_ids(self.repo)
            return result, [summary_from_search(manga, manga["id"] in local) for manga in result["data"]]

        self.app.tasks.run(f"Searching “{query}”" if query else "Loading popular manga", work, self._done,
                           self._failed)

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
        if self.query is None or self.loading:
            return []
        if not self.total:
            return [("no results", "dim")]
        page, pages = self.offset // self.LIMIT + 1, math.ceil(min(self.total, 10_000) / self.LIMIT)
        return [(f"{self.total:,} results", "dim"), ("  ·  ", "dim"), (f"page {page}/{pages}", "dim")]

    def hints(self):
        if self.focus:
            return [("⏎", "search"), ("↓", "results"), ("esc", "leave")]
        return [("⏎", "open"), ("/", "search"), ("d", "download"), ("[ ]", "page")]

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
        else:
            put(win, y + 1, x + 4, self.input.text or "most followed", theme("text"), box_w - 6)

        body_y, body_h = y + 4, h - 4
        if self.loading:
            center_text(win, body_y + body_h // 2, x, w, "Searching…", theme("dim"))
            return
        if self.query is None:
            lines = ["Type a title and press enter.", "", "◆ marks manga that are already in your library"]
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


class MangaView(View):
    def __init__(self, app, muuid: str, summary: Optional[MangaSummary] = None):
        super().__init__(app)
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
        row = self.next_unread()
        if row is not None:
            self.list.select(self.list.items.index(row))
        return row

    def status(self):
        segments: List[Segment] = []
        if self.offline:
            segments += [("offline – cached chapters", "warn"), ("  ·  ", "dim")]
        if self.rows:
            segments += [(f"{len(self.rows)} chapters", "dim"), ("  ·  ", "dim"),
                         (f"{self.summary.downloaded} downloaded", "dim")]
        return segments

    def hints(self):
        return [("⏎", "read"), ("c", "continue"), ("m", "read/unread"), ("M", "all"), ("d", "download all"),
                ("s", "sort"), ("r", "refresh")]

    def handle_key(self, key):
        if self.list.handle_key(key):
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
        if key == "c":
            row = self.select_continue()
            if row is None:
                self.app.toast("You are all caught up", "ok")
            else:
                self.read(row)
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

    def read(self, row: ChapterRow):
        if row.local:
            self.app.push(ReaderView(self.app, self.muuid, row.id, self.summary.title))
            return
        if self.opening:
            self.app.toast("Already fetching a chapter", "warn")
            return
        self.opening = row.id

        def done(_):
            self.opening = None
            row.local = True
            self.update_counts()
            if self.app.view is self:
                self.app.push(ReaderView(self.app, self.muuid, row.id, self.summary.title))

        def failed(err):
            self.opening = None
            self.app.toast(f"Could not download {row.label}: {err}", "err")

        self.app.tasks.run(f"Fetching {row.label}", lambda: download_chapter(self.repo, self.muuid, row.id), done,
                           failed)

    def render_row(self, row: ChapterRow, width: int) -> List[Segment]:
        read_mark = ("✓ ", "dim") if row.read else ("● ", "accent")
        if self.opening == row.id:
            read_mark = (SPINNER[int(time.time() * 10) % len(SPINNER)] + " ", "accent")
        label_w = 18
        group_w = min(24, max(0, width // 4)) if width > 70 else 0
        date_w = 11 if width > 90 else 0
        title_w = max(0, width - 2 - label_w - group_w - date_w - 3)
        style = "dim" if row.read else "text"
        segments = [read_mark, (pad(row.label, label_w), "dim" if row.read else "bold"),
                    (pad(single_line(row.title), title_w), style)]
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


class ReaderView(View):
    def __init__(self, app, muuid: str, cuuid: str, manga_title: str, page: int = 1):
        super().__init__(app)
        self.muuid, self.cuuid, self.manga_title = muuid, cuuid, manga_title
        attributes = self.repo.get_chapter_attributes(cuuid)
        self.pages = attributes.pages if attributes else 0
        self.label = chapter_label(attributes.volume, attributes.chapter, attributes.title) if attributes else "?"
        self.short_label = chapter_label(attributes.volume, attributes.chapter) if attributes else "?"
        self.page = self.pages if page < 0 else min(max(page, 1), max(self.pages, 1))
        self.adjacent: Optional[Tuple[Optional[dict], Optional[dict]]] = None
        self.fetching: Optional[str] = None
        self.mode = app.graphics

    @property
    def tick_interval(self):
        return 30 if self.mode == "window" else 100

    def crumb(self):
        return self.short_label

    def status(self):
        return [(f"page {self.page} / {self.pages}", "dim")]

    def hints(self):
        return [("← →", "page"), ("n p", "chapter"), ("g G", "first/last"), ("q", "close")]

    def on_show(self):
        if not self.pages:
            self.app.toast("This chapter has no pages", "err")
            return
        set_read(self.repo, self.muuid, self.cuuid, True)
        self.app.tasks.run("", lambda: self.repo.get_next_prev(self.cuuid, True), self._adjacent,
                           lambda err: self._adjacent((None, None)))

    def _adjacent(self, adjacent):
        self.adjacent = adjacent

    def loader(self, page: int):
        repo, cuuid = self.repo, self.cuuid
        return lambda: repo.database.get_page(cuuid, page)

    def handle_key(self, key):
        if key in ("RIGHT", "l", "d", " ", "PGDN", "DOWN", "j"):
            self.turn(1)
        elif key in ("LEFT", "h", "a", "PGUP", "UP", "k"):
            self.turn(-1)
        elif key in ("HOME", "g"):
            self.page = 1
        elif key in ("END", "G"):
            self.page = self.pages
        elif key in ("n", "]"):
            self.change_chapter(0)
        elif key in ("p", "["):
            self.change_chapter(1)
        elif key == "CLOSE":
            self.app.pop()
        else:
            return False
        return True

    def turn(self, delta: int):
        target = self.page + delta
        if target > self.pages:
            self.change_chapter(0)
        elif target < 1:
            self.change_chapter(1, at_end=True)
        else:
            self.page = target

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

    def draw(self, win, y, x, h, w):
        theme = self.theme
        put(win, y, x + 1, self.manga_title, theme("accent"), w // 2)
        right = f"{self.page} / {self.pages}"
        label_w = w - min(text_width(self.manga_title), w // 2) - len(right) - 6
        put(win, y, x + min(text_width(self.manga_title), w // 2) + 3, self.label, theme("text"), label_w)
        put(win, y, x + w - len(right) - 1, right, theme("bold"))
        draw_bar(win, y + h - 1, x, w, self.page / max(self.pages, 1), theme)

        area_y, area_h = y + 1, h - 2
        if not self.pages:
            center_text(win, area_y + area_h // 2, x, w, "This chapter has no pages", theme("err"))
            return
        if self.fetching:
            spinner = SPINNER[int(time.time() * 10) % len(SPINNER)]
            put(win, y + h - 2, x + 1, f"{spinner} downloading the chapter…", theme("accent"))
            area_h -= 1

        if self.mode == "kitty":
            state, _, _ = self.app.images.show(("page", self.cuuid, self.page), self.loader(self.page),
                                               area_y, x, area_h, w)
            if state == "loading":
                center_text(win, area_y + area_h // 2, x, w, "Loading page…", theme("dim"))
            elif state == "failed":
                center_text(win, area_y + area_h // 2, x, w, f"Could not load page {self.page}", theme("err"))
            for page in (self.page + 1, self.page + 2, self.page - 1):
                if 1 <= page <= self.pages:
                    self.app.images.prefetch(("page", self.cuuid, page), self.loader(page), area_h, w)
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
    "downloads": ("", "go to the downloads"),
    "log": ("", "go to the log"),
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


TABS = (("Library", LibraryView), ("Search", SearchView), ("Downloads", DownloadsView), ("Log", LogView))
TOAST_ICONS = {"ok": "✓", "info": "•", "warn": "!", "err": "✗"}
GLOBAL_HINTS = [("1-4 / tab", "switch screen"), (":", "command palette"), ("?", "this help"),
                ("esc / q", "back, or quit on a main screen"), ("^L", "redraw the screen")]


class App:
    def __init__(self, stdscr, repo, logs: LogStore, graphics: str, tty_fd: int):
        self.stdscr = stdscr
        self.repo = repo
        self.logs = logs
        self.graphics = graphics
        self.theme = Theme()
        self.tasks = Tasks(self)
        self.images = KittyImages(tty_fd) if graphics == "kitty" else NoImages()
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
        self.tasks.run(f"Queueing {clip(name, 30)}", lambda: queue_manga(self.repo, muuid),
                       lambda message: self.toast(f"{name}: {message}", "ok"),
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

    def request_quit(self):
        downloader = self.repo.downloader
        if downloader.currently_working_on or downloader.queue.len():
            self.confirm("Downloads are still running and the queue is not saved. Quit anyway?", self.quit)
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
            self.switch_tab(1)
            del self.stacks[1][1:]
            self.stacks[1][0].search(argument)
        elif name in ("open", "download"):
            muuid = extract_uuid(argument)
            if muuid is None:
                self.toast("That is not a MangaDex id or link", "warn")
            elif name == "download":
                self.queue_download(muuid)
            else:
                if self.tab > 1:
                    self.switch_tab(1)
                self.push(MangaView(self, muuid))
        elif name == "update":
            self.update_library()
        elif name == "library":
            self.switch_tab(0)
        elif name == "downloads":
            self.switch_tab(2)
        elif name == "log":
            self.switch_tab(3)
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
        if key not in ("TAB", "BTAB") and (view.handle_key(key) or view.capturing_text()):
            return
        if len(key) == 1 and key in "1234":
            self.switch_tab(int(key) - 1)
        elif key == "TAB":
            self.switch_tab(self.tab + 1)
        elif key == "BTAB":
            self.switch_tab(self.tab - 1)
        elif key == ":":
            self.palette = LineInput(placeholder="search · open · download · update · library · downloads · log · "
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
        for i, (name, _) in enumerate(TABS):
            label = f" {i + 1} {name} "
            x += put(self.stdscr, 0, x, label, theme.chip if i == self.tab else theme("dim")) + 1

        right: List[Segment] = []
        busy = self.tasks.busy()
        if busy:
            right += [(SPINNER[int(time.time() * 10) % len(SPINNER)] + " ", "accent"), (busy, "dim")]
        downloader = self.repo.downloader
        working = downloader.currently_working_on
        chapter = self.repo.connection.currently_downloading_chapter
        if working:
            done, total = working["chapter_status"]
            right += [("   ↓ ", "ok"), (clip(working["title"] or "", 24), "text"), (f" {done}/{total}", "dim")]
        elif chapter:
            right += [("   ↓ ", "ok"), (f"chapter {chapter['progress'][0]}/{chapter['progress'][1]}", "dim")]
        elif downloader.get_downloader_state()["state"] == "OFF":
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

    def run(self):
        self.theme.setup()
        self.stdscr.keypad(True)
        self.show_view()
        while self.running:
            try:
                self.tasks.drain()
                self.drain_posted()
                self.surface_errors()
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
                if key:
                    self.handle_key(key)
            except KeyboardInterrupt:
                self.request_quit()

    def shutdown(self):
        self.images.shutdown()
        if self._window is not None:
            self._window.close()
        self.tasks.shutdown()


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

        def run(stdscr):
            app = App(stdscr, repo, logs, graphics, tty_fd)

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
