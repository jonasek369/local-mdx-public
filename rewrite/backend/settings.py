import json
import os
from dataclasses import dataclass
from typing import Optional, Callable, List

from rewrite.backend.utils import Logger, warning, error, settings_to_jsonable_dict
import keyring

@dataclass
class WebClientSettings:
    contentRating: List[str]
    translatedLanguage: List[str]
    darkTheme: bool



@dataclass
class ServerSettings:
    cacheTokenToDisk: bool
    logLevel: int
    fileLogger: bool
    requireAuth: bool
    authPassword: Optional[str]
    databasePath: str


@dataclass
class RuntimeShareSettings:
    onMangaDownloadFinishHandler: Optional[Callable]
    logger: Logger


@dataclass
class Settings:
    web_client: WebClientSettings
    server: ServerSettings
    runtime: RuntimeShareSettings

@dataclass
class MangadexCredentials:
    username: Optional[str]
    password: Optional[str]
    clientId: Optional[str]
    clientSecret: Optional[str]

    def is_valid(self) -> bool:
        return all([self.username, self.password, self.clientId, self.clientSecret])


def load_settings(path = "settings.json") -> Settings:
    try:
        with open(path, 'r') as f:
            json_settings = json.load(f)

        web_client_settings_json = json_settings.get("web_client", {})
        web_client = WebClientSettings(
            web_client_settings_json.get('contentRating', ["safe", "suggestive", "erotica"]),
            web_client_settings_json.get('translatedLanguage', ["en"]),
            web_client_settings_json.get('darkTheme', True)
        )
        server_settings_json = json_settings.get("server", {})
        server = ServerSettings(
            server_settings_json.get('cacheTokenToDisk', False),
            server_settings_json.get('logLevel', 1),
            server_settings_json.get('fileLogger', False),
            server_settings_json.get("requireAuth", False),
            server_settings_json.get("authPassword", None),
            server_settings_json.get("databasePath", ".")
        )
        runtime = RuntimeShareSettings(
            None,
            Logger(server.logLevel, server.fileLogger)
        )

        return Settings(
            web_client,
            server,
            runtime
        )
    except (FileNotFoundError, json.decoder.JSONDecodeError):
        Logger().log(warning, f"Could not find settings.json in {os.path.join(os.getcwd(), path)} using default")
        # return default if we cant find the settings
        web_client = WebClientSettings(
            ["safe", "suggestive", "erotica"],
            ["en"],
            True
        )
        server = ServerSettings(
            False,
            1,
            False,
            False,
            None,
            "."
        )
        runtime = RuntimeShareSettings(
            None,
            Logger(server.logLevel, server.fileLogger)
        )

        default = Settings(
            web_client,
            server,
            runtime
        )
        save_settings(default)
        default.runtime.logger.log(warning, "Create settings.json with default values")
        return default


def save_settings(settings: Settings) -> bool:
    try:
        json_dict = settings_to_jsonable_dict(settings)
        with open('settings.json', 'w') as f:
            json.dump(json_dict, f, indent=4)
        return True
    except Exception as e:
        Logger().log(error, f"Could not save settings.json: {e}")
        return False


def load_credentials() -> MangadexCredentials:
    try:
        return MangadexCredentials(
            username=keyring.get_password("LocalMangaDex", "username"),
            password=keyring.get_password("LocalMangaDex", "password"),
            clientId=keyring.get_password("LocalMangaDex", "client_id"),
            clientSecret=keyring.get_password("LocalMangaDex", "client_secret"),
        )
    except FileNotFoundError:
        Logger().log(warning, f"Could not find mangadex_account.json in {os.getcwd()} using empty credentials")
        return MangadexCredentials(None, None, None, None)


def clear_keyring():
    try:
        keyring.delete_password("LocalMangaDex", "username")
        keyring.delete_password("LocalMangaDex", "password")
        keyring.delete_password("LocalMangaDex", "client_id")
        keyring.delete_password("LocalMangaDex", "client_secret")
    except keyring.errors.PasswordDeleteError:
        Logger().log(warning, "Keyring not found")


def credentials_from_json(_json):
    return MangadexCredentials(
        _json.get("username", None),
        _json.get("password", None),
        _json.get("client_id", None),
        _json.get("client_secret", None),
    )


def save_credentials(credentials: MangadexCredentials):
    keyring.set_password("LocalMangaDex", "username", credentials.username)
    keyring.set_password("LocalMangaDex", "password", credentials.password)
    keyring.set_password("LocalMangaDex", "client_id", credentials.clientId)
    keyring.set_password("LocalMangaDex", "client_secret", credentials.clientSecret)
