try:
    import os
    import sys
    from pathlib import Path

    # The `rewrite` package must stay importable after the chdir below. The debug reloader restarts the server
    # with `python -m rewrite.frontend.server` from the new working directory, so it inherits this PYTHONPATH
    project_root = str(Path(__file__).resolve().parents[2])
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [project_root, os.environ.get("PYTHONPATH")]))

    # Ensure all files (database, settings, etc.) are created in the folder containing server.py
    os.chdir(Path(__file__).parent)
except Exception as e:
    print("Could not set dir to 'server.py' parent folder")
    exit(1)

import asyncio
import base64
import json
import time
from dataclasses import asdict
from datetime import timedelta
from typing import Optional

from flask import Flask, jsonify, render_template, request, make_response, stream_with_context, Response, \
    session, redirect
from werkzeug.security import check_password_hash, generate_password_hash

from rewrite.backend.connection import MangaDownloadJob
from rewrite.backend.repository import MangaRepository
from rewrite.backend.schemas import COVER_ART_MAX_SIZE, COVER_ART_256_SIZE, COVER_ART_512_SIZE, MangaAttributes, \
    from_json
from rewrite.backend.settings import credentials_from_json, save_credentials, save_settings, clear_keyring
from rewrite.backend.utils import debug, info, error, is_uuid4, critical, settings_to_jsonable_dict, warning, \
    get_relationships

template_dir = os.path.join(os.getcwd(), 'gui')

server = Flask(__name__, static_folder=template_dir, template_folder=template_dir)

repository = MangaRepository()
logger = repository.settings.logger

if repository.settings.requireAuth:
    if repository.settings.authPassword is None:
        logger.log(critical, "Auth is enabled but no password set. Aborting!")
        exit(1)
    if len(repository.settings.authPassword) <= 6:
        logger.log(warning, "Auth is enabled but the password is short. This is not secure!")

    AUTH_HASH = generate_password_hash(repository.settings.authPassword)

server.permanent_session_lifetime = timedelta(hours=12)

server.config.update(
    SECRET_KEY=os.urandom(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

# MangaDex refuses limit + offset over 10 000
SEARCH_MAX_RESULTS = 10_000
SEARCH_MAX_LIMIT = 100

# query args of /api/search/advanced that are forwarded to MangaDex as they are
SEARCH_LIST_PARAMS = ("includedTags[]", "excludedTags[]", "status[]", "publicationDemographic[]", "contentRating[]",
                      "originalLanguage[]", "availableTranslatedLanguage[]", "authors[]", "artists[]")
SEARCH_UUID_LIST_PARAMS = {"includedTags[]", "excludedTags[]", "authors[]", "artists[]"}
SEARCH_ORDER_FIELDS = {"relevance", "latestUploadedChapter", "title", "rating", "followedCount", "createdAt", "year",
                       "updatedAt"}


# ---------- helpers ----------

def api_error(message: str, code: int = 400):
    return {"status": "error", "response": message}, code


def json_body() -> Optional[dict]:
    """Returns the JSON body of the request or None when it is missing or not an object"""
    data = request.get_json(force=True, silent=True)
    return data if isinstance(data, dict) else None


def render_page(template: str, **context):
    return render_template(template, darktheme=repository.settings.darkTheme, **context)


def image_response(content: bytes, filename: str):
    response = make_response(content)
    response.headers.set("Content-Type", "image/png")
    response.headers.set("Content-Disposition", "inline", filename=filename)
    return response


def page_render_mode(attributes: Optional[MangaAttributes]) -> str:
    if attributes is not None:
        for tag in attributes.tags:
            if tag.attributes.group == "format" and tag.attributes.name.get("en") == "Long Strip":
                return "LONG_STRIP"
    return "NORMAL"


def push_download_job(muuid: str) -> bool:
    chapter_list = repository.get_chapter_list(muuid)
    if chapter_list is None:
        logger.log(error, f"Could not get chapter list of {muuid}. Job not added")
        return False
    repository.downloader.queue.put(
        MangaDownloadJob(
            muuid,
            repository.get_manga_attributes(muuid),
            chapter_list,
            repository.database.get_manga_job(muuid),
            repository.settings
        )
    )
    return True


# ---------- auth for the web ui ----------

@server.before_request
def require_auth():
    if not repository.settings.requireAuth:
        return
    if request.path in ("/login", "/login/check"):
        return
    # Stylesheets must load before login, otherwise the login page renders unstyled
    if request.endpoint == "static" and (request.view_args or {}).get("filename", "").startswith("css/"):
        return
    if not session.get("authenticated"):
        return redirect("/login")


@server.route("/login")
def login():
    if not repository.settings.requireAuth:
        return api_error("Auth is not enabled")
    return render_page("login.html")


@server.route("/login/check", methods=["POST"])
def login_check():
    if not repository.settings.requireAuth:
        return api_error("Auth is not enabled")

    data = json_body()
    if data is None:
        return api_error("Invalid JSON body")
    if not data.get("password"):
        return api_error("JSON body does not have password")
    if not check_password_hash(AUTH_HASH, data["password"]):
        return api_error("bad password", 401)

    session["authenticated"] = True
    return {"status": "ok", "response": "Session authenticated"}


@server.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


# ---------- pages ----------

@server.route("/")
def landing():
    return render_page("index.html")


@server.route("/search")
def advanced_search():
    return render_page("search.html", content_rating=repository.settings.contentRating)


@server.route("/library")
def library():
    return render_page("library.html")


@server.route("/downloader/manager")
def download_manager():
    return render_page("download-manager.html", back=request.args.get("from", "/"))


@server.route("/auth")
def authorize():
    return render_page("auth.html", back_redirect=request.args.get("from", "/"))


@server.route("/updates")
def updates():
    # without credentials the page itself explains what is missing
    return render_page("updates.html")


@server.route("/config")
def config():
    return render_page("config.html")


@server.route("/manga/<muuid>")
def manga_page(muuid):
    if not is_uuid4(muuid):
        return api_error("uuid is not a valid uuid4")
    manga = repository.get_manga_attributes(muuid)
    if not manga:
        return api_error("Manga could not be found", 404)

    return render_page("manga.html",
                       muuid=muuid,
                       name=repository.localize(manga.title, manga.altTitles),
                       description=repository.localize(manga.description),
                       back_redirect=request.args.get("from", "/"))


@server.route("/read/<chapteruuid>", defaults={"page": 1})
@server.route("/read/<chapteruuid>/<page>")
def read_manga(chapteruuid, page):
    if not is_uuid4(chapteruuid):
        return api_error("chapter uuid is not valid uuid4")
    try:
        from_end = bool(request.args.get("end", False))
    except ValueError:
        return api_error("'local' must be boolean int (1 or 0)")

    ids = {}
    # ids are passed and filled with data in the function
    attributes = repository.get_chapter_attributes(chapteruuid, ids)
    if not attributes:
        return api_error("Data not in database", 404)
    muuid, pages, chapter_no = ids["muuid"], attributes.pages, attributes.chapter
    manga_attributes = repository.get_manga_attributes(muuid)

    return render_page("read.html",
                       cuuid=chapteruuid,
                       pages=pages,
                       muuid=muuid,
                       chapter_no=chapter_no,
                       page=pages if from_end else page,
                       page_render=page_render_mode(manga_attributes),
                       local=1)


# ---------- manga ----------

@server.route("/manga/<muuid>/info")
def get_manga_info(muuid):
    if not is_uuid4(muuid):
        return api_error("manga uuid is not valid uuid4")

    feed = repository.get_manga_feed(muuid, force_latest=True) or repository.get_manga_feed(muuid)
    if not feed:
        return api_error("Could not get feed")

    downloaded_pages = repository.get_downloaded_pages(muuid)
    downloaded_lookup = {page[0]: page[1:] for page in downloaded_pages}
    user_and_groups = repository.database.get_user_and_groups(list(downloaded_lookup.keys()))
    read_chapters = repository.database.get_manga_read_chapters(muuid) or []

    def first_relationship(chapter, relationship_type) -> dict:
        found = get_relationships(chapter.relationships, relationship_type)
        if not found or found[0].attributes is None:
            return {}
        return found[0].attributes | {"id": found[0].id}

    chapters = []
    for chapter in feed.data:
        lookup = downloaded_lookup.get(chapter.id)
        if lookup is not None:
            title, volume, chapter_no = lookup[:3]
            user = user_and_groups[chapter.id]["user"]
            scanlation_group = user_and_groups[chapter.id]["scanlation_group"]
        else:
            title, volume, chapter_no = chapter.attributes.title, chapter.attributes.volume, chapter.attributes.chapter
            user = first_relationship(chapter, "user")
            scanlation_group = first_relationship(chapter, "scanlation_group")

        chapters.append({
            "identifier": chapter.id,
            "title": title,
            "volume": volume,
            "chapter": chapter_no,
            "user": user,
            "scanlation_group": scanlation_group,
            "read_status": chapter.id in read_chapters,
            "local": lookup is not None
        })
    return jsonify(chapters), 200


@server.route("/manga/<muuid>/attributes")
def manga_attributes(muuid):
    attributes = repository.get_manga_attributes(muuid)
    if not attributes:
        return api_error("Could not fetch attributes", 500)
    attributes.title = repository.localize(attributes.title, attributes.altTitles)
    return jsonify(asdict(attributes)), 200


@server.route("/manga/delete/<muuid>")
def delete_manga(muuid):
    if not repository.database.delete_manga(muuid):
        return api_error("Could not delete manga", 500)
    return {"status": "ok"}, 200


@server.route("/manga/read-status", methods=["POST"])
def read_status():
    data = json_body()
    if data is None:
        return api_error("Endpoint requires json")
    if "cuuid" not in data or "read_state" not in data:
        return api_error("Endpoint requires 'cuuid' and 'read_state'")
    if not is_uuid4(data["cuuid"]):
        return api_error("'cuuid' must be valid uuid4")

    read_state = bool(data["read_state"])
    change_all = request.args.get("all", "0") == "1"

    cuuid = data["cuuid"]
    chapter = repository.database.get_chapter_attribute_raw(cuuid)
    # chapters that were never downloaded are not in the database, the page sends the manga id for them
    muuid = chapter[1] if chapter else data.get("muuid")
    if not is_uuid4(muuid):
        return api_error("Chapter is not in database and body does not contain valid 'muuid'")

    if change_all:
        if read_state:
            repository.database.add_manga_read_records(muuid)
        else:
            repository.database.remove_manga_read_records(muuid)
        return {"status": "ok", "response": "Changed all read statuses"}

    contains_status = repository.database.get_chapter_read_status(cuuid)
    if contains_status is None and read_state:
        repository.database.add_read_record(muuid, cuuid)
    elif contains_status and not read_state:
        repository.database.remove_read_record(muuid, cuuid)

    return {"status": "ok", "response": "Changed read state"}, 200


# ---------- reading ----------

@server.route("/page-image/<identifier>/<page>")
def get_chapter_image(identifier, page):
    if not page.isdigit():
        return api_error("page is not an number")
    image_binary = repository.database.get_page(identifier, int(page))
    if image_binary is None:
        return api_error("no image found", 404)
    return image_response(image_binary, f"{identifier}-{page}.png"), 200


@server.route("/page-images/<identifier>/")
def get_chapter_images(identifier):
    image_binary = repository.database.get_pages(identifier)
    if image_binary is None:
        return api_error("no image found", 404)
    start = time.perf_counter()
    data = {page: base64.b64encode(image).decode("ascii") for page, image in image_binary}
    logger.log(debug, f"packing took {(time.perf_counter() - start) * 1000}ms")
    return jsonify(data), 200


@server.route("/read/next-prev/<chapteruuid>")
def chapter_next_previous(chapteruuid):
    try:
        local = bool(int(request.args.get("local", 1)))
    except ValueError:
        return api_error("'local' must be boolean int (1 or 0)")

    next_dict, prev_dict = repository.get_next_prev(chapteruuid, local)
    next_prev = {}
    if next_dict:
        next_prev["next"] = next_dict["uuid"]
        next_prev["next_local"] = int(bool(next_dict["local"]))
    if prev_dict:
        next_prev["prev"] = prev_dict["uuid"]
        next_prev["prev_local"] = int(bool(prev_dict["local"]))
    return jsonify(next_prev), 200

@server.route("/reader/can-read/<chapteruuid>")
def reader_can_read(chapteruuid):
    return {"status": "success", "response": repository.database.is_chapter_downloaded(chapteruuid)}, 200

@server.route("/reader/request-read/<chapteruuid>")
def reader_request_read(chapteruuid):
    if repository.database.is_chapter_downloaded(chapteruuid):
        return {"status": "success", "response": "Chapter already downloaded"}, 200
    # External chapter downloading
    chapter = repository.connection.get_chapter(chapteruuid)
    manga_relationships = get_relationships(chapter.relationships, "manga") if chapter else None
    if not manga_relationships:
        return api_error("Could not fetch chapter", 502)
    muuid, pages, chapter_no = manga_relationships[0].id, chapter.attributes.pages, chapter.attributes.chapter

    if not repository.database.is_chapter_downloaded(chapteruuid) and \
            not repository.download_chapter(muuid, chapteruuid):
        return api_error("Could not download chapter", 502)

    return {"status": "success", "response": "Chapter downloaded"}, 200

@server.route("/reader/stream")
def reader_stream():
    def event_stream():
        last_stream = None
        while True:
            stream_to_send = f"data: {json.dumps(repository.connection.currently_downloading_chapter)}\n\n"
            if stream_to_send != last_stream:
                yield stream_to_send
                last_stream = stream_to_send
            time.sleep(0.25)

    return Response(
        stream_with_context(event_stream()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache"}
    )


# ---------- downloader ----------

def job_identifier_from_body(key: str):
    """Returns (identifier, None) or (None, error response)"""
    data = json_body()
    if data is None:
        return None, api_error("Invalid JSON body")
    if not is_uuid4(data.get(key)):
        return None, api_error(f"'{key}' is missing or not valid uuid4")
    return data[key], None


@server.route("/downloader/push-job", methods=["POST"])
def push_job():
    muuid, err = job_identifier_from_body("id")
    if err:
        return err
    working_on = repository.downloader.currently_working_on
    if working_on and working_on["id"] == muuid:
        return api_error("id is already in queue")
    if not push_download_job(muuid):
        return api_error("Could not fetch chapter list", 502)
    return {"status": "success"}, 200


@server.route("/downloader/pop-job", methods=["POST"])
def pop_job():
    muuid, err = job_identifier_from_body("identifier")
    if err:
        return err
    repository.downloader.queue.remove_job(muuid)
    return {"status": "success", "response": "popped job"}, 200


@server.route("/downloader/push-to-top", methods=["POST"])
def push_to_top():
    muuid, err = job_identifier_from_body("identifier")
    if err:
        return err
    repository.downloader.queue.push_to_front(muuid)
    return {"status": "success", "response": "pushed job to top"}, 200


@server.route("/downloader/contains", methods=["POST"])
def downloader_contains():
    muuid, err = job_identifier_from_body("id")
    if err:
        return err
    state = repository.downloader.get_downloader_state()
    working_on = state["currently_working_on"]
    contains = muuid in state["queue"] or (working_on is not None and working_on["id"] == muuid)
    return {"status": "success", "data": {"contains": contains}}, 200


@server.route("/downloader/start")
def start_download():
    repository.downloader.start()
    return {"status": "success", "response": "started downloader"}, 200


@server.route("/downloader/stop")
def stop_download():
    repository.downloader.stop()
    return {"status": "success", "response": "stopped downloader"}, 200


@server.route("/downloader/get-state")
def get_state():
    return repository.downloader.get_downloader_state(), 200


@server.route("/downloader/stream")
def downloader_stream():
    def event_stream():
        last_stream = None
        while True:
            stream_to_send = f"data: {json.dumps(repository.downloader.get_downloader_state())}\n\n"
            if stream_to_send != last_stream:
                yield stream_to_send
                last_stream = stream_to_send
            time.sleep(0.25)

    return Response(
        stream_with_context(event_stream()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache"}
    )


# ---------- library ----------

@server.route("/library/data")
def library_data():
    to_send = {}
    for muuid, title, alt_titles, description, *_ in repository.database.all_manga_in_db() or []:
        if not repository.database.get_downloaded_chapters(muuid):
            continue
        # Sometimes titles are dict but just plain string of the name
        try:
            title = json.loads(title)
        except json.JSONDecodeError:
            pass
        to_send[muuid] = [
            repository.localize(title, json.loads(alt_titles)),
            repository.localize(json.loads(description))
        ]

    repository.sync_libraries(list(to_send.keys()))
    return {"status": "success", "response": to_send}


@server.route("/library/update")
def library_update():
    mangas = repository.database.all_manga_in_db()
    if not mangas:
        return api_error("No downloaded manga")
    for manga in mangas:
        push_download_job(manga[0])
    return {"status": "success", "response": "Mangas added to download queue"}, 200


@server.route("/local-port")
def local_port():
    # test function that will "port" all followed mangas to local
    if not repository.is_authenticated():
        return api_error("Invalid credentials", 403)
    followed = repository.connection.get_followed_manga()
    if followed is None:
        return api_error("Could not fetch followed manga", 502)

    for manga in followed.data:
        if repository.database.get_downloaded_chapters(manga.id):
            logger.log(info, f"Skipping {manga.id}")
            continue
        push_download_job(manga.id)
        time.sleep(1)
    return {"status": "ok"}, 200


# ---------- mangadex credentials ----------

@server.route("/auth/check")
def check_auth():
    if repository.is_authenticated():
        return {"status": "ok"}, 200
    return {"status": "error"}, 401


@server.route("/auth/set-credentials", methods=["POST"])
def set_credentials():
    data = json_body()
    if data is None:
        return api_error("Endpoint requires json")
    credentials = credentials_from_json(data)
    repository.credential_manager.set_credentials(credentials)
    if not repository.is_authenticated():
        return api_error("invalid credentials", 401)
    save_credentials(credentials)
    return {"status": "ok", "response": "credentials set"}, 200


@server.route("/auth/null-credentials")
def null_credentials():
    clear_keyring()
    return {"status": "ok", "response": "credentials nulled"}, 200


# ---------- settings ----------

@server.route("/config/data", methods=["GET", "POST"])
def config_data():
    settings = repository.settings
    if request.method == "GET":
        return jsonify(settings_to_jsonable_dict(settings)), 200

    request_data = json_body()
    if request_data is None:
        return api_error("Json is invalid")

    old_database_path = settings.databasePath

    settings.cacheTokenToDisk = bool(request_data.get("cacheTokenToDisk", False))
    settings.logLevel = max(min(7, int(request_data.get("logLevel", 1))), 1)
    settings.logger.log_level = settings.logLevel
    settings.fileLogger = bool(request_data.get("fileLogger", False))
    settings.logger.change_file_logger(settings.fileLogger)
    settings.darkTheme = bool(request_data.get("darkTheme", True))
    settings.databasePath = str(request_data.get("databasePath", "."))

    save_settings(settings)

    if old_database_path != settings.databasePath:
        repository.database.change_path(settings.databasePath)

    return {"status": "ok", "response": "Settings saved"}, 200


@server.route("/config/select-database-folder", methods=["GET", "POST"])
def select_database_folder():
    # imported lazily so the server can run on machines without a display / tk
    from tkinter import filedialog

    directory_path = filedialog.askdirectory(title="Select a folder to store the database in")
    return {"status": "ok", "path": directory_path or repository.settings.databasePath}, 200


# ---------- /api/ routes are mostly reliant on the mangadex api, basically just interfaced and renamed ----------

@server.route("/api/latest-updated-chapters")
def latest_updated_chapters():
    chapter_list = repository.get_latest_updated_chapters()
    if chapter_list is None:
        return api_error("Could not get latest updated chapters", 502)
    chapters = []
    for chapter in chapter_list.data:
        new_chapter = asdict(chapter)
        new_chapter["attributes"]["title"] = repository.localize(chapter.attributes.title)
        for relationship in new_chapter["relationships"]:
            if relationship["type"] == "manga" and relationship["attributes"] is not None:
                attrs = relationship["attributes"]
                attrs["title"] = repository.localize(attrs["title"], attrs["altTitles"])
        chapters.append(new_chapter)
    return jsonify(chapters), 200


@server.route("/api/updates/data")
def updates_data():
    if not repository.is_authenticated():
        return api_error("MangaDex credentials are not set", 401)
    limit = request.args.get("limit", 32, type=int)
    offset = request.args.get("offset", 0, type=int)
    feed = repository.get_updates(limit, offset)
    if not feed:
        logger.log(error, "couldn't get updates")
        return api_error("no updates found", 404)
    return jsonify(asdict(feed)), 200


@server.route("/api/popular-new-titles")
def popular_new_titles():
    popular = asyncio.run(repository.popular_new_titles())
    if popular is None:
        return api_error("Could not fetch popular new titles", 502)
    return jsonify([repository.localize_manga(manga) for manga in popular.data if manga]), 200


@server.route("/api/search/manga", methods=["POST"])
def search():
    data = json_body()
    if data is None:
        return api_error("Invalid JSON body")
    search_term = data.get("searchTerm")
    if not search_term:
        return api_error("Missing or empty 'searchTerm'")

    limit = request.args.get("limit", 5, type=int)
    if not 1 <= limit <= 50:
        return api_error("Limit must be between 1 and 50")

    result = repository.search_manga({"title": search_term, "limit": limit})
    if result is None:
        return api_error("Search failed", 502)
    return jsonify(result["data"]), 200


@server.route("/api/search/advanced")
def search_advanced():
    args = request.args
    params = {}

    limit = args.get("limit", 32, type=int)
    offset = args.get("offset", 0, type=int)
    if not 1 <= limit <= SEARCH_MAX_LIMIT:
        return api_error(f"'limit' must be between 1 and {SEARCH_MAX_LIMIT}")
    if offset < 0 or offset + limit > SEARCH_MAX_RESULTS:
        return api_error(f"MangaDex only allows browsing the first {SEARCH_MAX_RESULTS} results")
    params["limit"], params["offset"] = limit, offset

    if args.get("title", "").strip():
        params["title"] = args["title"].strip()
    if args.get("year", "").isdigit():
        params["year"] = int(args["year"])
    if args.get("hasAvailableChapters") in ("1", "true"):
        params["hasAvailableChapters"] = "true"
    for mode in ("includedTagsMode", "excludedTagsMode"):
        if args.get(mode) in ("AND", "OR"):
            params[mode] = args[mode]

    for key in SEARCH_LIST_PARAMS:
        values = [value for value in args.getlist(key) if value]
        if key in SEARCH_UUID_LIST_PARAMS and not all(is_uuid4(value) for value in values):
            return api_error(f"'{key}' must contain only uuid4 values")
        if values:
            params[key] = values

    order_field, _, direction = args.get("order", "").partition(".")
    if order_field in SEARCH_ORDER_FIELDS and direction in ("asc", "desc"):
        if order_field == "relevance" and "title" not in params:
            # relevance without title is meaningless, mangadex rejects it
            order_field, direction = "followedCount", "desc"
        params[f"order[{order_field}]"] = direction

    result = repository.search_manga(params)
    if result is None:
        return api_error("Search failed", 502)
    return jsonify(result), 200


@server.route("/api/manga/tags")
def manga_tags():
    tags = repository.get_tags()
    if tags is None:
        return api_error("Could not fetch tags", 502)
    response = jsonify(tags)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response, 200


@server.route("/api/search/authors")
def search_authors():
    name = request.args.get("name", "").strip()
    if not name:
        return api_error("Missing or empty 'name'")
    authors = repository.search_authors(name)
    if authors is None:
        return api_error("Could not search authors", 502)
    return jsonify(authors), 200


@server.route("/api/manga/cover/<identifier>")
def get_cover_art(identifier):
    if not is_uuid4(identifier):
        return api_error("Invalid identifier")

    size = request.args.get("size", COVER_ART_256_SIZE, type=int)
    if size not in (COVER_ART_MAX_SIZE, COVER_ART_256_SIZE, COVER_ART_512_SIZE):
        size = COVER_ART_MAX_SIZE

    image_binary = repository.get_cover_art(identifier, size)
    if not image_binary:
        return api_error("No image found", 404)

    response = image_response(image_binary, f"{identifier}.png")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response, 200


@server.route("/api/manga/<muuid>/recommendation")
def recommendation(muuid):
    recommendations = repository.connection.get_recommendation(muuid)
    if recommendations is None:
        return api_error("Could not fetch recommendations", 502)
    # Sort by best matches
    recommendations.data.sort(key=lambda rec: rec.attributes.score, reverse=True)
    recommendation_map = {}
    for rec in recommendations.data:
        for manga_relationship in get_relationships(rec.relationships, "manga") or []:
            if manga_relationship.id != muuid and manga_relationship.attributes is not None:
                attrs = manga_relationship.attributes
                recommendation_map[manga_relationship.id] = repository.localize(attrs["title"], attrs["altTitles"])
    return recommendation_map


@server.route("/api/manga")
def manga():
    params = {}
    if "ids[]" in request.args:
        params["ids[]"] = request.args.getlist("ids[]")
    if "limit" in request.args:
        params["limit"] = request.args.get("limit", 100, type=int)
    if "includes[]" in request.args:
        params["includes[]"] = request.args.getlist("includes[]")

    manga_list = repository.connection.get_manga(params)
    if manga_list is None:
        return api_error("Could not fetch manga", 502)
    return asdict(manga_list)


if __name__ == "__main__":
    use_actual_server = False
    try:
        if not use_actual_server:
            server.run(threaded=True, debug=True)
        else:
            from waitress import serve

            serve(server, host="localhost", port=5000, threads=os.cpu_count())
    finally:
        repository.downloader.exit()  # signals the thread for exit
        # this will wake up the thread because it is most likely waiting for queue.pop()
        repository.downloader.queue.put(None)
