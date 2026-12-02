import asyncio
import json
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from typing import Optional, Tuple, Dict, Union, List, Sequence, Callable, Deque

import aiohttp
import requests
from dateutil.relativedelta import relativedelta

from rewrite.backend.schemas import MangaList, from_json, Manga, MangaIdentifier, ChapterIdentifier, ChapterList, \
    Chapter, DirectSearchManga, DirectSearchChapter, CustomList, CustomListResponse, COVER_ART_256_SIZE, \
    COVER_ART_512_SIZE, COVER_ART_MAX_SIZE, Relationship, MangaAttributes, RecommendationList, Tag, TagList
from rewrite.backend.settings import Settings, MangadexCredentials
from rewrite.backend.utils import error, info, warning, get_correct_language, Logger, run_async, is_expired, debug, \
    get_relationships

CACHE_AGGREGATE_TTL = 60 * 5
CACHE_COVER_ART_TTL = 60 * 10
CACHE_MANGA_ATTRIBUTES_TTL = 60 * 2
CACHE_TAGS_TTL = 60 * 60 * 24

MAX_CHAPTER_RETRIES = 3


class DownloaderState(Enum):
    Off = auto()
    Starting = auto()
    Awaiting = auto()
    Downloading = auto()
    Ratelimited = auto()


def downloader_state_to_string(state):
    match state:
        case DownloaderState.Off:
            return "OFF"
        case DownloaderState.Starting:
            return "STARTING"
        case DownloaderState.Awaiting:
            return "AWAITING"
        case DownloaderState.Downloading:
            return "DOWNLOADING"
        case DownloaderState.Ratelimited:
            return "RATELIMITED"
        case _:
            return "UNKNOWN_STATE"


@dataclass
class MangaDownloadJobInDatabase:
    # Stores the pages in database and record (how many pages does the chapter have)
    pages_in_db: Dict  # {"cuuid": [1, 2, 3, 4, 5], ...}
    records: Dict  # {"cuuid": 12, ...}


class MangaDownloadJob:
    def __init__(self, identifier: MangaIdentifier, manga_attribute: MangaAttributes, chapter_list: ChapterList,
                 database_info: MangaDownloadJobInDatabase, settings: Settings):
        self.identifier = identifier
        self.chapter_info = chapter_list
        self.database_info = database_info
        if self.chapter_info is not None and self.chapter_info.data is not None:
            self.title = get_correct_language(manga_attribute.title, manga_attribute.altTitles, settings)
        else:
            self.title = None
        self.settings = settings

    def __repr__(self):
        return f"<MangaDownloadJob(identifier={self.identifier}) at {hex(id(self))}>"

    def __del__(self):
        self.settings.runtime.logger.log(debug, f"Deleting job {self.__repr__()}")

    def __eq__(self, other):
        if isinstance(other, MangaDownloadJob):
            return self.identifier == other.identifier
        return False

    # to currently working on (json struct with info about state of download)
    def to_cwo(self):
        return {
            "id": self.identifier,
            "title": self.title,
            "chapter_status": [0, int(len(self.chapter_info.data))]
        }


@dataclass
class MangaDownload:
    pages: int
    data: List[bytes]


async def async_get_chapter_page(
        identifier,
        db_pages: Sequence,
        logger: Logger,
        can_continue_download: Optional[Callable[[], bool]] = None,
        page_download_cb: Optional[Callable] = None
) -> Tuple[Optional[MangaDownload], bool]:
    """
    Downloads pages of the chapter that are not in `db_pages`.
    Returns (None, True) when rate limited, the caller is expected to retry.
    """

    async with aiohttp.ClientSession() as session:
        was_rate_limited = False
        async with session.get(f"https://api.mangadex.org/at-home/server/{identifier}") as metadata:
            if "X-RateLimit-Remaining" not in metadata.headers:
                logger.log(error, "Metadata do not contain X-RateLimit-Remaining")
                return None, was_rate_limited
            remaining = metadata.headers["X-RateLimit-Remaining"]
            retry_after = metadata.headers["X-RateLimit-Retry-After"]
            logger.log(debug, f"RateLimit Rem. {remaining}. RateLimit after {retry_after}")

            if int(remaining) <= 0:
                was_rate_limited = True
                wait_time = (float(retry_after) - time.time()) + 5
                logger.log(debug, f"Rate limited, retrying after {wait_time}s...")
                await asyncio.sleep(wait_time)
                return None, was_rate_limited

            metadata_json = await metadata.json()
        try:
            _hash = metadata_json["chapter"]["hash"]
            base_url = metadata_json['baseUrl']
            pages = len(metadata_json["chapter"]["data"])
        except KeyError as e:
            logger.log(error, f"KeyError {e}: {metadata_json}")
            return None, was_rate_limited
        manga_download = MangaDownload(int(pages), [])

        # when using "asyncio.Semaphore(min(max(pages, 4), os.cpu_count() or 4))" some at-home server time us out for
        # too many request
        sem = asyncio.Semaphore(min(max(pages, 1), 8))

        downloaded_pages = []

        async def download_page(page_count: int, page_digest: str):
            if can_continue_download and not can_continue_download():
                return None

            async with sem:
                url = f"{base_url}/data/{_hash}/{page_digest}"
                try:
                    async with session.get(url) as resp:
                        resp.raise_for_status()
                        content = await resp.read()
                        logger.log(debug, f"Downloaded {page_digest}")

                        if page_download_cb:
                            page_download_cb(identifier, page_count + 1, pages)

                        return page_count + 1, content
                except Exception as e:
                    logger.log(error, f"Error downloading {page_digest}: {e}")
                    return None

        tasks = [
            download_page(page_count, page_digest)
            for page_count, page_digest in enumerate(metadata_json["chapter"]["data"])
            if page_count + 1 not in db_pages
        ]

        results = await asyncio.gather(*tasks)

        for result in filter(None, results):
            downloaded_pages.append(result)

        for i in sorted(downloaded_pages, key=lambda x: x[0]):
            manga_download.data.append(i[1])

        return manga_download, was_rate_limited


class JobsQueue:
    def __init__(self, settings):
        self.queue: Deque[MangaDownloadJob] = deque()
        self.condition = threading.Condition()
        self.logger = settings.runtime.logger

    def len(self):
        with self.condition:
            return len(self.queue)

    def snapshot(self) -> List[MangaDownloadJob]:
        with self.condition:
            return list(self.queue)

    def put(self, job: Optional[MangaDownloadJob]):
        """None is used to wake up the downloader thread on exit"""
        with self.condition:
            if job is not None and any(queued.identifier == job.identifier for queued in self.queue):
                self.logger.log(warning, "Trying to add job duplicate!")
                return
            self.queue.append(job)
            self.condition.notify()

    def pop(self) -> Optional[MangaDownloadJob]:
        with self.condition:
            while not self.queue:
                self.condition.wait()
            return self.queue.popleft()

    def remove_job(self, identifier: str):
        with self.condition:
            for i, job in enumerate(self.queue):
                if job.identifier == identifier:
                    del self.queue[i]
                    break

    def push_to_front(self, identifier):
        with self.condition:
            for i, job in enumerate(self.queue):
                if job.identifier == identifier:
                    del self.queue[i]
                    self.queue.appendleft(job)
                    break


class MangaDownloader:
    def __init__(self, settings: Settings):
        self.state: DownloaderState = DownloaderState.Off

        self.stop_event = threading.Event()
        # Should be only called on the end
        self.exit_event = threading.Event()
        self.queue = JobsQueue(settings)
        self.finished = {}
        self.currently_working_on: Optional[dict] = None

        assert settings.runtime.onMangaDownloadFinishHandler is not None, "onMangaDownloadFinishHandler cannot be None"

        self.on_finish_callback = settings.runtime.onMangaDownloadFinishHandler
        self.logger = settings.runtime.logger
        self.worker_thread = threading.Thread(target=self.__loop)
        self.worker_thread.start()
        self.start()

    def start(self):
        if self.state == DownloaderState.Off:
            self.state = DownloaderState.Starting

    def stop(self):
        self.stop_event.set()

    def exit(self):
        self.exit_event.set()

    def add_chapter(self):
        self.currently_working_on["chapter_status"][0] += 1

    def can_continue_downloading(self):
        return self.state not in (DownloaderState.Off, DownloaderState.Ratelimited)

    def __loop(self):
        while not self.exit_event.is_set():  # Outer loop checks exit_event
            if self.state == DownloaderState.Off:
                time.sleep(0.1)
                continue

            if self.stop_event.is_set():
                self.state = DownloaderState.Off
                self.stop_event.clear()
                continue

            self.state = DownloaderState.Awaiting
            job = self.queue.pop()
            if job is None:
                # None is only sent to wake up the thread on exit
                continue
            if self.exit_event.is_set() or self.stop_event.is_set():
                # the downloader was stopped while waiting for the job. Keep it for later
                self.queue.put(job)
                continue
            self.state = DownloaderState.Downloading
            self.currently_working_on = job.to_cwo()

            if not job.chapter_info.data:
                self.logger.log(warning, f"{job.identifier} data is empty!")

            for chapter in job.chapter_info.data:
                if self.stop_event.is_set() or self.exit_event.is_set():  # Check both events
                    self.queue.put(job)
                    self.currently_working_on = None
                    break  # Break out of the chapter processing loop

                try:
                    if len(job.database_info.pages_in_db[chapter.id]) == job.database_info.records[chapter.id]:
                        self.add_chapter()
                        self.logger.log(debug,
                                        f"already in database {chapter.attributes.volume} Volume {chapter.attributes.chapter} Chapter")
                        continue
                except KeyError:
                    pass

                pages_in_db = job.database_info.pages_in_db.get(chapter.id, [])

                downloaded_data = None
                was_rate_limited = False

                for _ in range(MAX_CHAPTER_RETRIES):
                    downloaded_data, was_rate_limited = run_async(
                        async_get_chapter_page,
                        chapter.id,
                        pages_in_db,
                        self.logger,
                        self.can_continue_downloading,
                        None,
                    )

                    if downloaded_data is not None:
                        break

                if downloaded_data is None:
                    self.logger.log(warning, f"Could not download chapter {chapter.id}")
                    continue

                if job.identifier not in self.finished:
                    self.finished[job.identifier] = {}

                self.finished[job.identifier][chapter.id] = downloaded_data.data
                self.on_finish_callback(job.identifier, chapter.id, self)
                job.database_info.pages_in_db[chapter.id] = list(range(1, downloaded_data.pages + 1))
                self.logger.log(debug,
                                f"Downloaded {chapter.attributes.volume} Volume {chapter.attributes.chapter} Chapter")
                self.add_chapter()

            self.logger.log(debug, f"Finished downloading {job}!")

            if job.identifier in self.finished and len(self.finished[job.identifier]) == 0:
                self.finished.pop(job.identifier)
            self.currently_working_on = None

    def get_downloader_state(self) -> dict:
        queued_jobs = self.queue.snapshot()

        return {
            "state": downloader_state_to_string(self.state),
            "currently_working_on": self.currently_working_on,
            "queue": {job.identifier: job.title for job in queued_jobs},
        }


class CredentialManager:
    def __init__(self, settings: Settings, credentials: MangadexCredentials):
        self.settings = settings
        self.__credentials: MangadexCredentials = credentials
        self.__token = {}

        if not credentials.is_valid():
            self.settings.runtime.logger.log(warning, "Credentials are not set properly or are not set")
            return

    def set_credentials(self, credentials: MangadexCredentials):
        if credentials.is_valid():
            self.__credentials = credentials
            # the token of the previous credentials would keep the old account signed in
            self.__forget_token()
        else:
            self.settings.runtime.logger.log(error, "Credentials are not valid")

    def clear_credentials(self):
        self.__credentials = MangadexCredentials(None, None, None, None)
        self.__forget_token()

    def __forget_token(self):
        self.__token = {}
        if os.path.isfile(".token"):
            os.remove(".token")

    def get_header_token(self):
        return {"Authorization": f"{self.token['token_type']} {self.token['access_token']}"}

    def __refresh_token(self) -> Optional[dict]:
        if not self.__credentials.is_valid():
            return None
        self.settings.runtime.logger.log(info, "refreshing token")
        response = requests.post("https://auth.mangadex.org/realms/mangadex/protocol/openid-connect/token", data={
            "grant_type": "refresh_token",
            "refresh_token": self.__token["refresh_token"],
            "client_id": self.__credentials.clientId,
            "client_secret": self.__credentials.clientSecret,
        })
        if response.status_code != 200:
            self.settings.runtime.logger.log(error, f"Failed to refresh token check if credentials are valid")
            return None
        token = response.json()
        token["created"] = time.time()
        return token

    def __get_token(self) -> Optional[dict]:
        if not self.__credentials.is_valid():
            return None
        self.settings.runtime.logger.log(info, "getting token")
        response = requests.post("https://auth.mangadex.org/realms/mangadex/protocol/openid-connect/token", data={
            "grant_type": "password",
            "username": self.__credentials.username,
            "password": self.__credentials.password,
            "client_id": self.__credentials.clientId,
            "client_secret": self.__credentials.clientSecret
        })
        if response.status_code != 200:
            self.settings.runtime.logger.log(error, f"Failed to get token check if credentials are valid")
            return None
        token = response.json()

        token["created"] = time.time()
        return token

    def validate_token(self, token) -> bool:
        if token is None:
            return False

        if "access_token" not in token:
            return False

        current_time = time.time()

        if token["created"] + token["expires_in"] > current_time:
            return True
        return False

    def __get_cached_token(self) -> Optional[dict]:
        if not os.path.isfile(".token"):
            return None

        with open(".token", "r") as file:
            token = json.load(file)

        if "access_token" not in token:
            return None

        current_time = time.time()

        # Check if the token is still valid
        if token["created"] + token["expires_in"] > current_time:
            return token

        return None

    def __cache_token(self, token: dict):
        self.settings.runtime.logger.log(info, "caching token")
        with open(".token", "w") as file:
            json.dump(token, file)

    @property
    def token(self) -> dict:
        if not self.__token:
            self.__token = self.__get_cached_token()

        if not self.__token:
            self.__token = self.__get_token()
            if self.settings.server.cacheTokenToDisk and self.validate_token(self.__token):
                self.__cache_token(self.__token)
            return self.__token

        if not self.validate_token(self.__token):
            current_time = time.time()
            refresh_expiry = self.__token["created"] + self.__token["refresh_expires_in"]

            if refresh_expiry > current_time:  # Refresh if valid
                self.__token = self.__refresh_token()
            else:
                self.__token = self.__get_token()

            if self.settings.server.cacheTokenToDisk and self.validate_token(self.__token):
                self.__cache_token(self.__token)

        return self.__token


class MangadexConnection:
    API = "https://api.mangadex.org"
    UPLOADS = "https://uploads.mangadex.org"
    SYNC_LIST_NAME = "local-mangadex-sync"
    PAGE_SIZE = 100

    def __init__(self, settings: Settings, credentials_manager: CredentialManager):
        self.session = requests.Session()
        self.exclude_groups = []

        self.default_params = {}
        self.apply_settings(settings)
        self.logger = settings.runtime.logger
        self.credentials_manager = credentials_manager

        self.cover_file_name_cache = {}
        self.manga_aggregate_cache = {}
        self.manga_attributes_cache = {}
        self.tags_cache = None

        self.currently_downloading_chapter = None

    def apply_settings(self, settings: Settings):
        """Parameters sent with every api call unless the caller sets them itself. Call again after the
        content rating or the languages changed, caches with results of the old settings are dropped"""
        default_params = {"contentRating[]": settings.web_client.contentRating}
        if settings.web_client.translatedLanguage:
            default_params["translatedLanguage[]"] = settings.web_client.translatedLanguage
        if self.default_params and default_params != self.default_params:
            self.clear_caches()
        self.default_params = default_params

    def clear_caches(self):
        self.cover_file_name_cache.clear()
        self.manga_aggregate_cache.clear()
        self.manga_attributes_cache.clear()
        self.tags_cache = None

    # ---------- low level request helpers ----------

    def safe_request(self, method: str, url: str, params=None, headers=None, _json=None, default_parameters=True,
                     default_parameter_exclude: List[str] = None) -> Optional[requests.Response]:
        params = dict(params or {})
        if default_parameters:
            for key, value in self.default_params.items():
                params.setdefault(key, value)
        for parameter in default_parameter_exclude or []:
            params.pop(parameter, None)
        try:
            self.logger.log(debug, f"sending ({method}): {url}")
            return self.session.request(method=method, url=url, params=params, headers=headers or {}, json=_json,
                                        timeout=4)
        except requests.exceptions.Timeout:
            self.logger.log(error, f"Request timed out when trying to reach {url}")
        except requests.exceptions.ConnectionError:
            self.logger.log(error, f"Connection error when trying to reach {url}")
        except requests.exceptions.RequestException as e:
            self.logger.log(error, f"An error occurred: {e}")
        return None

    def get_json(self, path: str, params=None, **kwargs) -> Optional[dict]:
        """
        GETs `path` (relative to the API root) and returns the decoded body,
        or None when the request failed or MangaDex did not answer with result "ok"
        """
        req = self.safe_request("GET", f"{self.API}{path}", params, **kwargs)
        if req is None:
            return None
        if req.status_code != 200:
            self.logger.log(error, f"API returned {req.status_code} for {path}")
            return None
        try:
            query = req.json()
        except ValueError:
            self.logger.log(error, f"API returned invalid JSON for {path}")
            return None
        if query.get("result") != "ok":
            self.logger.log(error, f"API returned result {query.get('result')} for {path}")
            return None
        return query

    def get_schema(self, schema, path: str, params=None, **kwargs):
        query = self.get_json(path, params, **kwargs)
        if query is None:
            return None
        try:
            return from_json(schema, query)
        except AttributeError as e:
            self.logger.log(error, f"Response of {path} does not match {schema.__name__}: {e}")
            return None

    def get_all_pages(self, schema, path: str, params: dict, **kwargs):
        """Walks a paginated endpoint and merges every page into a single list object"""
        params = {**params, "limit": self.PAGE_SIZE, "offset": 0}
        result = self.get_schema(schema, path, params, **kwargs)
        if result is None:
            return None
        while result.total > len(result.data):
            params["offset"] += self.PAGE_SIZE
            page = self.get_schema(schema, path, params, **kwargs)
            if page is None or not page.data:
                self.logger.log(warning, f"Could not get rest of {path}. Returning partial result")
                break
            result.data.extend(page.data)
        return result

    # ---------- cover art ----------

    def cache_cover_art_from_relationships(self, identifier: str, relationships: List[Relationship]):
        for relationship in get_relationships(relationships, "cover_art") or []:
            if relationship.attributes is not None and identifier not in self.cover_file_name_cache:
                self.cover_file_name_cache[identifier] = {
                    "timestamp": time.time(),
                    "data": relationship.attributes["fileName"]
                }

    # most queries that revolve around manga has cover_art filename saving us 1 mangadex api request
    def cache_cover_art_filename(self, manga_object: Union[MangaList, Manga]):
        mangas = manga_object.data if isinstance(manga_object, MangaList) else [manga_object]
        for manga in mangas:
            self.cache_cover_art_from_relationships(manga.id, manga.relationships)

    def get_cover_file_name(self, identifier: MangaIdentifier) -> Optional[str]:
        cached = self.cover_file_name_cache.get(identifier)
        if cached is not None and not is_expired(cached["timestamp"], CACHE_COVER_ART_TTL):
            return cached["data"]
        self.cover_file_name_cache.pop(identifier, None)

        manga = self.get_manga_from_muuid(identifier)
        if manga is None:
            return None
        self.cache_cover_art_from_relationships(manga.id, manga.relationships)
        cached = self.cover_file_name_cache.get(identifier)
        return cached["data"] if cached else None

    def get_cover_art(self, identifier: MangaIdentifier, size=COVER_ART_MAX_SIZE) -> Optional[bytes]:
        # as defined in https://api.mangadex.org/docs/03-manga/covers/
        size_suffix = {COVER_ART_256_SIZE: ".256.jpg", COVER_ART_512_SIZE: ".512.jpg"}.get(size, "")

        file_name = self.get_cover_file_name(identifier)
        if file_name is None:
            return None

        req = self.safe_request("GET", f"{self.UPLOADS}/covers/{identifier}/{file_name}{size_suffix}",
                                default_parameters=False)
        if req is None or req.status_code != 200:
            return None
        return req.content

    # ---------- manga ----------

    def search_manga(self, name: str, limit: int) -> Optional[MangaList]:
        return self.search_manga_advanced({"title": name, "limit": limit})

    def search_manga_advanced(self, params: dict) -> Optional[MangaList]:
        """
        `params` are passed straight to https://api.mangadex.org/docs/swagger.html#/Manga/get-search-manga
        Content rating from settings is used only if params do not contain "contentRating[]"
        """
        params = {"includes[]": ["cover_art", "author", "artist"], **params}
        manga_list = self.get_schema(MangaList, "/manga", params, default_parameter_exclude=["translatedLanguage[]"])
        if manga_list is not None:
            self.cache_cover_art_filename(manga_list)
        return manga_list

    def get_manga(self, params) -> Optional[MangaList]:
        return self.get_schema(MangaList, "/manga", params, default_parameter_exclude=["translatedLanguage[]"])

    def get_manga_from_muuid(self, identifier: MangaIdentifier) -> Optional[Manga]:
        cached = self.manga_attributes_cache.get(identifier)
        if cached is not None and not is_expired(cached["timestamp"], CACHE_MANGA_ATTRIBUTES_TTL):
            return cached["data"]
        self.manga_attributes_cache.pop(identifier, None)

        direct_manga = self.get_schema(DirectSearchManga, f"/manga/{identifier}", {"includes[]": ["cover_art"]})
        if direct_manga is None:
            return None
        self.cache_cover_art_filename(direct_manga.data)
        self.manga_attributes_cache[identifier] = {"timestamp": time.time(), "data": direct_manga.data}
        return direct_manga.data

    def get_manga_aggregate(self, identifier: MangaIdentifier, params) -> Optional[dict]:
        # Using dict cache because if were reading manga from one group for extended time
        # all the aggregates are same and do not change. Caching makes sense
        groups = ",".join(sorted(params.get("groups[]", [])))
        langs = ",".join(sorted(params.get("translatedLanguage[]", [])))
        cache_key = f"{groups}:{langs}:{identifier}"
        cached = self.manga_aggregate_cache.get(cache_key)
        if cached is not None and not is_expired(cached["timestamp"], CACHE_AGGREGATE_TTL):
            return cached["data"]

        query = self.get_json(f"/manga/{identifier}/aggregate", params, default_parameters=False)
        if query is not None:
            self.manga_aggregate_cache[cache_key] = {"timestamp": time.time(), "data": query}
        return query

    def get_tags(self) -> Optional[List[Tag]]:
        if self.tags_cache is not None and not is_expired(self.tags_cache["timestamp"], CACHE_TAGS_TTL):
            return self.tags_cache["data"]
        tag_list = self.get_schema(TagList, "/manga/tag", default_parameters=False)
        if tag_list is None:
            return None
        self.tags_cache = {"timestamp": time.time(), "data": tag_list.data}
        return tag_list.data

    def search_authors(self, name: str, limit: int = 10) -> Optional[List[dict]]:
        query = self.get_json("/author", {"name": name, "limit": limit}, default_parameters=False)
        if query is None:
            return None
        return [{"id": author["id"], "name": author["attributes"]["name"]} for author in query["data"]]

    def get_popular_new_titles(self) -> Optional[MangaList]:
        month_back = datetime.now() - relativedelta(months=1)
        set_time = month_back.replace(hour=23, minute=0, second=0, microsecond=0)
        manga_list = self.get_schema(MangaList, "/manga", {
            "includes[]": ["artist", "cover_art", "author"],
            "order[followedCount]": "desc",
            "hasAvailableChapters": "true",
            "createdAtSince": set_time.isoformat()
        }, default_parameter_exclude=["translatedLanguage[]"])
        if not manga_list:
            return None
        self.cache_cover_art_filename(manga_list)
        return manga_list

    def get_recommendation(self, muuid: MangaIdentifier) -> Optional[RecommendationList]:
        return self.get_schema(RecommendationList, f"/manga/{muuid}/recommendation", {"includes[]": "manga"},
                               default_parameter_exclude=["translatedLanguage[]"])

    # ---------- chapters ----------

    def get_chapter_list(self, identifier: MangaIdentifier) -> Optional[ChapterList]:
        return self.get_all_pages(ChapterList, "/chapter", {
            "manga": identifier,
            "excludedGroups[]": self.exclude_groups,
            "includes[]": ["scanlation_group", "user"],
            "includeEmptyPages": 0,
            "includeExternalUrl": 0
        })

    def get_manga_feed(self, identifier: MangaIdentifier, lang: Union[str, List[str]] = "en") -> Optional[ChapterList]:
        return self.get_all_pages(ChapterList, f"/manga/{identifier}/feed", {
            "translatedLanguage[]": lang,
            "excludedGroups[]": self.exclude_groups,
            "includes[]": ["scanlation_group", "user"],
            "includeEmptyPages": 0,
            "includeExternalUrl": 0,
            "includeUnavailable": 0,
            "order[volume]": "desc",
            "order[chapter]": "desc"
        })

    def get_chapter(self, identifier: ChapterIdentifier) -> Optional[Chapter]:
        chapter = self.get_schema(DirectSearchChapter, f"/chapter/{identifier}",
                                  {"includes[]": ["scanlation_group", "user", "manga"]})
        return chapter.data if chapter else None

    def get_manga_uuid_from_chapter(self, identifier: ChapterIdentifier) -> Optional[str]:
        chapter = self.get_chapter(identifier)
        if chapter is None:
            return None
        manga = get_relationships(chapter.relationships, "manga")
        return manga[0].id if manga else None

    def get_latest_updated_chapters(self) -> Optional[ChapterList]:
        return self.get_schema(ChapterList, "/chapter", {
            "limit": 100,
            "includes[]": ["scanlation_group", "manga"],
            "order[readableAt]": "desc"
        })

    # ---------- chapter pages (reading without the downloader) ----------

    def get_chapter_page_urls(self, cuuid: ChapterIdentifier) -> Optional[List[str]]:
        query = self.get_json(f"/at-home/server/{cuuid}", default_parameters=False)
        if query is None:
            return None
        chapter = query["chapter"]
        return [f"{query['baseUrl']}/data/{chapter['hash']}/{file_name}" for file_name in chapter["data"]]

    def download_chapter(self, cuuid: ChapterIdentifier) -> Optional[Dict[int, bytes]]:
        """Downloads every page of the chapter. Returns {page_number: content} (page numbers start at 1)"""
        urls = self.get_chapter_page_urls(cuuid)
        if urls is None:
            return None
        self.currently_downloading_chapter = {
            "state": "DOWNLOADING",
            "cuuid": cuuid,
            "progress": [0, len(urls)]
        }
        downloaded = asyncio.run(self.__download_pages(urls))
        self.currently_downloading_chapter = None
        return downloaded

    async def __download_pages(
            self,
            urls: List[str],
            max_retries: int = 3,
            base_delay: float = 1.0,
    ) -> Dict[int, bytes]:
        async def download_page(page: int, url: str) -> Optional[Tuple[int, bytes]]:
            for attempt in range(max_retries + 1):
                response = await asyncio.to_thread(
                    self.safe_request, "GET", url, default_parameters=False
                )

                if response is not None and response.status_code == 200:
                    self.currently_downloading_chapter["progress"][0] += 1
                    return page, response.content

                status = response.status_code if response is not None else None
                retryable = status is None or status in {429, 500, 502, 503, 504}

                if not retryable or attempt == max_retries:
                    break

                delay = base_delay * (2 ** attempt)
                delay += random.uniform(0, delay / 2)
                self.logger.log(
                    warning,
                    f"Page {page} failed ({status or 'timeout/no response'}), "
                    f"retry {attempt + 1}/{max_retries} in {delay:.1f}s: {url}",
                )
                await asyncio.sleep(delay)

            self.logger.log(
                error,
                f"Error downloading page {page} after {attempt + 1} attempt(s) "
                f"({status or 'timeout/no response'}): {url}",
            )
            return None

        results = await asyncio.gather(
            *(download_page(page, url) for page, url in enumerate(urls, start=1))
        )
        return dict(r for r in results if r is not None)

    # ---------- user (requires credentials) ----------

    def get_custom_list_feed(self, custom_list_id, limit, offset) -> Optional[ChapterList]:
        return self.get_schema(ChapterList, f"/list/{custom_list_id}/feed",
                               {"limit": limit, "offset": offset, "order[updatedAt]": "desc",
                                "includes[]": ["scanlation_group", "manga"]},
                               headers=self.credentials_manager.get_header_token())

    def get_user_custom_lists(self) -> Optional[CustomListResponse]:
        return self.get_schema(CustomListResponse, "/user/list", {"limit": 100},
                               headers=self.credentials_manager.get_header_token(), default_parameters=False)

    def get_followed_manga(self) -> Optional[MangaList]:
        manga_list = self.get_all_pages(MangaList, "/user/follows/manga", {"includes[]": ["cover_art"]},
                                        headers=self.credentials_manager.get_header_token(),
                                        default_parameters=False)
        if manga_list is not None:
            self.cache_cover_art_filename(manga_list)
        return manga_list

    def __write_sync_list(self, method: str, url: str, mangas: List[str], version: int) -> Optional[requests.Response]:
        return self.safe_request(method, url,
                                 headers=self.credentials_manager.get_header_token(),
                                 default_parameters=False,
                                 _json={
                                     "name": self.SYNC_LIST_NAME,
                                     "visibility": "private",
                                     "manga": mangas,
                                     "version": version
                                 })

    def create_custom_list(self, mangas: List[str]) -> bool:
        response = self.__write_sync_list("POST", f"{self.API}/list", mangas, 1)
        return response is not None and response.status_code == 200

    def get_sync_list(self) -> Optional[CustomList]:
        user_custom_lists = self.get_user_custom_lists()
        if user_custom_lists is None:
            return None
        sync_lists = [custom_list for custom_list in user_custom_lists.data
                      if custom_list.attributes.name == self.SYNC_LIST_NAME]
        if len(sync_lists) > 1:
            self.logger.log(warning, f"Multiple MDlists with name {self.SYNC_LIST_NAME}")
        return sync_lists[0] if sync_lists else None

    def sync_custom_list(self, manga_uuids: List[MangaIdentifier]) -> bool:
        sync_list = self.get_sync_list()
        if sync_list is None:
            return self.create_custom_list(manga_uuids)

        sync_list_uuids = [relationship.id for relationship in get_relationships(sync_list.relationships, "manga") or []]
        if sorted(sync_list_uuids) == sorted(manga_uuids):
            self.logger.log(debug, "Libraries are already synced")
            return True

        response = self.__write_sync_list("PUT", f"{self.API}/list/{sync_list.id}", manga_uuids,
                                          sync_list.attributes.version)
        if response is None:
            return False
        if response.status_code == 409:
            self.logger.log(warning, "Conflict! If you have opened the MDlist in your browser please close it")
        return response.status_code == 200
