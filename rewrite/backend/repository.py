import asyncio
import json
from dataclasses import asdict
from typing import Optional, List, Tuple, Iterable

import aiohttp

from rewrite.backend.connection import MangadexConnection, CredentialManager, MangaDownloader
from rewrite.backend.database import Database
from rewrite.backend.schemas import MangaIdentifier, ChapterIdentifier, ChapterList, MangaAttributes, \
    ChapterAttributes, MangaList, COVER_ART_512_SIZE, Chapter, Manga
from rewrite.backend.settings import load_settings, load_credentials
from rewrite.backend.utils import perf_test, info, get_relationships, warning, debug, get_correct_language


# Taking inspiration from how android works utilizing repositories which take connection and database
# so it interfaces finding offline and online data
class MangaRepository:
    def __init__(self):
        self.settings = load_settings()
        self.settings.runtime.onMangaDownloadFinishHandler = self.store_downloaded_pages

        self.database = Database(self.settings.server.databasePath)
        self.credential_manager = CredentialManager(self.settings, load_credentials())
        self.connection = MangadexConnection(self.settings, self.credential_manager)
        self.downloader = MangaDownloader(self.settings)

    # ---------- localization ----------

    def localize(self, languages, alt_languages=None) -> Optional[str]:
        return get_correct_language(languages, alt_languages, self.settings)

    def localize_manga(self, manga: Manga) -> dict:
        """
        Turns manga into json-able dict with title, description and tag names already in the users language.
        Author and artist names are added to attributes when the relationships were included in the request
        """
        localized = asdict(manga)
        attrs = localized["attributes"]
        attrs["title"] = self.localize(manga.attributes.title, manga.attributes.altTitles)
        attrs["description"] = self.localize(manga.attributes.description)
        for tag in attrs["tags"]:
            tag["attributes"]["name"] = self.localize(tag["attributes"]["name"])
        for relationship_type in ("author", "artist"):
            attrs[relationship_type + "s"] = [
                {"id": relationship.id, "name": relationship.attributes["name"]}
                for relationship in get_relationships(manga.relationships, relationship_type) or []
                if relationship.attributes is not None
            ]
        return localized

    # ---------- storing downloaded chapters ----------

    def __store_pages(self, muuid: MangaIdentifier, cuuid: ChapterIdentifier, pages: Iterable[Tuple[int, bytes]]):
        if not self.database.get_chapter_attribute(cuuid):
            chapter_list = self.connection.get_chapter_list(muuid)
            if chapter_list is not None:
                self.database.set_chapter_attributes(muuid, chapter_list.data)
        batch = [(page, content, cuuid) for page, content in pages]
        self.database.set_chapter_pages(batch)
        self.settings.runtime.logger.log(debug, f"Saved {len(batch)} pages")

    def store_downloaded_pages(self, muuid: MangaIdentifier, cuuid: ChapterIdentifier, downloader: MangaDownloader):
        self.__store_pages(muuid, cuuid, enumerate(downloader.finished[muuid][cuuid], start=1))
        del downloader.finished[muuid][cuuid]

    def download_chapter(self, muuid: MangaIdentifier, cuuid: ChapterIdentifier) -> bool:
        pages = self.connection.download_chapter(cuuid)
        if not pages:
            return False
        self.__store_pages(muuid, cuuid, pages.items())
        return True

    # ---------- manga ----------

    def get_manga_attributes(self, identifier: MangaIdentifier, local_only: bool = False) -> Optional[MangaAttributes]:
        if not local_only:
            manga = self.connection.get_manga_from_muuid(identifier)
            if manga is not None:
                self.database.set_manga_attributes(manga)
                return manga.attributes
        return self.database.get_manga_attributes(identifier) or None

    def get_chapter_list(self, identifier: MangaIdentifier) -> Optional[ChapterList]:
        """Chapter list is only available online. Returns None when offline"""
        chapter_list = self.connection.get_chapter_list(identifier)
        if chapter_list:
            self.database.set_chapter_attributes(identifier, chapter_list.data)
        return chapter_list

    def get_cover_art(self, identifier: MangaIdentifier, size: int, size_any=False) -> Optional[bytes]:
        cover_art = self.database.get_cover_art(identifier, size=size, size_any=size_any)
        if cover_art:
            return cover_art
        cover_art = self.connection.get_cover_art(identifier, size=size)
        if cover_art is not None:
            self.database.set_cover_art(identifier, size, cover_art)
        return cover_art

    def get_chapter_attributes(self, identifier: ChapterIdentifier, ids: Optional[dict[str, str]] = None) -> Optional[
        ChapterAttributes]:
        """
        Retrieves chapter attributes for the given identifier.

        If `ids` is provided, it is a dictionary where the `muuid` and `cuuid`
        are added as keys with their values.
        """
        chapters = self.database.get_chapter_attribute_raw(identifier)
        if not chapters:
            return None
        cuuid, muuid, attributes = *chapters[:2], ChapterAttributes(*chapters[2:])
        if ids is not None:
            ids["muuid"] = muuid
            ids["cuuid"] = cuuid
        return attributes

    def get_downloaded_pages(self, identifier: MangaIdentifier):
        return self.database.get_downloaded_chapters(identifier)

    def get_manga_feed(self, identifier: MangaIdentifier, force_latest=False) -> Optional[ChapterList]:
        if not force_latest:
            feed = self.database.get_manga_feed(identifier)
            if feed is not None:
                return feed
        feed = self.connection.get_manga_feed(identifier, self.settings.web_client.translatedLanguage)
        if feed is not None:
            self.database.set_manga_feed(identifier, feed)
        return feed

    # ---------- next / previous chapter ----------

    @staticmethod
    def resolve_chapter_id(chapter):
        if chapter["isUnavailable"] or not chapter["id"]:
            return chapter["others"][0] if chapter["others"] else None
        return chapter["id"]

    @staticmethod
    def get_adjacent_chapter_id(
            *,
            volumes,
            volume,
            current_volume_chapters,
            current_chapter_index,
            direction
    ):
        """
        MangaDex aggregate chapters are sorted in descending order.
        Index 0 = highest chapter in volume.
        direction:
            -1 -> next chapter
             1 -> previous chapter
        """
        if direction not in (-1, 1):
            raise ValueError("Only 1 and -1 is supported as an direction. -1 -> next. 1 -> prev")

        keys = list(current_volume_chapters.keys())
        target_index = current_chapter_index + direction

        if 0 <= target_index < len(keys):
            return MangaRepository.resolve_chapter_id(current_volume_chapters[keys[target_index]])

        volume_keys = list(volumes.keys())
        volume_index = volume_keys.index(volume) + direction

        if volume_index < 0 or volume_index >= len(volume_keys):
            return None

        adjacent_volume_chapters = volumes[volume_keys[volume_index]]["chapters"]
        if not adjacent_volume_chapters:
            return None

        chapter_keys = list(adjacent_volume_chapters.keys())
        chapter = adjacent_volume_chapters[chapter_keys[-1] if direction == -1 else chapter_keys[0]]
        return MangaRepository.resolve_chapter_id(chapter)

    def get_manga_aggregate(self, muuid, params) -> Optional[dict]:
        str_params = json.dumps(params)
        connection_aggregate = self.connection.get_manga_aggregate(muuid, params=params)
        if connection_aggregate is not None:
            self.database.set_manga_aggregate(muuid, str_params, json.dumps(connection_aggregate))
            return connection_aggregate

        database_aggregate = self.database.get_manga_aggragate(muuid, str_params)
        if database_aggregate is None:
            self.settings.runtime.logger.log(warning,
                                     "Could not fetch aggregate and there is no local saved. When reading it will "
                                     "result to redirection to the manga instead of next chapter. Connect to internet "
                                     "to resolve.")
        return database_aggregate

    def get_next_prev(self, identifier: ChapterIdentifier, is_for_local: bool) -> Tuple[Optional[dict], Optional[dict]]:
        """
        This function walks the aggregate provided from mangadex and gets next and prev chapter. Thanks to this
        if manga has multiple chapters it will go to next one with the bonus of keeping the same scanlation group
        if possible if not it will choose first one in the list `others`

        if my implementation is right it should be exact same function as mangadex
        """
        if is_for_local:
            muuid = self.database.chapter_to_manga_identifier(identifier)
        else:
            muuid = self.connection.get_manga_uuid_from_chapter(identifier)
        if muuid is None:
            return None, None
        feed = self.get_manga_feed(muuid, force_latest=not is_for_local)
        if feed is None:
            return None, None

        current_chapter: Optional[Chapter] = next((chap for chap in feed.data if chap.id == identifier), None)
        if current_chapter is None:
            return None, None

        params = {"translatedLanguage[]": self.settings.web_client.translatedLanguage}
        current_chapter_groups = get_relationships(current_chapter.relationships, "scanlation_group")
        if current_chapter_groups is not None:
            params["groups[]"] = [group.id for group in current_chapter_groups]

        aggregate = self.get_manga_aggregate(muuid, params)
        if aggregate is None:
            return None, None

        volumes = aggregate["volumes"]
        # if no volume is set mangadex expects string 'none' not json null
        volume = current_chapter.attributes.volume or "none"
        chapter = current_chapter.attributes.chapter
        if volume not in volumes or chapter not in volumes[volume]["chapters"]:
            self.settings.runtime.logger.log(warning, f"Chapter {chapter} in volume {volume} not found in aggregate")
            return None, None
        current_volume_chapters = volumes[volume]["chapters"]
        current_chapter_index = list(current_volume_chapters.keys()).index(chapter)

        def adjacent(direction):
            uuid = self.get_adjacent_chapter_id(
                volumes=volumes,
                volume=volume,
                current_volume_chapters=current_volume_chapters,
                current_chapter_index=current_chapter_index,
                direction=direction
            )
            return {"uuid": uuid, "local": self.database.is_chapter_downloaded(uuid)}

        return adjacent(-1), adjacent(1)

    # ---------- discovery ----------

    async def _fetch_and_store_cover(self, session, identifier: MangaIdentifier, cover_url: str) -> None:
        async with session.get(cover_url) as resp:
            resp.raise_for_status()
            self.database.set_cover_art(identifier, COVER_ART_512_SIZE, await resp.read())

    async def popular_new_titles(self) -> Optional[MangaList]:
        popular = self.connection.get_popular_new_titles()
        if popular is None:
            return None

        async with aiohttp.ClientSession() as session:
            tasks = []
            for manga in popular.data:
                if self.database.get_cover_art(manga.id, COVER_ART_512_SIZE):
                    continue
                for relationship in get_relationships(manga.relationships, "cover_art") or []:
                    cover_url = f"https://mangadex.org/covers/{manga.id}/{relationship.attributes['fileName']}.512.jpg"
                    tasks.append(self._fetch_and_store_cover(session, manga.id, cover_url))
            if tasks:
                await asyncio.gather(*tasks)

        return popular

    def search_manga(self, params: dict) -> Optional[dict]:
        result = self.connection.search_manga_advanced(params)
        if result is None:
            return None
        return {
            "total": result.total,
            "limit": result.limit,
            "offset": result.offset,
            "data": [self.localize_manga(manga) for manga in result.data]
        }

    def get_tags(self) -> Optional[dict]:
        """Returns tags grouped by their group (genre, theme, format, content) sorted by name"""
        tags = self.connection.get_tags()
        if tags is None:
            return None
        grouped = {}
        for tag in tags:
            grouped.setdefault(tag.attributes.group, []).append({
                "id": tag.id,
                "name": self.localize(tag.attributes.name)
            })
        for group in grouped.values():
            group.sort(key=lambda tag: tag["name"] or "")
        return grouped

    def search_authors(self, name: str) -> Optional[List[dict]]:
        return self.connection.search_authors(name)

    def get_latest_updated_chapters(self) -> Optional[ChapterList]:
        return self.connection.get_latest_updated_chapters()

    # ---------- user (requires credentials) ----------

    def is_authenticated(self) -> bool:
        return self.credential_manager.validate_token(self.credential_manager.token)

    def sync_libraries(self, manga_uuids: List[str] = None):
        if not self.is_authenticated():
            return None
        if not manga_uuids:
            manga_uuids = [manga[0] for manga in self.database.all_manga_in_db() or []]
        self.connection.sync_custom_list(manga_uuids)

    @perf_test
    def get_updates(self, limit, offset) -> Optional[ChapterList]:
        if not self.is_authenticated():
            self.settings.runtime.logger.log(info, "Credentials are not set")
            return None
        sync_list = self.connection.get_sync_list()
        if sync_list is None:
            self.settings.runtime.logger.log(warning, "Sync list does not exist yet. Open library to create it")
            return None
        feed = self.connection.get_custom_list_feed(sync_list.id, limit, offset)
        if feed is None:
            self.settings.runtime.logger.log(warning, "Could not get the feed")
        return feed
