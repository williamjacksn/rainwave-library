import datetime as dt
import functools
import io
import itertools
import json
import os
import pathlib
import secrets
import sqlite3
import string
import textwrap
import time
import typing
import urllib.parse
from contextlib import closing

import flask
import httpx
import mutagen.id3
import waitress
import werkzeug.middleware.proxy_fix
import xlsxwriter

import rainwave_library.components
import rainwave_library.models

app = flask.Flask(__name__)
app.wsgi_app = werkzeug.middleware.proxy_fix.ProxyFix(
    app.wsgi_app, x_for=1, x_proto=1, x_port=1
)

_IDENTITY_SESSION_KEYS = (
    "discord_id",
    "discord_username",
    "discord_display_name",
    "discord_avatar_url",
    "role",
)

storage_dir = pathlib.Path(os.getenv("STATE_DIRECTORY") or ".local")
app.config["STORAGE_CNX"] = os.getenv(
    "STORAGE_CNX", str(storage_dir / "rainwave-library.db")
)

rainwave_library.models.storage.connection_init(app.config["STORAGE_CNX"])
storage_cnx = rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
try:
    rainwave_library.models.storage.migrate(storage_cnx)
    app.secret_key = rainwave_library.models.storage.setting_get(
        storage_cnx, "app/secret-key"
    )
    app.config["PREFERRED_URL_SCHEME"] = (
        rainwave_library.models.storage.setting_get(storage_cnx, "app/url-scheme")
        or "https"
    )
    app.config["DISCORD_GUILD_ID"] = rainwave_library.models.storage.setting_get(
        storage_cnx, "discord/guild-id"
    )
    app.config["DISCORD_STAFF_ROLE_ID"] = rainwave_library.models.storage.setting_get(
        storage_cnx, "discord/staff-role-id"
    )
    app.config["LIBRARY_ROOT"] = pathlib.Path(
        rainwave_library.models.storage.setting_get(storage_cnx, "library/root")
        or "/icecast"
    )
    app.config["OPENID_CLIENT_ID"] = rainwave_library.models.storage.setting_get(
        storage_cnx, "openid/client-id"
    )
    app.config["OPENID_CLIENT_SECRET"] = rainwave_library.models.storage.setting_get(
        storage_cnx, "openid/client-secret"
    )
    rainwave_connection = rainwave_library.models.storage.setting_get(
        storage_cnx, "rainwave/connection"
    )
finally:
    storage_cnx.close()

app.config["RAINWAVE_DATABASE"] = rainwave_library.models.rainwave.connection_get(
    rainwave_connection or ""
)


def external_url_for(endpoint: str, *args, **kwargs) -> str:  # noqa: ANN002, ANN003
    return flask.url_for(
        endpoint,
        *args,
        _scheme=app.config["PREFERRED_URL_SCHEME"],
        _external=True,
        **kwargs,
    )


def _suggestion_discord_footer(suggestion_id: str) -> str:
    detail_url = external_url_for("suggestion_page", suggestion_id=suggestion_id)
    return f"\n-# [View suggestion details]({detail_url})"


def _suggestion_discord_message_send(
    suggestion_id: str,
    content: str,
    mentioned_user_ids: tuple[str, ...] = (),
) -> None:
    try:
        storage_cnx_ = rainwave_library.models.storage.connection_get(
            app.config["STORAGE_CNX"]
        )
        try:
            bot_token = rainwave_library.models.storage.setting_get(
                storage_cnx_, "discord/bot-token"
            )
            discord_channel_id = rainwave_library.models.storage.setting_get(
                storage_cnx_, "discord/music-suggestion-channel-id"
            )
        finally:
            storage_cnx_.close()

        if not bot_token or not discord_channel_id:
            app.logger.warning(
                "Could not announce suggestion %s because the Discord settings "
                "are incomplete",
                suggestion_id,
            )
            return

        rainwave_library.models.discord.send_message(
            bot_token,
            discord_channel_id,
            content + _suggestion_discord_footer(suggestion_id),
            mentioned_user_ids=mentioned_user_ids,
        )
    except Exception:
        app.logger.exception(
            "Could not send a Discord message for suggestion %s",
            suggestion_id,
        )


def _suggestion_created_announce(
    suggestion_id: str,
    *,
    title: str,
    channel_id: int,
    kind: str,
    requester_name: str | None,
    requester_discord_id: str | None,
) -> None:
    channel_name = rainwave_library.models.rainwave.channels.get(channel_id, "Unknown")
    kind_name = rainwave_library.models.suggestions.Suggestion.kind_labels.get(
        kind, kind
    )
    suggested_by = (
        f"<@{requester_discord_id}>"
        if requester_discord_id
        else requester_name or "Unknown"
    )
    content = "\n".join(
        (
            "**New music suggestion**",
            f"**Title:** {title.strip()}",
            f"**Channel:** {channel_name}",
            f"**Type:** {kind_name}",
            f"**Suggested by:** {suggested_by}",
        )
    )
    _suggestion_discord_message_send(
        suggestion_id,
        content,
        (requester_discord_id,) if requester_discord_id else (),
    )


def _suggestion_channel_name(
    suggestion: rainwave_library.models.suggestions.SuggestionDetail,
) -> str:
    channel_id = suggestion.primary_channel_id
    if channel_id is None and suggestion.channel_ids:
        channel_id = suggestion.channel_ids[0]
    return rainwave_library.models.rainwave.channels.get(channel_id, "Unknown")


def _suggestion_resolution_text(
    suggestion: rainwave_library.models.suggestions.SuggestionDetail,
    status: str,
) -> str:
    kind_label = rainwave_library.models.suggestions.Suggestion.kind_labels[
        suggestion.kind
    ].lower()
    subject = (
        f"<@{suggestion.requester_discord_id}> your"
        if suggestion.requester_discord_id
        else "The"
    )
    content = (
        f"{subject} {kind_label} suggestion **{suggestion.title}** "
        f"for the {_suggestion_channel_name(suggestion)} channel was {status}."
    )
    if status == "accepted" and suggestion.kind in {
        "new-album",
        "add-to-existing-album",
    }:
        content += " New music will be added to Rainwave in a future update."
    return content


def signed_in(f: typing.Callable) -> typing.Callable:
    @functools.wraps(f)
    def decorated_function(*args, **kwargs) -> werkzeug.Response:  # noqa: ANN002, ANN003
        if "role" not in flask.session:
            return flask.redirect(flask.url_for("index"))
        return f(*args, **kwargs)

    return decorated_function


def secure(f: typing.Callable) -> typing.Callable:
    @functools.wraps(f)
    def decorated_function(*args, **kwargs) -> werkzeug.Response:  # noqa: ANN002, ANN003
        if flask.session.get("role") != "staff":
            return flask.redirect(flask.url_for("index"))
        return f(*args, **kwargs)

    return decorated_function


@app.before_request
def before_request() -> None:
    app.logger.debug(f"{flask.request.method} {flask.request.path}")
    for k, v in flask.request.values.lists():
        if k != "csrf_token":
            app.logger.debug(f"{k}: {v}")
    flask.session.permanent = True
    flask.g.discord_id = flask.session.get("discord_id")
    flask.g.discord_username = flask.session.get("discord_username")
    flask.g.discord_display_name = flask.session.get("discord_display_name")
    flask.g.discord_avatar_url = flask.session.get("discord_avatar_url")
    flask.g.color_mode = rainwave_library.models.storage.USER_COLOR_MODE_DEFAULT
    if flask.g.discord_id:
        storage_cnx = rainwave_library.models.storage.connection_get(
            app.config["STORAGE_CNX"]
        )
        try:
            flask.g.color_mode = rainwave_library.models.storage.user_color_mode_get(
                storage_cnx,
                str(flask.g.discord_id),
            )
        finally:
            storage_cnx.close()


@app.route("/", methods=["GET"])
def index() -> werkzeug.Response | str:
    if "role" not in flask.session:
        return rainwave_library.components.sign_in()
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        setting = rainwave_library.models.storage.setting_get(
            con, rainwave_library.models.storage.WRAPPED_SHOW_ON_HOME_KEY
        )
    return rainwave_library.components.welcome(
        flask.session.get("role", "member"),
        show_wrapped=(setting or "").strip().lower() == "true",
    )


def _wrapped_viewer_listeners() -> list[rainwave_library.models.wrapped.LinkedListener]:
    if "role" not in flask.session or not flask.g.discord_id:
        return []
    return rainwave_library.models.wrapped.linked_listeners(
        app.config["RAINWAVE_DATABASE"], str(flask.g.discord_id)
    )


@app.route("/wrapped", methods=["GET", "POST"], strict_slashes=False)
@signed_in
def wrapped() -> werkzeug.Response:
    today = dt.datetime.now(dt.UTC).date()
    latest_year = rainwave_library.models.wrapped.latest_released_year(today)
    discord_id = str(flask.g.discord_id or "")
    listeners = _wrapped_viewer_listeners()
    if listeners:
        return flask.redirect(
            flask.url_for(
                "wrapped_profile", user_id=listeners[0]["user_id"], year=latest_year
            )
        )

    # Discord members without a Rainwave ID can still review their own suggestions.
    year = flask.request.form.get("year", latest_year, type=int)
    if not rainwave_library.models.wrapped.FIRST_YEAR <= year <= latest_year:
        year = latest_year
    through = min(today, dt.date(year, 12, 31))
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        suggestions = rainwave_library.models.wrapped.suggestion_stats(
            con, discord_id, through
        )
    return _wrapped_response(
        rainwave_library.components.wrapped_page(
            latest_year,
            through,
            None,
            suggestions,
            display_name=flask.g.discord_display_name,
            avatar_url=flask.g.discord_avatar_url,
            is_owner=True,
        )
    )


def _wrapped_response(page: str) -> flask.Response:
    response = flask.make_response(page)
    response.cache_control.no_store = True
    return response


def _wrapped_unavailable(year: int) -> flask.Response:
    return _wrapped_response(
        rainwave_library.components.wrapped_unavailable(
            year, _wrapped_viewer_listeners()
        )
    )


def _update_wrapped_visibility(
    listener_id: int, owner_discord_id: str, year: int
) -> werkzeug.Response:
    token = flask.session.get("wrapped_csrf")
    submitted = flask.request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(token.encode(), submitted.encode()):
        return _wrapped_unavailable(year)
    visibility = flask.request.form.get("visibility")
    if visibility not in ("public", "private"):
        flask.abort(400)
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        rainwave_library.models.wrapped.set_profile_public(
            con, listener_id, owner_discord_id, public=visibility == "public"
        )
    return flask.redirect(
        flask.url_for("wrapped_profile", user_id=listener_id, year=year), 303
    )


@app.get("/wrapped/<user_id>", strict_slashes=False)
@app.route("/wrapped/<user_id>/<year>", methods=["GET", "POST"], strict_slashes=False)
def wrapped_profile(user_id: str, year: str | None = None) -> werkzeug.Response:
    today = dt.datetime.now(dt.UTC).date()
    latest_year = rainwave_library.models.wrapped.latest_released_year(today)
    released_years = range(rainwave_library.models.wrapped.FIRST_YEAR, latest_year + 1)
    recap_year = next((y for y in released_years if str(y) == year), None)
    if not (user_id.isascii() and user_id.isdecimal() and len(user_id) <= 10):
        return _wrapped_unavailable(recap_year or latest_year)
    listener_id = int(user_id)
    if recap_year is None:
        return flask.redirect(
            flask.url_for("wrapped_profile", user_id=listener_id, year=latest_year)
        )

    db = app.config["RAINWAVE_DATABASE"]
    owner_discord_id = rainwave_library.models.wrapped.profile_owner(db, listener_id)
    if not owner_discord_id:
        return _wrapped_unavailable(recap_year)
    viewer_discord_id = (
        str(flask.g.discord_id or "") if "role" in flask.session else None
    )
    is_owner = owner_discord_id == viewer_discord_id
    if flask.request.method == "POST":
        if not is_owner:
            return _wrapped_unavailable(recap_year)
        return _update_wrapped_visibility(listener_id, owner_discord_id, recap_year)

    through = min(today, dt.date(recap_year, 12, 31))
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        public = rainwave_library.models.wrapped.profile_is_public(
            con, listener_id, owner_discord_id
        )
        if not is_owner and not public:
            return _wrapped_unavailable(recap_year)
        display_name = flask.g.discord_display_name if is_owner else None
        avatar_url = flask.g.discord_avatar_url if is_owner else None
        if not display_name or not avatar_url:
            owner = rainwave_library.models.storage.user_get(con, owner_discord_id)
            if owner:
                display_name = display_name or owner.display_name
                avatar_url = avatar_url or owner.avatar_url
        suggestions = rainwave_library.models.wrapped.suggestion_stats(
            con, owner_discord_id, through
        )

    share_token = None
    public_url = None
    if is_owner:
        if "wrapped_csrf" not in flask.session:
            flask.session["wrapped_csrf"] = secrets.token_urlsafe()
        share_token = flask.session["wrapped_csrf"]
    if public:
        public_url = external_url_for(
            "wrapped_profile", user_id=listener_id, year=recap_year
        )

    stats = rainwave_library.models.wrapped.listener_wrapped(db, listener_id, through)
    return _wrapped_response(
        rainwave_library.components.wrapped_page(
            latest_year,
            through,
            stats,
            suggestions,
            user_id=listener_id,
            display_name=display_name or f"Rainwave listener #{listener_id}",
            avatar_url=avatar_url,
            is_owner=is_owner,
            viewer_listeners=_wrapped_viewer_listeners(),
            share_token=share_token,
            public_url=public_url,
        )
    )


@app.get(
    "/wrapped/<int(max=2147483647):user_id>/<int(fixed_digits=4):year>/preview.png"
)
def wrapped_preview(user_id: int, year: int) -> flask.Response:
    today = dt.datetime.now(dt.UTC).date()
    wrapped = rainwave_library.models.wrapped
    if not wrapped.FIRST_YEAR <= year <= wrapped.latest_released_year(today):
        flask.abort(404)

    db = app.config["RAINWAVE_DATABASE"]
    discord_id = wrapped.profile_owner(db, user_id)
    if not discord_id:
        flask.abort(404)

    through = min(today, dt.date(year, 12, 31))
    storage = rainwave_library.models.storage
    with closing(storage.connection_get(app.config["STORAGE_CNX"])) as con:
        if not wrapped.profile_is_public(con, user_id, discord_id):
            flask.abort(404)
        png = wrapped.preview_get(con, user_id, year)
        if png is None:
            owner = storage.user_get(con, discord_id)
            suggestions = wrapped.suggestion_stats(con, discord_id, through)
            # End the read transaction before querying PostgreSQL and Discord.
            con.commit()
            stats = wrapped.listener_wrapped(db, user_id, through)
            rendered = rainwave_library.components.wrapped_preview(
                through,
                stats,
                suggestions,
                display_name=(owner.display_name if owner else None)
                or f"Rainwave listener #{user_id}",
                avatar_url=owner.avatar_url if owner else None,
            )
            png = wrapped.preview_store(con, user_id, discord_id, year, rendered)
            if png is None:
                flask.abort(404)

    response = flask.Response(png, mimetype="image/png")
    response.cache_control.no_store = True
    return response


@app.route("/new-music-power-hours", methods=["GET"])
@secure
def new_music_power_hours() -> str:
    overview = rainwave_library.models.power_hour.power_hour_overview_get(
        app.config["RAINWAVE_DATABASE"]
    )
    return rainwave_library.components.power_hour(overview)


def _library_browser_root_get(
    browser_root: str,
) -> rainwave_library.models.storage.LibraryBrowserRoot:
    try:
        return rainwave_library.models.storage.LibraryBrowserRoot(browser_root)
    except ValueError:
        flask.abort(404)


@app.route("/library-files", methods=["GET"])
@secure
def library_browser_index() -> werkzeug.Response:
    return flask.redirect(
        flask.url_for(
            "library_browser",
            browser_root=(
                rainwave_library.models.storage.LibraryBrowserRoot.UPCOMING.value
            ),
        )
    )


@app.route("/library-files/<browser_root>", methods=["GET"])
@secure
def library_browser(browser_root: str) -> str:
    selected_root = _library_browser_root_get(browser_root)
    try:
        directory = rainwave_library.models.storage.library_browser_directory_get(
            app.config["LIBRARY_ROOT"],
            selected_root,
            flask.request.args.get("path", ""),
        )
    except ValueError:
        flask.abort(404)
    return rainwave_library.components.library_browser(directory)


@app.route("/library-files/<browser_root>/file", methods=["GET"])
@secure
def library_browser_file(browser_root: str) -> flask.Response:
    selected_root = _library_browser_root_get(browser_root)
    try:
        path = rainwave_library.models.storage.library_browser_file_get(
            app.config["LIBRARY_ROOT"],
            selected_root,
            flask.request.args.get("path", ""),
        )
    except ValueError:
        flask.abort(404)
    response = flask.send_file(
        path,
        as_attachment=True,
        conditional=True,
        download_name=path.name,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/library-files/<browser_root>/audio", methods=["GET"])
@secure
def library_browser_audio(browser_root: str) -> flask.Response:
    selected_root = _library_browser_root_get(browser_root)
    try:
        path, mimetype = rainwave_library.models.storage.library_browser_audio_file_get(
            app.config["LIBRARY_ROOT"],
            selected_root,
            flask.request.args.get("path", ""),
        )
    except ValueError:
        flask.abort(404)
    response = flask.send_file(
        path,
        conditional=True,
        mimetype=mimetype,
    )
    response.headers["Content-Security-Policy"] = "default-src 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/library-files/<browser_root>/audio-preview", methods=["GET"])
@secure
def library_browser_audio_preview(browser_root: str) -> str:
    selected_root = _library_browser_root_get(browser_root)
    relative_path = flask.request.args.get("path", "")
    try:
        path, _ = rainwave_library.models.storage.library_browser_audio_file_get(
            app.config["LIBRARY_ROOT"],
            selected_root,
            relative_path,
        )
    except ValueError:
        flask.abort(404)
    return rainwave_library.components.library_browser_audio_preview(
        selected_root,
        relative_path,
        rainwave_library.models.mp3.id3_tag_values_get(path),
        rainwave_library.models.mp3.mp3_file_info_get(path),
    )


@app.route("/library-files/<browser_root>/image", methods=["GET"])
@secure
def library_browser_image(browser_root: str) -> flask.Response:
    selected_root = _library_browser_root_get(browser_root)
    try:
        path, mimetype = rainwave_library.models.storage.library_browser_image_file_get(
            app.config["LIBRARY_ROOT"],
            selected_root,
            flask.request.args.get("path", ""),
        )
    except ValueError:
        flask.abort(404)
    response = flask.send_file(
        path,
        conditional=True,
        mimetype=mimetype,
    )
    response.headers["Content-Security-Policy"] = "default-src 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/library-files/<browser_root>/image-preview", methods=["GET"])
@secure
def library_browser_image_preview(browser_root: str) -> str:
    selected_root = _library_browser_root_get(browser_root)
    relative_path = flask.request.args.get("path", "")
    try:
        rainwave_library.models.storage.library_browser_image_file_get(
            app.config["LIBRARY_ROOT"],
            selected_root,
            relative_path,
        )
    except ValueError:
        flask.abort(404)
    return rainwave_library.components.library_browser_image_preview(
        selected_root,
        relative_path,
    )


@app.route("/library-files/<browser_root>/text-preview", methods=["GET"])
@secure
def library_browser_text_preview(browser_root: str) -> str:
    selected_root = _library_browser_root_get(browser_root)
    relative_path = flask.request.args.get("path", "")
    try:
        _, content, truncated = (
            rainwave_library.models.storage.library_browser_text_file_get(
                app.config["LIBRARY_ROOT"],
                selected_root,
                relative_path,
            )
        )
    except ValueError:
        flask.abort(404)
    return rainwave_library.components.library_browser_text_preview(
        selected_root,
        relative_path,
        content,
        truncated=truncated,
    )


@app.route("/library-files/<browser_root>/folder", methods=["POST"])
@secure
def library_browser_folder_delete(browser_root: str) -> werkzeug.Response:
    selected_root = _library_browser_root_get(browser_root)
    try:
        parent_path = rainwave_library.models.storage.library_browser_directory_delete(
            app.config["LIBRARY_ROOT"],
            selected_root,
            flask.request.form.get("path", ""),
        )
    except ValueError as error:
        flask.abort(409, str(error))
    redirect_url = flask.url_for(
        "library_browser",
        browser_root=selected_root.value,
        path=parent_path or None,
    )
    if flask.request.headers.get("HX-Request") == "true":
        response = flask.make_response()
        response.headers["HX-Redirect"] = redirect_url
        return response
    return flask.redirect(redirect_url)


@app.route("/upcoming", methods=["GET"])
@secure
def upcoming_music() -> werkzeug.Response:
    path = flask.request.args.get("path", "")
    return flask.redirect(
        flask.url_for(
            "library_browser",
            browser_root=(
                rainwave_library.models.storage.LibraryBrowserRoot.UPCOMING.value
            ),
            path=path or None,
        )
    )


@app.route("/upcoming/file", methods=["GET"])
@secure
def upcoming_music_file() -> werkzeug.Response:
    path = flask.request.args.get("path", "")
    return flask.redirect(
        flask.url_for(
            "library_browser_file",
            browser_root=(
                rainwave_library.models.storage.LibraryBrowserRoot.UPCOMING.value
            ),
            path=path or None,
        )
    )


@app.route("/upcoming/folder", methods=["POST"])
@secure
def upcoming_music_folder_delete() -> werkzeug.Response:
    return library_browser_folder_delete(
        rainwave_library.models.storage.LibraryBrowserRoot.UPCOMING.value
    )


@app.route("/albums", methods=["GET"])
@secure
def albums() -> str:
    return rainwave_library.components.albums_index()


def _album_tag_update(
    songs: list[rainwave_library.models.rainwave.Song], tag: str, value: str
) -> tuple[str, str]:
    label = rainwave_library.models.mp3.ID3_TAG_LABELS.get(tag)
    if label is None:
        return "alert-danger", "Choose a valid ID3 tag."
    if not value and tag in {"album", "title", "artist"}:
        return "alert-danger", f"{label} requires a value."
    if not songs:
        return "alert-warning", "This album has no verified songs to update."

    updated = 0
    for song in songs:
        try:
            rainwave_library.models.mp3.id3_tag_values_set(song.filename, tag, value)
            updated += 1
        except OSError, ValueError:
            app.logger.exception(
                "Could not update %s for song file %s", tag, song.filename
            )

    total = len(songs)
    message = (
        f"Updated {label} on {updated} of {total} song{'' if total == 1 else 's'}."
    )
    if updated < total:
        return (
            "alert-warning" if updated else "alert-danger",
            f"{message} See the application log for the files that failed.",
        )
    return "alert-success", f"{message} Library details refresh after the next scan."


@app.route("/albums/<int:album_id>", methods=["GET", "POST"])
@secure
def albums_detail(album_id: int) -> werkzeug.Response | str:
    db = app.config["RAINWAVE_DATABASE"]
    album = rainwave_library.models.rainwave.get_album(db, album_id)
    if album is None:
        flask.abort(404)
    songs_ = rainwave_library.models.rainwave.get_album_songs(db, album_id)
    if flask.request.method == "POST":
        category, message = _album_tag_update(
            songs_, flask.request.form["tag"], flask.request.form["value"].strip()
        )
        flask.flash(message, category)
        return flask.redirect(flask.url_for("albums_detail", album_id=album_id))
    return rainwave_library.components.albums_detail(album, songs_)


@app.route("/albums/missing-art", methods=["GET"])
@secure
def albums_missing_art() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    albums_ = rainwave_library.models.rainwave.get_albums_missing_art(db)
    return rainwave_library.components.albums_missing_art(albums_)


@app.route("/albums/rows", methods=["POST"])
@secure
def albums_rows() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    q = flask.request.values.get("q")
    page = int(flask.request.values.get("page", 1))
    sort_col = flask.request.values.get("sort-col", "album_id")
    sort_dir = flask.request.values.get("sort-dir", "asc")
    albums_ = rainwave_library.models.rainwave.get_albums(
        db, q, page, sort_col, sort_dir
    )
    return rainwave_library.components.albums_rows(albums_, page)


@app.route("/artists", methods=["GET"])
@secure
def artists() -> str:
    return rainwave_library.components.artists_index()


@app.route("/artists/<int:artist_id>", methods=["GET", "POST"])
@secure
def artists_detail(artist_id: int) -> werkzeug.Response | str:
    db = app.config["RAINWAVE_DATABASE"]
    artist = rainwave_library.models.rainwave.get_artist(db, artist_id)
    if artist is None:
        flask.abort(404)
    songs_ = rainwave_library.models.rainwave.get_artist_songs(db, artist_id)
    rename_result = None
    if flask.request.method == "POST":
        new_name = flask.request.values.get("artist-name", "").strip()
        if not new_name:
            rename_result = ("alert-danger", "Artist name is required.")
        elif new_name == artist.name:
            rename_result = ("alert-info", "The artist name is unchanged.")
        else:
            errors = rainwave_library.models.mp3.rename_artist(
                [song.filename for song in songs_], artist.name, new_name
            )
            if errors:
                rename_result = (
                    "alert-danger",
                    (
                        f"Processed {len(songs_)} song files, but {len(errors)} "
                        "failed. See the application log for details."
                    ),
                )
            else:
                renamed_artist = rainwave_library.models.rainwave.get_artist_by_name(
                    db, new_name
                )
                if renamed_artist is None:
                    time.sleep(1)
                    renamed_artist = (
                        rainwave_library.models.rainwave.get_artist_by_name(
                            db, new_name
                        )
                    )
                if renamed_artist is not None:
                    return flask.redirect(
                        flask.url_for("artists_detail", artist_id=renamed_artist.id)
                    )
                rename_result = (
                    "alert-warning",
                    (
                        f"Processed {len(songs_)} song files, but Rainwave has not "
                        f"yet created the artist {new_name!r}. Try reloading this page."
                    ),
                )
    return rainwave_library.components.artists_detail(
        artist, songs_, rename_result=rename_result
    )


@app.route("/artists/rows", methods=["POST"])
@secure
def artists_rows() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    q = flask.request.values.get("q")
    page = int(flask.request.values.get("page", 1))
    sort_col = flask.request.values.get("sort-col", "artist_id")
    sort_dir = flask.request.values.get("sort-dir", "asc")
    artists_ = rainwave_library.models.rainwave.get_artists(
        db, q, page, sort_col, sort_dir
    )
    return rainwave_library.components.artists_rows(artists_, page)


@app.route("/api/elections")
def api_elections() -> flask.Response:
    db = app.config["RAINWAVE_DATABASE"]
    sid = int(flask.request.values.get("sid", 1))
    day = dt.date.fromisoformat(flask.request.values.get("day", "2024-01-01"))
    return flask.jsonify(
        {
            "sid": sid,
            "day": day.isoformat(),
            "sched_history": [
                {
                    "id": e.get("elec_id"),
                    "start_actual": e.get("elec_start_actual"),
                    "songs": e.get("songs"),
                }
                for e in rainwave_library.models.rainwave.get_elections(db, sid, day)
            ],
        }
    )


@app.route("/assume-member", methods=["GET"])
@secure
def assume_member() -> werkzeug.Response:
    return flask.redirect(flask.url_for("impersonate_user"))


@app.route("/impersonate", methods=["GET", "POST"])
@secure
def impersonate_user() -> werkzeug.Response | str:
    if flask.session.get("impersonator"):
        flask.abort(409, "Stop impersonating the current user before starting again.")
    if flask.request.method == "GET":
        return rainwave_library.components.impersonate_user()

    discord_user_id = flask.request.form.get("discord-user-id", "").strip()
    refresh_avatar = flask.request.form.get("refresh-avatar") == "1"
    if not discord_user_id.isdigit() or not 0 < int(discord_user_id) < 2**64:
        return rainwave_library.components.impersonate_user(
            discord_user_id=discord_user_id,
            error="Enter a valid Discord user ID.",
        )

    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        stored_user = rainwave_library.models.storage.user_get(
            storage_cnx_,
            discord_user_id,
        )
        if stored_user is not None and (
            not stored_user.username
            or not stored_user.display_name
            or stored_user.role not in {"member", "staff"}
        ):
            stored_user = None
        if stored_user is None or refresh_avatar:
            bot_token = rainwave_library.models.storage.setting_get(
                storage_cnx_, "discord/bot-token"
            )
            guild_id = rainwave_library.models.storage.setting_get(
                storage_cnx_, "discord/guild-id"
            )
            staff_role_id = rainwave_library.models.storage.setting_get(
                storage_cnx_, "discord/staff-role-id"
            )
    finally:
        storage_cnx_.close()

    if stored_user is not None and not refresh_avatar:
        avatar_url = stored_user.avatar_url
    else:
        if not bot_token or not guild_id:
            return rainwave_library.components.impersonate_user(
                discord_user_id=discord_user_id,
                error="Discord impersonation is not configured.",
            )
        try:
            member = rainwave_library.models.discord.get_guild_member(
                bot_token,
                guild_id,
                discord_user_id,
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                try:
                    user = rainwave_library.models.discord.get_user(
                        bot_token,
                        discord_user_id,
                    )
                except httpx.HTTPStatusError as user_error:
                    if user_error.response.status_code == 404:
                        message = "That Discord user could not be found."
                    else:
                        app.logger.exception(
                            "Could not look up Discord user %s",
                            discord_user_id,
                        )
                        message = "Discord could not look up that user."
                    return rainwave_library.components.impersonate_user(
                        discord_user_id=discord_user_id,
                        error=message,
                    )
                except httpx.HTTPError, ValueError:
                    app.logger.exception(
                        "Could not look up Discord user %s",
                        discord_user_id,
                    )
                    return rainwave_library.components.impersonate_user(
                        discord_user_id=discord_user_id,
                        error="Discord could not look up that user.",
                    )
                member = {"user": user, "roles": []}
            else:
                app.logger.exception(
                    "Could not look up Discord guild member %s",
                    discord_user_id,
                )
                return rainwave_library.components.impersonate_user(
                    discord_user_id=discord_user_id,
                    error="Discord could not look up that guild member.",
                )
        except httpx.HTTPError, ValueError:
            app.logger.exception(
                "Could not look up Discord guild member %s",
                discord_user_id,
            )
            return rainwave_library.components.impersonate_user(
                discord_user_id=discord_user_id,
                error="Discord could not look up that guild member.",
            )

        user = member.get("user")
        roles = member.get("roles")
        if (
            not isinstance(user, dict)
            or str(user.get("id") or "") != discord_user_id
            or not isinstance(roles, list)
        ):
            app.logger.error(
                "Discord returned incomplete user data for user %s",
                discord_user_id,
            )
            return rainwave_library.components.impersonate_user(
                discord_user_id=discord_user_id,
                error="Discord returned incomplete user information.",
            )

        username_value = user.get("username")
        username = (
            username_value
            if isinstance(username_value, str) and username_value
            else None
        )
        display_name = next(
            (
                value
                for value in (
                    member.get("nick"),
                    user.get("global_name"),
                    username,
                )
                if isinstance(value, str) and value
            ),
            None,
        )
        if username is None or display_name is None:
            app.logger.error(
                "Discord returned incomplete user data for user %s",
                discord_user_id,
            )
            return rainwave_library.components.impersonate_user(
                discord_user_id=discord_user_id,
                error="Discord returned incomplete user information.",
            )
        guild_avatar = member.get("avatar")
        user_avatar = user.get("avatar")
        if isinstance(guild_avatar, str) and guild_avatar:
            avatar_url = (
                f"https://cdn.discordapp.com/guilds/{guild_id}/users/"
                f"{discord_user_id}/avatars/{guild_avatar}.png"
            )
        elif isinstance(user_avatar, str) and user_avatar:
            avatar_url = (
                f"https://cdn.discordapp.com/avatars/{discord_user_id}/"
                f"{user_avatar}.png"
            )
        else:
            avatar_url = None
        with closing(
            rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
        ) as con:
            if stored_user is None:
                role = "staff" if staff_role_id in roles else "member"
                rainwave_library.models.storage.user_upsert(
                    con,
                    discord_user_id,
                    username=username,
                    display_name=display_name,
                    avatar_url=avatar_url,
                    role=role,
                )
            else:
                rainwave_library.models.storage.user_avatar_update(
                    con, discord_user_id, avatar_url
                )

    if stored_user is not None:
        username = stored_user.username
        display_name = stored_user.display_name
        role = stored_user.role

    impersonator = {key: flask.session.get(key) for key in _IDENTITY_SESSION_KEYS}
    flask.session["impersonator"] = impersonator
    flask.session.update(
        {
            "discord_id": discord_user_id,
            "discord_username": username,
            "discord_display_name": display_name,
            "discord_avatar_url": avatar_url,
            "role": role,
        }
    )
    app.logger.info(
        "Staff Discord user %s is impersonating Discord user %s",
        impersonator["discord_id"],
        discord_user_id,
    )
    return flask.redirect(flask.url_for("index"))


@app.route("/impersonate/stop", methods=["POST"])
@signed_in
def impersonate_stop() -> werkzeug.Response:
    impersonator = flask.session.get("impersonator")
    if not isinstance(impersonator, dict) or impersonator.get("role") != "staff":
        flask.abort(403)

    impersonated_discord_id = flask.session.get("discord_id")
    flask.session.pop("impersonator", None)
    for key in _IDENTITY_SESSION_KEYS:
        value = impersonator.get(key)
        if value is None:
            flask.session.pop(key, None)
        else:
            flask.session[key] = value
    app.logger.info(
        "Staff Discord user %s stopped impersonating Discord user %s",
        flask.session.get("discord_id"),
        impersonated_discord_id,
    )
    return flask.redirect(flask.url_for("index"))


@app.route("/authorize", methods=["GET"])
def authorize() -> werkzeug.Response:
    if flask.session.get("state") != flask.request.values.get("state"):
        return flask.Response("State mismatch", 401)
    flask.session.pop("impersonator", None)
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        client_id = (
            rainwave_library.models.storage.setting_get(
                storage_cnx,
                "openid/client-id",
            )
            or ""
        )
        client_secret = (
            rainwave_library.models.storage.setting_get(
                storage_cnx,
                "openid/client-secret",
            )
            or ""
        )
        guild_id = (
            rainwave_library.models.storage.setting_get(
                storage_cnx,
                "discord/guild-id",
            )
            or ""
        )
        staff_role = (
            rainwave_library.models.storage.setting_get(
                storage_cnx,
                "discord/staff-role-id",
            )
            or ""
        )
    finally:
        storage_cnx.close()
    resp = rainwave_library.models.discord.exchange_authorization_code(
        client_id,
        client_secret,
        flask.request.values.get("code", ""),
        external_url_for("authorize"),
    )
    access_token = resp.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return flask.redirect(flask.url_for("index"))
    resp = rainwave_library.models.discord.get_current_user_guild_member(
        access_token,
        guild_id,
    )
    user_roles = resp.get("roles")
    if not isinstance(user_roles, list):
        return flask.redirect(flask.url_for("index"))
    user = resp.get("user")
    if not isinstance(user, dict):
        return flask.redirect(flask.url_for("index"))
    user_id = user.get("id")
    if not isinstance(user_id, str) or not user_id:
        return flask.redirect(flask.url_for("index"))
    username_value = user.get("username")
    username = username_value if isinstance(username_value, str) else None
    display_name = next(
        (
            value
            for value in (resp.get("nick"), user.get("global_name"), username)
            if isinstance(value, str) and value
        ),
        None,
    )
    guild_avatar = resp.get("avatar")
    user_avatar = user.get("avatar")
    if isinstance(guild_avatar, str) and guild_avatar:
        avatar_url = f"https://cdn.discordapp.com/guilds/{guild_id}/users/{user_id}/avatars/{guild_avatar}.png"
    elif isinstance(user_avatar, str) and user_avatar:
        avatar_url = f"https://cdn.discordapp.com/avatars/{user_id}/{user_avatar}.png"
    else:
        avatar_url = None
    app.logger.debug(f"Sign in attempt from {username} with roles {user_roles}")
    app.logger.debug(f"Staff role is {staff_role}")
    if staff_role in user_roles:
        app.logger.debug(f"{username} is staff")
        role = "staff"
    else:
        app.logger.debug(f"{username} is member")
        role = "member"
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        rainwave_library.models.storage.user_upsert(
            storage_cnx,
            user_id,
            username=username,
            display_name=display_name,
            avatar_url=avatar_url,
            role=role,
        )
    finally:
        storage_cnx.close()
    flask.session.update(
        {
            "discord_id": user_id,
            "discord_username": username,
            "discord_display_name": display_name,
            "discord_avatar_url": avatar_url,
            "role": role,
        }
    )
    return flask.redirect(flask.url_for("index"))


@app.route("/bluesky", methods=["GET", "POST"])
@secure
def bluesky() -> werkzeug.Response | str:
    if flask.request.method == "GET":
        return rainwave_library.components.bluesky_post()
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        handle = (
            rainwave_library.models.storage.setting_get(
                storage_cnx,
                "bluesky/handle",
            )
            or ""
        )
        password = (
            rainwave_library.models.storage.setting_get(
                storage_cnx,
                "bluesky/password",
            )
            or ""
        )
    finally:
        storage_cnx.close()
    b = rainwave_library.models.bsky.get_client(handle, password)
    b.post(flask.request.values["body"])
    return flask.redirect(flask.url_for("index"))


@app.route("/favicon.svg")
def favicon() -> flask.Response:
    return flask.Response(
        rainwave_library.components.favicon(), mimetype="image/svg+xml"
    )


@app.route("/get-ocremix", methods=["GET"])
@secure
def get_ocremix() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    max_ocr_num = rainwave_library.models.rainwave.get_max_ocr_num(db)
    return rainwave_library.components.get_ocremix_start(max_ocr_num)


@app.route("/get-ocremix/download", methods=["POST"])
@secure
def get_ocremix_download() -> str:
    user_agent = "rainwave-library (+https://github.com/williamjacksn/rainwave-library)"
    headers = {"User-Agent": user_agent}
    r = httpx.get(flask.request.values["download-from"], headers=headers)
    mp3_data = io.BytesIO(r.content)
    tags = mutagen.id3.ID3(mp3_data)
    tags.delall("TALB")
    tags.add(mutagen.id3.TALB(encoding=3, text=[flask.request.values.get("album")]))
    tags.delall("TIT2")
    tags.add(mutagen.id3.TIT2(encoding=3, text=[flask.request.values.get("title")]))
    tags.delall("TPE1")
    tags.add(mutagen.id3.TPE1(encoding=3, text=[flask.request.values.get("artist")]))
    tags.delall("WXXX")
    tags.add(mutagen.id3.WXXX(encoding=0, url=flask.request.values.get("url")))
    tags.delall("COMM")
    tags.add(mutagen.id3.COMM(encoding=3, text=[flask.request.values.get("link-text")]))
    tags.delall("TCON")
    tags.add(
        mutagen.id3.TCON(encoding=3, text=[flask.request.values.get("categories")])
    )
    for tag in [
        "APIC",
        "TCMP",
        "TCOM",
        "TCOP",
        "TDRC",
        "TENC",
        "TIT1",
        "TIT3",
        "TOAL",
        "TOPE",
        "TPE2",
        "TPUB",
        "TRCK",
        "TSSE",
        "TXXX",
        "USLT",
        "WOAR",
    ]:
        tags.delall(tag)
    tags.save(mp3_data)
    target_file = pathlib.Path(get_ocremix_target_file())
    target_file.parent.mkdir(parents=True, exist_ok=True)
    app.logger.debug(f"Saving file to {target_file}")
    target_file.write_bytes(mp3_data.getvalue())
    return rainwave_library.components.get_ocremix_download()


@app.route("/get-ocremix/fetch", methods=["POST"])
@secure
def get_ocremix_fetch() -> flask.Response | str:
    db = app.config["RAINWAVE_DATABASE"]
    ocr_id = int(flask.request.values["ocr-id"])
    url = f"https://williamjacksn.github.io/ocremix-data/remix/OCR{ocr_id:05}.json"
    try:
        ocr_info = httpx.get(url).json()
        app.logger.debug(ocr_info)
    except json.decoder.JSONDecodeError:
        return flask.make_response("", 204)
    album_name = ocr_info.get("primary_game")
    default_category = rainwave_library.models.rainwave.get_category_for_album(
        db, album_name
    )
    if default_category:
        categories = [default_category]
    else:
        categories = [album_name]
    if ocr_info.get("has_lyrics"):
        categories.append("Vocal")
    return rainwave_library.components.get_ocremix_fetch(ocr_info, categories)


@app.route("/get-ocremix/target-file", methods=["POST"])
@secure
def get_ocremix_target_file() -> str:
    album = rainwave_library.models.mp3.make_safe(flask.request.values["album"])
    album_bad_chars = set(album) - (set(string.ascii_letters) | set(string.digits))
    if album_bad_chars:
        bad_char = min(album_bad_chars)
        return f"Unsupported character in album: {bad_char!r} [{ord(bad_char)}]"
    title = rainwave_library.models.mp3.make_safe(flask.request.values["title"])
    title_bad_chars = set(title) - (set(string.ascii_letters) | set(string.digits))
    if title_bad_chars:
        bad_char = min(title_bad_chars)
        return f"Unsupported character in title: {bad_char!r} [{ord(bad_char)}]"
    first_letter = album[0].lower()
    if first_letter not in string.ascii_lowercase:
        first_letter = "0"
    library_root = app.config["LIBRARY_ROOT"]
    return str(library_root / "ocr-all" / first_letter / album / f"{title}.mp3")


@app.route("/listeners", methods=["GET"])
@secure
def listeners() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    ranks = rainwave_library.models.rainwave.get_ranks(db)
    return rainwave_library.components.listeners_index(ranks)


@app.route("/listeners/<int:listener_id>", methods=["GET"])
@secure
def listeners_detail(listener_id: int) -> str:
    db = app.config["RAINWAVE_DATABASE"]
    listener = rainwave_library.models.rainwave.get_listener(db, listener_id)
    return rainwave_library.components.listeners_detail(listener)


@app.route("/listeners/<int:listener_id>/edit", methods=["GET", "POST"])
@secure
def listeners_edit(listener_id: int) -> werkzeug.Response | str:
    db = app.config["RAINWAVE_DATABASE"]
    listener = rainwave_library.models.rainwave.get_listener(db, listener_id)
    if flask.request.method == "GET":
        return rainwave_library.components.listeners_edit(listener)

    discord_user_id = flask.request.values.get("discord_user_id")
    if not discord_user_id:
        discord_user_id = None
    rainwave_library.models.rainwave.set_discord_user_id(
        db, listener_id, discord_user_id
    )
    return flask.redirect(flask.url_for("listeners_detail", listener_id=listener_id))


@app.route("/listeners/rows", methods=["POST"])
@secure
def listeners_rows() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    q = flask.request.values.get("q")
    page = int(flask.request.values.get("page", 1))
    ranks = list(map(int, flask.request.values.getlist("ranks")))
    sort_col = flask.request.values.get("sort-col", "user_id")
    sort_dir = flask.request.values.get("sort-dir", "asc")
    listeners_ = rainwave_library.models.rainwave.get_listeners(
        db, q, page, ranks, sort_col, sort_dir
    )
    return rainwave_library.components.listeners_rows(listeners_, page)


@app.route("/nothing", methods=["GET"])
@secure
def nothing() -> str:
    return ""


@app.route("/settings", methods=["GET", "POST"])
@secure
def settings() -> str:
    key = ""
    value = ""
    protected = False
    result: tuple[str, str] | None = None
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        if flask.request.method == "POST":
            key = flask.request.form.get("key", "")
            value = flask.request.form.get("value", "")
            protected = "protected" in flask.request.form
            try:
                created = rainwave_library.models.storage.setting_set(
                    storage_cnx,
                    key,
                    value,
                    protected=protected,
                )
            except ValueError as error:
                result = ("alert-danger", str(error))
            else:
                result = (
                    "alert-success",
                    f"Setting {'created' if created else 'replaced'}.",
                )
                key = ""
                value = ""
                protected = False
        settings_ = rainwave_library.models.storage.settings_get(storage_cnx)
    finally:
        storage_cnx.close()
    return rainwave_library.components.settings_index(
        settings_,
        key=key,
        value=value,
        protected=protected,
        result=result,
    )


@app.route("/users", methods=["GET"])
@secure
def users() -> flask.Response:
    query = flask.request.args.get("q", "").strip()
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        users_ = rainwave_library.models.storage.users_get(con, query=query)
        links = rainwave_library.models.wrapped.public_profile_links(
            con, {user.discord_id for user in users_}
        )
    public_owners = rainwave_library.models.wrapped.public_profile_owners(
        app.config["RAINWAVE_DATABASE"], links
    )
    response = flask.make_response(
        rainwave_library.components.users_index(
            users_, public_owners=public_owners, query=query
        )
    )
    response.cache_control.no_store = True
    return response


@app.route("/user-settings", methods=["GET", "POST"])
@signed_in
def user_settings() -> str:
    discord_id = str(flask.g.discord_id or "").strip()
    if not discord_id:
        flask.abort(400, "A Discord user ID is required.")

    key = ""
    value = ""
    result: tuple[str, str] | None = None
    color_mode_result: tuple[str, str] | None = None
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        if flask.request.method == "POST":
            if flask.request.form.get("form") == "color-mode":
                color_mode = flask.request.form.get("color-mode", "")
                try:
                    rainwave_library.models.storage.user_setting_set(
                        storage_cnx_,
                        discord_id,
                        rainwave_library.models.storage.USER_COLOR_MODE_SETTING_KEY,
                        color_mode,
                    )
                except ValueError as error:
                    color_mode_result = ("alert-danger", str(error))
                else:
                    color_mode_result = ("alert-success", "Color mode updated.")
            else:
                key = flask.request.form.get("key", "")
                value = flask.request.form.get("value", "")
                try:
                    if value:
                        created = rainwave_library.models.storage.user_setting_set(
                            storage_cnx_,
                            discord_id,
                            key,
                            value,
                        )
                        message = f"Setting {'created' if created else 'replaced'}."
                    else:
                        removed = rainwave_library.models.storage.user_setting_delete(
                            storage_cnx_,
                            discord_id,
                            key,
                        )
                        message = (
                            "Setting removed."
                            if removed
                            else "The setting did not exist."
                        )
                except ValueError as error:
                    result = ("alert-danger", str(error))
                else:
                    result = ("alert-success", message)
                    key = ""
                    value = ""
        color_mode = rainwave_library.models.storage.user_color_mode_get(
            storage_cnx_,
            discord_id,
        )
        flask.g.color_mode = color_mode
        settings_ = rainwave_library.models.storage.user_settings_get(
            storage_cnx_,
            discord_id,
        )
    finally:
        storage_cnx_.close()
    return rainwave_library.components.user_settings_index(
        settings_,
        color_mode=color_mode,
        color_mode_result=color_mode_result,
        key=key,
        value=value,
        result=result,
    )


@app.route("/suggestions", methods=["GET"])
@signed_in
def suggestions() -> str:
    discord_id = str(flask.g.discord_id or "")
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        your_suggestions_active_count, your_suggestions_complete_count = (
            rainwave_library.models.suggestions.suggestion_counts_by_requester(
                storage_cnx_,
                discord_id or None,
            )
        )
        claimants = rainwave_library.models.suggestions.suggestion_claimants_get(
            storage_cnx_
        )
        saved_filters = rainwave_library.models.storage.user_setting_get(
            storage_cnx_,
            discord_id,
            rainwave_library.models.storage.USER_SUGGESTION_FILTERS_SETTING_KEY,
        )
    finally:
        storage_cnx_.close()
    filters = rainwave_library.models.suggestions.SuggestionFilterSet.default()
    if saved_filters:
        try:
            filters = rainwave_library.models.suggestions.SuggestionFilterSet.from_json(
                saved_filters
            )
        except json.JSONDecodeError, TypeError, ValueError:
            app.logger.warning(
                "Ignoring invalid saved suggestion filters for Discord user %s",
                discord_id,
            )
    return rainwave_library.components.suggestions_index(
        is_staff=flask.session.get("role") == "staff",
        claimants=claimants,
        filters=filters,
        your_suggestions_active_count=your_suggestions_active_count,
        your_suggestions_complete_count=your_suggestions_complete_count,
        **_suggestion_notice(),
    )


def _suggestion_filter_set_from_request() -> (
    rainwave_library.models.suggestions.SuggestionFilterSet
):
    defaults = rainwave_library.models.suggestions.SuggestionFilterSet.default()
    sort_dir_value = flask.request.values.get("sort-dir", defaults.sort_dir)
    sort_dir: typing.Literal["asc", "desc"] = (
        "asc" if sort_dir_value == "asc" else "desc"
    )
    valid_sort_columns = {
        field
        for field, _label in rainwave_library.models.suggestions.Suggestion.sort_fields
    }
    sort_col_value = flask.request.values.get("sort-col", defaults.sort_col)
    sort_col = (
        sort_col_value if sort_col_value in valid_sort_columns else defaults.sort_col
    )
    valid_channels = {"unassigned", "1", "2", "3", "4", "6"}
    channels = [
        channel
        for channel in flask.request.values.getlist("channels")
        if channel in valid_channels
    ]
    statuses = [
        status
        for status in flask.request.values.getlist("status")
        if status in rainwave_library.models.suggestions.Suggestion.statuses
    ]
    kinds = [
        kind
        for kind in flask.request.values.getlist("kinds")
        if kind in rainwave_library.models.suggestions.Suggestion.kinds
    ]
    return rainwave_library.models.suggestions.SuggestionFilterSet(
        sort_dir=sort_dir,
        sort_col=sort_col,
        claimed_by=flask.request.values.getlist("claimed-by"),
        channel=channels,
        status=statuses,
        type=kinds,
        your_suggestions="your-suggestions" in flask.request.values,
        your_claims=(
            flask.session.get("role") == "staff"
            and "your-claims" in flask.request.values
        ),
    )


@app.route("/suggestions/default-filters", methods=["POST"])
@signed_in
def suggestion_default_filters() -> str:
    filters = _suggestion_filter_set_from_request()
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        rainwave_library.models.storage.user_setting_set(
            storage_cnx_,
            str(flask.g.discord_id or ""),
            rainwave_library.models.storage.USER_SUGGESTION_FILTERS_SETTING_KEY,
            filters.to_json(),
        )
    finally:
        storage_cnx_.close()
    return rainwave_library.components.suggestion_default_filters_saved()


class _SuggestionNotice(typing.TypedDict):
    song_count: int
    song_count_as_of: str


def _suggestion_notice() -> _SuggestionNotice:
    db = app.config["RAINWAVE_DATABASE"]
    count = rainwave_library.models.rainwave.song_count(db)
    return {
        "song_count": count // 1000 * 1000,
        "song_count_as_of": dt.datetime.now(tz=dt.UTC).astimezone().strftime("%B %Y"),
    }


def _suggestion_publish_limit_reason(
    con: sqlite3.Connection,
    suggestion: rainwave_library.models.suggestions.SuggestionDetail,
) -> str | None:
    suggestion_models = rainwave_library.models.suggestions
    if (
        flask.session.get("role") == "staff"
        or suggestion.status != "draft"
        or suggestion.kind not in suggestion_models.Suggestion.limited_kinds
        or not suggestion.requester_discord_id
    ):
        return None

    channel_id = suggestion.primary_channel_id
    if channel_id is None and suggestion.channel_ids:
        channel_id = suggestion.channel_ids[0]
    if channel_id is None:
        return None

    open_count = suggestion_models.suggestion_open_count_for_channel(
        con,
        suggestion.requester_discord_id,
        channel_id,
    )
    if open_count < suggestion_models.Suggestion.open_limit:
        return None

    channel_name = rainwave_library.models.rainwave.channels.get(channel_id, "selected")
    return (
        f"You currently have {open_count} open suggestions for the {channel_name} "
        f"channel. The limit is {suggestion_models.Suggestion.open_limit}. This draft "
        "can be published after enough open suggestions are resolved."
    )


@app.route("/suggestions/wizard", methods=["POST"])
@signed_in
def suggestion_wizard() -> str:
    step = flask.request.form.get("step", "1")
    channel = flask.request.form.get("channel", "")
    channel_id = (
        int(channel) if channel.isdigit() and int(channel) in {1, 2, 3, 4, 6} else None
    )
    kind = flask.request.form.get("kind", "")
    if kind not in rainwave_library.models.suggestions.Suggestion.kinds:
        kind = None
    limits_apply = (
        flask.session.get("role") != "staff"
        and kind in rainwave_library.models.suggestions.Suggestion.limited_kinds
    )
    title = flask.request.form.get("title", "")
    description = flask.request.form.get("description", "")
    link_pairs = tuple(
        (url.strip(), label.strip())
        for url, label in itertools.zip_longest(
            flask.request.form.getlist("link-url"),
            flask.request.form.getlist("link-label"),
            fillvalue="",
        )
    )
    links = tuple(pair for pair in link_pairs if pair[0] or pair[1])
    links_complete = all(url and label for url, label in link_pairs)
    if step in {"2", "3", "4", "5"}:
        if channel_id is None or kind is None:
            return rainwave_library.components.suggestion_wizard_body(
                1,
                channel_id=channel_id,
                kind=kind,
                result=("alert-danger", "Choose a channel and a suggestion type."),
                title=title,
                description=description,
                links=links,
                **_suggestion_notice(),
            )
        storage_cnx_ = rainwave_library.models.storage.connection_get(
            app.config["STORAGE_CNX"]
        )
        title_matches: tuple[str, ...] = ()
        try:
            open_count = (
                rainwave_library.models.suggestions.suggestion_open_count_for_channel(
                    storage_cnx_,
                    str(flask.g.discord_id) if flask.g.discord_id else None,
                    channel_id,
                )
            )
            if step in {"4", "5"} and kind == "new-album" and title.strip():
                title_matches = (
                    rainwave_library.models.suggestions.suggestion_title_match_statuses(
                        storage_cnx_,
                        title,
                    )
                )
        finally:
            storage_cnx_.close()
        draft_only = (
            limits_apply
            and open_count >= rainwave_library.models.suggestions.Suggestion.open_limit
        )
        if step in {"4", "5"} and not title.strip():
            return rainwave_library.components.suggestion_wizard_body(
                3,
                channel_id=channel_id,
                kind=kind,
                title=title,
                description=description,
                links=links,
                result=("alert-danger", "Enter a suggestion title."),
            )
        if (
            step in {"4", "5"}
            and kind == "new-album"
            and rainwave_library.models.rainwave.album_name_exists(
                app.config["RAINWAVE_DATABASE"], title, channel_id
            )
        ):
            title_matches = (*title_matches, "album")
        if step == "5":
            if not description.strip():
                return rainwave_library.components.suggestion_wizard_body(
                    4,
                    channel_id=channel_id,
                    kind=kind,
                    title=title,
                    description=description,
                    links=links,
                    title_matches=title_matches,
                    result=("alert-danger", "Enter suggestion details."),
                )
            if not links_complete:
                return rainwave_library.components.suggestion_wizard_body(
                    4,
                    channel_id=channel_id,
                    kind=kind,
                    title=title,
                    description=description,
                    links=links,
                    title_matches=title_matches,
                    result=(
                        "alert-danger",
                        "Every added link requires both a URL and a label.",
                    ),
                )
            return rainwave_library.components.suggestion_wizard_body(
                5,
                channel_id=channel_id,
                kind=kind,
                title=title,
                description=description,
                links=links,
                draft_only=draft_only,
            )
        if step == "4":
            return rainwave_library.components.suggestion_wizard_body(
                4,
                channel_id=channel_id,
                kind=kind,
                title=title,
                description=description,
                links=links,
                title_matches=title_matches,
            )
        if step == "3":
            return rainwave_library.components.suggestion_wizard_body(
                3,
                channel_id=channel_id,
                kind=kind,
                title=title,
                description=description,
                links=links,
            )
        return rainwave_library.components.suggestion_wizard_body(
            2,
            channel_id=channel_id,
            kind=kind,
            open_count=open_count,
            limits_apply=limits_apply,
            title=title,
            description=description,
            links=links,
        )
    return rainwave_library.components.suggestion_wizard_body(
        1,
        channel_id=channel_id,
        kind=kind,
        title=title,
        description=description,
        links=links,
        **_suggestion_notice(),
    )


@app.route("/suggestions/create", methods=["POST"])
@signed_in
def suggestion_create() -> werkzeug.Response | str:
    title = flask.request.form.get("title", "")
    description = flask.request.form.get("description", "")
    kind = flask.request.form.get(
        "kind", rainwave_library.models.suggestions.Suggestion.default_kind
    )
    channel = flask.request.form.get("channel", "")
    channel_id = int(channel) if channel.isdigit() else 0
    status = flask.request.form.get("status", "new")
    requester_discord_id = str(flask.g.discord_id) if flask.g.discord_id else None
    link_pairs = [
        (url.strip(), label.strip())
        for url, label in itertools.zip_longest(
            flask.request.form.getlist("link-url"),
            flask.request.form.getlist("link-label"),
            fillvalue="",
        )
    ]
    entered_links = tuple(pair for pair in link_pairs if pair[0] or pair[1])
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        try:
            limit_reached = (
                status == "new"
                and flask.session.get("role") != "staff"
                and kind in rainwave_library.models.suggestions.Suggestion.limited_kinds
            )
            if limit_reached:
                suggestion_models = rainwave_library.models.suggestions
                open_count = suggestion_models.suggestion_open_count_for_channel(
                    storage_cnx_, requester_discord_id, channel_id
                )
                limit_reached = (
                    open_count
                    >= rainwave_library.models.suggestions.Suggestion.open_limit
                )
            if limit_reached:
                return rainwave_library.components.suggestion_wizard_body(
                    5,
                    channel_id=channel_id,
                    kind=kind,
                    title=title,
                    description=description,
                    links=entered_links,
                    draft_only=True,
                )
            suggestion_id = rainwave_library.models.suggestions.suggestion_create(
                storage_cnx_,
                title=title,
                description=description,
                channel_id=channel_id,
                kind=kind,
                requester_name=flask.g.discord_display_name,
                requester_discord_id=requester_discord_id,
                links=entered_links,
                status=status,
            )
        except ValueError as error:
            return rainwave_library.components.suggestion_create_form(
                title=title,
                description=description,
                channel_id=channel_id or None,
                links=entered_links,
                result=("alert-danger", str(error)),
            )
    finally:
        storage_cnx_.close()

    if status == "new":
        _suggestion_created_announce(
            suggestion_id,
            title=title,
            channel_id=channel_id,
            kind=kind,
            requester_name=flask.g.discord_display_name,
            requester_discord_id=requester_discord_id,
        )

    redirect_url = flask.url_for("suggestions")
    if flask.request.headers.get("HX-Request") == "true":
        response = flask.make_response()
        response.headers["HX-Redirect"] = redirect_url
        return response
    return flask.redirect(redirect_url)


@app.route("/suggestions/staff-create", methods=["POST"])
@secure
def suggestion_staff_create() -> werkzeug.Response | str:
    title = flask.request.form.get("title", "")
    description = flask.request.form.get("description", "")
    send_discord_notification = (
        flask.request.form.get("send-discord-notification") == "1"
    )
    kind = flask.request.form.get(
        "kind", rainwave_library.models.suggestions.Suggestion.default_kind
    )
    channel = flask.request.form.get("channel", "")
    channel_id = int(channel) if channel.isdigit() else 0
    requester_name_input = flask.request.form.get("requester-name", "").strip()
    requester_discord_id_input = flask.request.form.get(
        "requester-discord-id", ""
    ).strip()
    requester_name = requester_name_input or None
    requester_discord_id = requester_discord_id_input or None
    if not requester_name_input and not requester_discord_id_input:
        requester_name = flask.g.discord_display_name
        requester_discord_id = str(flask.g.discord_id) if flask.g.discord_id else None
    link_pairs = tuple(
        (url.strip(), label.strip())
        for url, label in itertools.zip_longest(
            flask.request.form.getlist("link-url"),
            flask.request.form.getlist("link-label"),
            fillvalue="",
        )
    )
    entered_links = tuple(pair for pair in link_pairs if pair[0] or pair[1])

    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        try:
            suggestion_id = rainwave_library.models.suggestions.suggestion_create(
                storage_cnx_,
                title=title,
                description=description,
                channel_id=channel_id,
                kind=kind,
                requester_name=requester_name,
                requester_discord_id=requester_discord_id,
                links=entered_links,
            )
        except ValueError as error:
            return rainwave_library.components.staff_suggestion_create_form(
                title=title,
                description=description,
                channel_id=channel_id or None,
                kind=kind,
                requester_name=requester_name_input,
                requester_discord_id=requester_discord_id_input,
                links=entered_links,
                send_discord_notification=send_discord_notification,
                result=("alert-danger", str(error)),
            )
    finally:
        storage_cnx_.close()

    if send_discord_notification:
        _suggestion_created_announce(
            suggestion_id,
            title=title,
            channel_id=channel_id,
            kind=kind,
            requester_name=requester_name,
            requester_discord_id=requester_discord_id,
        )

    redirect_url = flask.url_for("suggestions")
    if flask.request.headers.get("HX-Request") == "true":
        response = flask.make_response()
        response.headers["HX-Redirect"] = redirect_url
        return response
    return flask.redirect(redirect_url)


@app.route("/suggestions/staff-requester-discord-id", methods=["GET"])
@secure
def suggestion_staff_requester_discord_id() -> str:
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        requester_discord_id = (
            rainwave_library.models.suggestions.suggestion_requester_discord_id_get(
                storage_cnx,
                flask.request.args.get("requester-name", ""),
            )
        )
    finally:
        storage_cnx.close()
    if flask.request.args.get("target") == "edit":
        return rainwave_library.components.suggestion_edit_requester_discord_id_field(
            requester_discord_id or ""
        )
    return rainwave_library.components.staff_suggestion_requester_discord_id_field(
        requester_discord_id or ""
    )


@app.route("/suggestions/link-row", methods=["GET"])
@signed_in
def suggestion_link_row() -> str:
    if "close" in flask.request.args:
        return ""
    return rainwave_library.components.suggestion_link_fields(
        required=flask.request.args.get("required") == "1"
    )


@app.route("/suggestions/rows", methods=["POST"])
@signed_in
def suggestions_rows() -> str:
    query = flask.request.values.get("q")
    filters = _suggestion_filter_set_from_request()
    page = max(int(flask.request.values.get("page", 1)), 1)
    input_channels = filters.channel
    include_unassigned_channel = "unassigned" in input_channels
    channel_ids = [
        int(channel_id)
        for channel_id in input_channels
        if channel_id.isdigit() and int(channel_id) in {1, 2, 3, 4, 6}
    ]
    is_staff = flask.session.get("role") == "staff"
    requester_discord_id = (
        str(flask.g.discord_id or "") if filters.your_suggestions else None
    )
    claimed_by_discord_id = (
        str(flask.g.discord_id or "") if is_staff and filters.your_claims else None
    )
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestions_ = rainwave_library.models.suggestions.suggestions_get(
            storage_cnx,
            query,
            filters.status,
            page,
            requester_discord_id,
            claimed_by_discord_id,
            filters.sort_col,
            filters.sort_dir,
            filters.claimed_by,
            channel_ids,
            filters.type,
            include_unassigned_channel,
            viewer_discord_id=str(flask.g.discord_id or "") or None,
        )
    finally:
        storage_cnx.close()
    return rainwave_library.components.suggestions_rows(suggestions_, page)


def _suggestion_staged_files_get(
    suggestion_id: str,
) -> tuple[
    tuple[tuple[str, int], ...],
    pathlib.Path,
    dict[str, rainwave_library.models.mp3.Mp3TagValues],
]:
    library_root = app.config["LIBRARY_ROOT"]
    staged_files = rainwave_library.models.storage.suggestion_staging_files_get(
        library_root,
        suggestion_id,
    )
    folder_path = rainwave_library.models.storage.suggestion_staging_folder_get(
        library_root,
        suggestion_id,
    )
    music_tags = {}
    for path, _ in staged_files:
        if not path.casefold().endswith(".mp3"):
            continue
        try:
            file_path = rainwave_library.models.storage.suggestion_staging_file_get(
                library_root,
                suggestion_id,
                path,
            )
        except OSError, ValueError:
            music_tags[path] = rainwave_library.models.mp3.Mp3TagValues(
                error="Could not read ID3 tags."
            )
            continue
        music_tags[path] = rainwave_library.models.mp3.id3_tag_values_get(file_path)
    return staged_files, folder_path, music_tags


def _suggestion_file_reviews_get(
    suggestion_id: str,
) -> dict[str, rainwave_library.models.suggestions.SuggestionFileReview]:
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        return rainwave_library.models.suggestions.suggestion_file_reviews_get(
            storage_cnx,
            suggestion_id,
        )
    finally:
        storage_cnx.close()


def _visible_suggestion_get(
    con: sqlite3.Connection,
    suggestion_id: str,
) -> rainwave_library.models.suggestions.SuggestionDetail:
    suggestion = rainwave_library.models.suggestions.suggestion_get(con, suggestion_id)
    if suggestion is None:
        flask.abort(404)
    is_owner = suggestion.is_owned_by(str(flask.g.discord_id or ""))
    if (
        suggestion.status == "draft"
        and not is_owner
        and flask.session.get("role") != "staff"
    ):
        flask.abort(404)
    return suggestion


@app.route("/suggestions/<suggestion_id>", methods=["GET"])
@signed_in
def suggestion_page(suggestion_id: str) -> str:
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        suggestion = _visible_suggestion_get(con, suggestion_id)
        publish_blocked_reason = _suggestion_publish_limit_reason(con, suggestion)
    if flask.session.get("role") != "staff":
        return rainwave_library.components.suggestion_page(
            suggestion, publish_blocked_reason=publish_blocked_reason
        )
    staged_files, folder_path, music_tags = _suggestion_staged_files_get(suggestion_id)
    music_reviews = _suggestion_file_reviews_get(suggestion_id)
    staged_mp3_duration_seconds = (
        rainwave_library.models.storage.suggestion_staging_mp3_duration_get(
            app.config["LIBRARY_ROOT"],
            suggestion_id,
        )
    )
    return rainwave_library.components.suggestion_page(
        suggestion,
        staged_files,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=music_reviews,
        staged_mp3_duration_seconds=staged_mp3_duration_seconds,
    )


@app.route(
    "/suggestions/<suggestion_id>/schedule-release/duration",
    methods=["GET"],
)
@secure
def suggestion_schedule_release_duration(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_,
            suggestion_id,
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)

    release_date = flask.request.args.get("release-date", "")
    release_immediately = flask.request.args.get("release-immediately") == "1"
    staged_duration_seconds = (
        rainwave_library.models.storage.suggestion_staging_mp3_duration_get(
            app.config["LIBRARY_ROOT"],
            suggestion_id,
        )
    )
    upcoming_duration_seconds = None
    if release_date and not release_immediately:
        try:
            upcoming_duration_seconds = (
                rainwave_library.models.storage.upcoming_music_date_mp3_duration_get(
                    app.config["LIBRARY_ROOT"],
                    release_date,
                )
            )
        except ValueError:
            pass
    return rainwave_library.components.suggestion_schedule_release_duration(
        staged_duration_seconds,
        release_immediately=release_immediately,
        release_date=release_date,
        upcoming_duration_seconds=upcoming_duration_seconds,
    )


@app.route(
    "/suggestions/<suggestion_id>/schedule-release/target",
    methods=["GET"],
)
@secure
def suggestion_schedule_release_target(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_,
            suggestion_id,
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)

    release_date = flask.request.args.get("release-date", "")
    release_immediately = flask.request.args.get("release-immediately") == "1"
    if not release_date and not release_immediately:
        return rainwave_library.components.suggestion_schedule_release_target(
            suggestion_id
        )

    try:
        target = rainwave_library.models.storage.suggestion_release_target_get(
            app.config["LIBRARY_ROOT"],
            release_date,
            flask.request.args.get("channel-folder", ""),
            flask.request.args.get("folder-path", ""),
            release_immediately=release_immediately,
        )
    except ValueError as error:
        return rainwave_library.components.suggestion_schedule_release_target(
            suggestion_id,
            message=str(error),
            error=True,
        )
    return rainwave_library.components.suggestion_schedule_release_target(
        suggestion_id,
        target_path=str(target),
    )


@app.route("/suggestions/<suggestion_id>/schedule-release", methods=["POST"])
@secure
def suggestion_schedule_release(suggestion_id: str) -> werkzeug.Response | str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_,
            suggestion_id,
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)

    release_date = flask.request.form.get("release-date", "")
    release_immediately = flask.request.form.get("release-immediately") == "1"
    channel_folder = flask.request.form.get("channel-folder", "")
    folder_path = flask.request.form.get("folder-path", "")
    staged_duration_seconds = (
        rainwave_library.models.storage.suggestion_staging_mp3_duration_get(
            app.config["LIBRARY_ROOT"],
            suggestion_id,
        )
    )
    upcoming_duration_seconds = None
    if release_date and not release_immediately:
        try:
            upcoming_duration_seconds = (
                rainwave_library.models.storage.upcoming_music_date_mp3_duration_get(
                    app.config["LIBRARY_ROOT"],
                    release_date,
                )
            )
        except ValueError:
            pass
    try:
        destination = rainwave_library.models.storage.suggestion_release_schedule(
            app.config["LIBRARY_ROOT"],
            suggestion_id,
            release_date,
            channel_folder,
            folder_path,
            release_immediately=release_immediately,
        )
    except ValueError as error:
        return rainwave_library.components.suggestion_schedule_release_form(
            suggestion,
            release_date=release_date,
            release_immediately=release_immediately,
            channel_folder=channel_folder,
            folder_path=folder_path,
            staged_duration_seconds=staged_duration_seconds,
            upcoming_duration_seconds=upcoming_duration_seconds,
            error=str(error),
        )
    except OSError:
        app.logger.exception(
            "Could not release suggestion %s",
            suggestion_id,
        )
        return rainwave_library.components.suggestion_schedule_release_form(
            suggestion,
            release_date=release_date,
            release_immediately=release_immediately,
            channel_folder=channel_folder,
            folder_path=folder_path,
            staged_duration_seconds=staged_duration_seconds,
            upcoming_duration_seconds=upcoming_duration_seconds,
            error="The suggestion files could not be moved.",
        )

    if release_immediately:
        app.logger.info(
            "Released suggestion %s immediately at %s",
            suggestion_id,
            destination,
        )
        redirect_url = flask.url_for("suggestion_page", suggestion_id=suggestion_id)
    else:
        app.logger.info(
            "Scheduled suggestion %s for release at %s",
            suggestion_id,
            destination,
        )
        redirect_url = flask.url_for(
            "library_browser",
            browser_root=(
                rainwave_library.models.storage.LibraryBrowserRoot.UPCOMING.value
            ),
            path=destination,
        )
    if flask.request.headers.get("HX-Request") == "true":
        response = flask.make_response()
        response.headers["HX-Redirect"] = redirect_url
        return response
    return flask.redirect(redirect_url)


@app.route("/suggestions/<suggestion_id>/files", methods=["POST"])
@secure
def suggestion_files_upload(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)

    uploads = [
        (upload.filename or "", upload.stream)
        for upload in flask.request.files.getlist("files")
    ]
    try:
        uploaded_names = (
            rainwave_library.models.storage.suggestion_staging_files_upload(
                app.config["LIBRARY_ROOT"],
                suggestion_id,
                uploads,
            )
        )
        result = (
            "alert-success",
            (
                f"Uploaded {len(uploaded_names)} "
                f"file{'' if len(uploaded_names) == 1 else 's'}."
            ),
        )
        app.logger.info(
            "Uploaded %d files for suggestion %s",
            len(uploaded_names),
            suggestion_id,
        )
    except ValueError as error:
        result = ("alert-danger", str(error))
    except OSError:
        app.logger.exception("Could not upload files for suggestion %s", suggestion_id)
        result = ("alert-danger", "The files could not be uploaded.")

    staged_files, folder_path, music_tags = _suggestion_staged_files_get(suggestion_id)
    music_reviews = _suggestion_file_reviews_get(suggestion_id)
    return rainwave_library.components.suggestion_files_card(
        suggestion_id,
        staged_files,
        result,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=music_reviews,
    )


@app.route("/suggestions/<suggestion_id>/files", methods=["DELETE"])
@secure
def suggestion_file_delete(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)

        relative_path = flask.request.args.get("path", "")
        try:
            deleted_path = (
                rainwave_library.models.storage.suggestion_staging_file_delete(
                    app.config["LIBRARY_ROOT"],
                    suggestion_id,
                    relative_path,
                )
            )
            rainwave_library.models.suggestions.suggestion_file_review_set(
                storage_cnx_,
                suggestion_id,
                deleted_path,
                "unreviewed",
                reviewed_by_discord_id=None,
            )
            result = ("alert-success", f"Deleted {deleted_path}.")
            app.logger.info(
                "Deleted file %s for suggestion %s",
                deleted_path,
                suggestion_id,
            )
        except ValueError as error:
            result = ("alert-danger", str(error))
        except OSError:
            app.logger.exception(
                "Could not delete file %s for suggestion %s",
                relative_path,
                suggestion_id,
            )
            result = ("alert-danger", "The file could not be deleted.")

        staged_files, folder_path, music_tags = _suggestion_staged_files_get(
            suggestion_id
        )
        music_reviews = rainwave_library.models.suggestions.suggestion_file_reviews_get(
            storage_cnx_,
            suggestion_id,
        )
    finally:
        storage_cnx_.close()

    return rainwave_library.components.suggestion_files_card(
        suggestion_id,
        staged_files,
        result,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=music_reviews,
    )


@app.delete("/suggestions/<suggestion_id>/staging-folder")
@signed_in
def suggestion_folder_delete(suggestion_id: str) -> str:
    if flask.session.get("role") != "staff":
        flask.abort(403)
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            con, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        reviews = rainwave_library.models.suggestions.suggestion_file_reviews_get(
            con, suggestion_id
        )
        # Release the SQLite read transaction while removing the files.
        con.commit()

        try:
            removed = rainwave_library.models.storage.suggestion_staging_folder_delete(
                app.config["LIBRARY_ROOT"], suggestion_id
            )
        except ValueError as error:
            return rainwave_library.components.suggestion_files_card(
                suggestion_id, (), ("alert-danger", str(error))
            )
        except OSError:
            app.logger.exception(
                "Could not remove staging folder for %s", suggestion_id
            )
            result = ("alert-danger", "The staging folder could not be fully removed.")
        else:
            result = (
                ("alert-success", "Removed the staging folder.")
                if removed
                else ("alert-info", "The staging folder was already absent.")
            )

        staged_files, folder_path, music_tags = _suggestion_staged_files_get(
            suggestion_id
        )
        removed_reviews = []
        for review in reviews.values():
            try:
                (folder_path / review.relative_path).lstat()
            except FileNotFoundError:
                removed_reviews.append(review)
            except OSError:
                continue
        rainwave_library.models.suggestions.suggestion_file_reviews_delete(
            con, suggestion_id, removed_reviews
        )
    return rainwave_library.components.suggestion_files_card(
        suggestion_id,
        staged_files,
        result,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=reviews,
    )


@app.route(
    "/suggestions/<suggestion_id>/files/normalize",
    methods=["GET", "POST"],
)
@secure
def suggestion_files_normalize(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_,
            suggestion_id,
        )
        if suggestion is None:
            flask.abort(404)

        staged_files, folder_path, music_tags = _suggestion_staged_files_get(
            suggestion_id
        )
        music_paths = tuple(
            path for path, _ in staged_files if path.casefold().endswith(".mp3")
        )
        normalizations = rainwave_library.models.mp3.filename_normalizations_get(
            music_paths,
            music_tags,
        )
        if flask.request.method == "GET":
            return rainwave_library.components.suggestion_normalize_filenames_form(
                suggestion_id,
                normalizations,
            )

        if any(item.error is not None for item in normalizations):
            result = (
                "alert-danger",
                "Resolve the filename normalization errors before trying again.",
            )
        else:
            requested_renames = {
                item.source_path: item.target_path
                for item in normalizations
                if item.changed and item.target_path is not None
            }
            if not requested_renames:
                result = ("alert-info", "All MP3 filenames are already normalized.")
            else:
                try:
                    completed_renames = (
                        rainwave_library.models.storage.suggestion_staging_files_rename(
                            app.config["LIBRARY_ROOT"],
                            suggestion_id,
                            requested_renames,
                        )
                    )
                    try:
                        rainwave_library.models.suggestions.suggestion_file_review_paths_rename(
                            storage_cnx_,
                            suggestion_id,
                            dict(completed_renames),
                        )
                    except Exception:
                        try:
                            rainwave_library.models.storage.suggestion_staging_files_rename(
                                app.config["LIBRARY_ROOT"],
                                suggestion_id,
                                {
                                    target_path: source_path
                                    for source_path, target_path in completed_renames
                                },
                            )
                        except OSError, ValueError:
                            app.logger.exception(
                                "Could not roll back normalized filenames for "
                                "suggestion %s",
                                suggestion_id,
                            )
                        raise
                except ValueError as error:
                    result = ("alert-danger", str(error))
                except OSError:
                    app.logger.exception(
                        "Could not normalize filenames for suggestion %s",
                        suggestion_id,
                    )
                    result = (
                        "alert-danger",
                        "The MP3 filenames could not be normalized.",
                    )
                else:
                    renamed_count = len(completed_renames)
                    result = (
                        "alert-success",
                        (
                            f"Normalized {renamed_count} MP3 filename"
                            f"{'' if renamed_count == 1 else 's'}."
                        ),
                    )
                    app.logger.info(
                        "Normalized %d MP3 filenames for suggestion %s",
                        renamed_count,
                        suggestion_id,
                    )

        staged_files, folder_path, music_tags = _suggestion_staged_files_get(
            suggestion_id
        )
        music_reviews = rainwave_library.models.suggestions.suggestion_file_reviews_get(
            storage_cnx_,
            suggestion_id,
        )
    finally:
        storage_cnx_.close()

    return rainwave_library.components.suggestion_files_card(
        suggestion_id,
        staged_files,
        result,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=music_reviews,
    )


@app.route("/suggestions/<suggestion_id>/files/review", methods=["POST"])
@secure
def suggestion_file_review(suggestion_id: str) -> str:
    relative_path, _ = _suggestion_staged_file_get(suggestion_id, {".mp3"})
    decision = flask.request.form.get("decision", "")
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        rainwave_library.models.suggestions.suggestion_file_review_set(
            storage_cnx_,
            suggestion_id,
            relative_path,
            decision,
            reviewed_by_discord_id=(
                str(flask.g.discord_id) if flask.g.discord_id else None
            ),
        )
        review = rainwave_library.models.suggestions.suggestion_file_reviews_get(
            storage_cnx_,
            suggestion_id,
        ).get(relative_path)
    except ValueError as error:
        flask.abort(400, str(error))
    finally:
        storage_cnx_.close()
    return rainwave_library.components.suggestion_music_review_controls(
        suggestion_id,
        relative_path,
        review,
    )


@app.route("/suggestions/<suggestion_id>/files/tags", methods=["POST"])
@secure
def suggestion_file_tags_update(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)

    scope = flask.request.form.get("scope")
    if scope == "file":
        relative_path = flask.request.form.get("path", "")
        if not relative_path.casefold().endswith(".mp3"):
            result = ("alert-danger", "Choose an MP3 file.")
        else:
            tag_values = {
                tag_name: flask.request.form.get(tag_name, "")
                for tag_name in rainwave_library.models.mp3.ID3_TAG_LABELS
            }
            try:
                file_path = rainwave_library.models.storage.suggestion_staging_file_get(
                    app.config["LIBRARY_ROOT"],
                    suggestion_id,
                    relative_path,
                )
                rainwave_library.models.mp3.id3_tag_values_set_all(
                    file_path,
                    tag_values,
                )
                result = (
                    "alert-success",
                    f"Updated tags for {relative_path}.",
                )
            except (OSError, ValueError) as error:
                result = ("alert-danger", str(error))
    else:
        tag_name = flask.request.form.get("tag", "")
        value = flask.request.form.get("value", "")
        tag_label = rainwave_library.models.mp3.ID3_TAG_LABELS.get(tag_name)
        if tag_label is None:
            result = ("alert-danger", "Choose a valid ID3 tag.")
        elif scope == "all":
            staged_files = rainwave_library.models.storage.suggestion_staging_files_get(
                app.config["LIBRARY_ROOT"],
                suggestion_id,
            )
            music_paths = [
                path for path, _ in staged_files if path.casefold().endswith(".mp3")
            ]
            updated_count = 0
            failed_count = 0
            for path in music_paths:
                try:
                    file_path = (
                        rainwave_library.models.storage.suggestion_staging_file_get(
                            app.config["LIBRARY_ROOT"],
                            suggestion_id,
                            path,
                        )
                    )
                    rainwave_library.models.mp3.id3_tag_values_set(
                        file_path,
                        tag_name,
                        value,
                    )
                    updated_count += 1
                except OSError, ValueError:
                    failed_count += 1
                    app.logger.exception(
                        "Could not update %s for suggestion file %s",
                        tag_name,
                        path,
                    )
            if not music_paths:
                result = ("alert-danger", "There are no MP3 files to update.")
            elif failed_count:
                result = (
                    "alert-warning",
                    (
                        f"Updated {tag_label} for {updated_count} MP3 "
                        f"file{'' if updated_count == 1 else 's'}; "
                        f"{failed_count} could not be updated."
                    ),
                )
            else:
                result = (
                    "alert-success",
                    (
                        f"Updated {tag_label} for {updated_count} MP3 "
                        f"file{'' if updated_count == 1 else 's'}."
                    ),
                )
        else:
            relative_path = flask.request.form.get("path", "")
            if not relative_path.casefold().endswith(".mp3"):
                result = ("alert-danger", "Choose an MP3 file.")
            else:
                try:
                    file_path = (
                        rainwave_library.models.storage.suggestion_staging_file_get(
                            app.config["LIBRARY_ROOT"],
                            suggestion_id,
                            relative_path,
                        )
                    )
                    rainwave_library.models.mp3.id3_tag_values_set(
                        file_path,
                        tag_name,
                        value,
                    )
                    result = (
                        "alert-success",
                        f"Updated {tag_label} for {relative_path}.",
                    )
                except (OSError, ValueError) as error:
                    result = ("alert-danger", str(error))

    staged_files, folder_path, music_tags = _suggestion_staged_files_get(suggestion_id)
    music_reviews = _suggestion_file_reviews_get(suggestion_id)
    return rainwave_library.components.suggestion_files_card(
        suggestion_id,
        staged_files,
        result,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=music_reviews,
    )


def _suggestion_staged_file_get(
    suggestion_id: str,
    allowed_extensions: set[str],
) -> tuple[str, pathlib.Path]:
    relative_path = flask.request.args.get("path", "")
    extension = pathlib.PurePosixPath(
        relative_path.replace("\\", "/")
    ).suffix.casefold()
    if extension not in allowed_extensions:
        flask.abort(404)

    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)

    try:
        file_path = rainwave_library.models.storage.suggestion_staging_file_get(
            app.config["LIBRARY_ROOT"],
            suggestion_id,
            relative_path,
        )
    except OSError, ValueError:
        flask.abort(404)
    return relative_path, file_path


@app.route("/suggestions/<suggestion_id>/files/preview", methods=["GET"])
@secure
def suggestion_file_preview(suggestion_id: str) -> flask.Response:
    image_types = {
        ".gif": "image/gif",
        ".jpeg": "image/jpeg",
        ".jpg": "image/jpeg",
        ".png": "image/png",
    }
    relative_path, image_path = _suggestion_staged_file_get(
        suggestion_id,
        set(image_types),
    )
    extension = pathlib.PurePosixPath(
        relative_path.replace("\\", "/")
    ).suffix.casefold()

    response = flask.send_file(
        image_path,
        conditional=True,
        mimetype=image_types[extension],
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/suggestions/<suggestion_id>/files/preview-modal", methods=["GET"])
@secure
def suggestion_file_preview_modal(suggestion_id: str) -> str:
    relative_path, _ = _suggestion_staged_file_get(
        suggestion_id,
        set(rainwave_library.models.storage.SUGGESTION_IMAGE_SUFFIXES),
    )
    return rainwave_library.components.suggestion_image_preview_modal(
        suggestion_id,
        relative_path,
    )


@app.route(
    "/suggestions/<suggestion_id>/files/rename-image",
    methods=["GET", "POST"],
)
@secure
def suggestion_image_rename(suggestion_id: str) -> werkzeug.Response | str:
    relative_path, _ = _suggestion_staged_file_get(
        suggestion_id,
        set(rainwave_library.models.storage.SUGGESTION_IMAGE_SUFFIXES),
    )
    if flask.request.method == "GET":
        return rainwave_library.components.suggestion_image_rename_form(
            suggestion_id,
            relative_path,
        )

    filename = flask.request.form.get("filename", "")
    try:
        source_path, target_path = (
            rainwave_library.models.storage.suggestion_staging_image_rename(
                app.config["LIBRARY_ROOT"],
                suggestion_id,
                relative_path,
                filename,
            )
        )
    except ValueError as error:
        response = flask.make_response(
            rainwave_library.components.suggestion_image_rename_form(
                suggestion_id,
                relative_path,
                filename=filename,
                error=str(error),
            )
        )
        response.headers["HX-Retarget"] = "#modal-lg-content"
        response.headers["HX-Reswap"] = "outerHTML"
        return response
    except OSError:
        app.logger.exception(
            "Could not rename image %s for suggestion %s",
            relative_path,
            suggestion_id,
        )
        response = flask.make_response(
            rainwave_library.components.suggestion_image_rename_form(
                suggestion_id,
                relative_path,
                filename=filename,
                error="The image file could not be renamed.",
            )
        )
        response.headers["HX-Retarget"] = "#modal-lg-content"
        response.headers["HX-Reswap"] = "outerHTML"
        return response

    if source_path == target_path:
        result = ("alert-info", "The image filename is unchanged.")
    else:
        result = (
            "alert-success",
            f"Renamed {source_path} to {target_path}.",
        )
        app.logger.info(
            "Renamed image %s to %s for suggestion %s",
            source_path,
            target_path,
            suggestion_id,
        )

    staged_files, folder_path, music_tags = _suggestion_staged_files_get(suggestion_id)
    music_reviews = _suggestion_file_reviews_get(suggestion_id)
    return rainwave_library.components.suggestion_files_card(
        suggestion_id,
        staged_files,
        result,
        folder_path=str(folder_path),
        music_tags=music_tags,
        music_reviews=music_reviews,
    )


@app.route("/suggestions/<suggestion_id>/files/play", methods=["GET"])
@secure
def suggestion_file_play(suggestion_id: str) -> str:
    relative_path, _ = _suggestion_staged_file_get(suggestion_id, {".mp3"})
    return rainwave_library.components.suggestion_file_player(
        suggestion_id,
        relative_path,
    )


@app.route("/suggestions/<suggestion_id>/files/stream", methods=["GET"])
@secure
def suggestion_file_stream(suggestion_id: str) -> flask.Response:
    _, audio_path = _suggestion_staged_file_get(suggestion_id, {".mp3"})
    response = flask.send_file(
        audio_path,
        conditional=True,
        mimetype="audio/mpeg",
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/suggestions/<suggestion_id>/details", methods=["GET"])
@signed_in
def suggestion_details(suggestion_id: str) -> str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
        publish_blocked_reason = (
            _suggestion_publish_limit_reason(storage_cnx_, suggestion)
            if suggestion is not None
            and suggestion.requester_discord_id == str(flask.g.discord_id or "")
            else None
        )
    finally:
        storage_cnx_.close()
    if suggestion is None:
        flask.abort(404)
    if suggestion.status == "draft" and suggestion.requester_discord_id != str(
        flask.g.discord_id or ""
    ):
        flask.abort(404)
    editable = (
        flask.session.get("role") == "staff" and flask.request.args.get("view") != "1"
    )
    return rainwave_library.components.suggestion_detail_row(
        suggestion,
        editable=editable,
        publish_blocked_reason=publish_blocked_reason,
    )


def _suggestion_for_text_edit(
    con: sqlite3.Connection,
    suggestion_id: str,
    *,
    actor_discord_id: str,
    is_staff: bool,
) -> rainwave_library.models.suggestions.SuggestionDetail:
    suggestion = rainwave_library.models.suggestions.suggestion_get(con, suggestion_id)
    if suggestion is None:
        flask.abort(404)
    if is_staff:
        return suggestion
    if not suggestion.is_owned_by(actor_discord_id):
        flask.abort(404 if suggestion.status == "draft" else 403)
    if suggestion.status not in suggestion.owner_editable_statuses:
        flask.abort(
            409, "Only draft, new, or claimed suggestions can be edited by their owner."
        )
    return suggestion


@app.route("/suggestions/<suggestion_id>/description", methods=["GET", "POST"])
@signed_in
def suggestion_description(suggestion_id: str) -> str:
    actor_discord_id = str(flask.g.discord_id or "")
    is_staff = flask.session.get("role") == "staff"
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = _suggestion_for_text_edit(
            storage_cnx_,
            suggestion_id,
            actor_discord_id=actor_discord_id,
            is_staff=is_staff,
        )

        if flask.request.method == "GET":
            if "close" in flask.request.args:
                return rainwave_library.components.suggestion_description_block(
                    suggestion, editable=True
                )
            return rainwave_library.components.suggestion_description_form(suggestion)

        description = flask.request.form.get("description", "")
        try:
            updated = rainwave_library.models.suggestions.suggestion_description_update(
                storage_cnx_,
                suggestion_id,
                requester_discord_id=actor_discord_id,
                description=description,
                actor_name=flask.g.discord_display_name,
                is_staff=is_staff,
            )
        except ValueError as error:
            return rainwave_library.components.suggestion_description_form(
                suggestion,
                description=description,
                error=str(error),
            )
        if not updated:
            flask.abort(403)
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    return rainwave_library.components.suggestion_description_block(
        suggestion, editable=True
    )


@app.route("/suggestions/<suggestion_id>/title", methods=["GET", "POST"])
@signed_in
def suggestion_title(suggestion_id: str) -> werkzeug.Response | str:
    actor_discord_id = str(flask.g.discord_id or "")
    is_staff = flask.session.get("role") == "staff"
    page_heading = flask.request.values.get("view") == "page"
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = _suggestion_for_text_edit(
            storage_cnx_,
            suggestion_id,
            actor_discord_id=actor_discord_id,
            is_staff=is_staff,
        )

        if flask.request.method == "GET":
            if "close" in flask.request.args:
                return rainwave_library.components.suggestion_title_block(
                    suggestion, editable=True, page_heading=page_heading
                )
            return rainwave_library.components.suggestion_title_form(suggestion)

        title = flask.request.form.get("title", "")
        try:
            updated = rainwave_library.models.suggestions.suggestion_title_update(
                storage_cnx_,
                suggestion_id,
                requester_discord_id=actor_discord_id,
                title=title,
                actor_name=flask.g.discord_display_name,
                is_staff=is_staff,
            )
        except ValueError as error:
            return rainwave_library.components.suggestion_title_form(
                suggestion,
                title=title,
                error=str(error),
            )
        if not updated:
            flask.abort(403)
        if page_heading and title.strip() != suggestion.title:
            # Action confirmations and the staff release form also use the title.
            response = flask.make_response()
            response.headers["HX-Refresh"] = "true"
            return response
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    return rainwave_library.components.suggestion_title_block(
        suggestion, editable=True, page_heading=page_heading
    )


def _suggestion_action_response(
    suggestion: rainwave_library.models.suggestions.SuggestionDetail | None,
    *,
    redirect_without_htmx: bool = False,
) -> werkzeug.Response | str:
    is_htmx = flask.request.headers.get("HX-Request") == "true"
    if flask.request.values.get("view") == "page":
        url = (
            flask.url_for("suggestion_page", suggestion_id=suggestion.id)
            if suggestion is not None
            else flask.url_for("suggestions")
        )
        if is_htmx:
            response = flask.make_response()
            response.headers["HX-Redirect"] = url
            return response
        return flask.redirect(url)
    if redirect_without_htmx and not is_htmx:
        return flask.redirect(flask.url_for("suggestions"))
    return rainwave_library.components.suggestion_row(suggestion) if suggestion else ""


@app.route("/suggestions/<suggestion_id>/draft", methods=["POST"])
@signed_in
def suggestion_unpublish(suggestion_id: str) -> werkzeug.Response | str:
    requester_discord_id = str(flask.g.discord_id or "")
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        if (
            not requester_discord_id
            or suggestion.requester_discord_id != requester_discord_id
        ):
            flask.abort(403)
        if suggestion.status != "new":
            flask.abort(409, "Only new suggestions can be saved as drafts.")

        unpublished = rainwave_library.models.suggestions.suggestion_unpublish(
            storage_cnx_,
            suggestion_id,
            requester_discord_id=requester_discord_id,
            actor_name=flask.g.discord_display_name,
        )
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    if not unpublished:
        flask.abort(409, "This suggestion is no longer available to save as a draft.")
    return _suggestion_action_response(suggestion)


@app.route("/suggestions/<suggestion_id>/publish", methods=["POST"])
@signed_in
def suggestion_publish(suggestion_id: str) -> werkzeug.Response | str:
    requester_discord_id = str(flask.g.discord_id or "")
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        if (
            not requester_discord_id
            or suggestion.requester_discord_id != requester_discord_id
        ):
            flask.abort(403)
        if suggestion.status != "draft":
            flask.abort(409, "Only draft suggestions can be published.")
        channel_id = suggestion.primary_channel_id
        if channel_id is None and suggestion.channel_ids:
            channel_id = suggestion.channel_ids[0]
        publish_blocked_reason = _suggestion_publish_limit_reason(
            storage_cnx_, suggestion
        )
        if publish_blocked_reason:
            flask.abort(409, publish_blocked_reason)

        published = rainwave_library.models.suggestions.suggestion_publish(
            storage_cnx_,
            suggestion_id,
            requester_discord_id=requester_discord_id,
            actor_name=flask.g.discord_display_name,
            limits_apply=flask.session.get("role") != "staff",
        )
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    if not published:
        flask.abort(409, "This suggestion is no longer available to publish.")
    _suggestion_created_announce(
        suggestion.id,
        title=suggestion.title,
        channel_id=channel_id or 0,
        kind=suggestion.kind,
        requester_name=suggestion.requester_name,
        requester_discord_id=suggestion.requester_discord_id,
    )
    return _suggestion_action_response(suggestion)


@app.route("/suggestions/<suggestion_id>/activity", methods=["GET"])
@signed_in
def suggestion_activity(suggestion_id: str) -> str:
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        suggestion = _visible_suggestion_get(con, suggestion_id)
    return rainwave_library.components.suggestion_activity_block(
        suggestion,
        comments_only=flask.request.args.get("comments_only") == "1",
    )


@app.route("/suggestions/<suggestion_id>/comment", methods=["GET", "POST"])
@signed_in
def suggestion_comment(suggestion_id: str) -> werkzeug.Response | str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        if suggestion.status not in (
            rainwave_library.models.suggestions.Suggestion.open_statuses
        ):
            flask.abort(409, "Comments can only be added to open suggestions.")
        if flask.request.method == "GET":
            return rainwave_library.components.suggestion_comment_form(suggestion)

        body = flask.request.form.get("body", "")
        try:
            added = rainwave_library.models.suggestions.suggestion_comment_add(
                storage_cnx_,
                suggestion_id,
                actor_name=flask.g.discord_display_name,
                actor_discord_id=(
                    str(flask.g.discord_id) if flask.g.discord_id else None
                ),
                body=body,
            )
        except ValueError as error:
            response = flask.make_response(
                rainwave_library.components.suggestion_comment_form(
                    suggestion, body=body, error=str(error)
                )
            )
            response.headers["HX-Retarget"] = "#modal-lg-content"
            response.headers["HX-Reswap"] = "outerHTML"
            return response
        if not added:
            flask.abort(409, "Comments can only be added to open suggestions.")
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    return rainwave_library.components.suggestion_activity_block(suggestion)


@app.route("/suggestions/<suggestion_id>/link", methods=["GET", "POST"])
@signed_in
def suggestion_link(suggestion_id: str) -> werkzeug.Response | str:
    requester_discord_id = str(flask.g.discord_id or "")
    is_staff = flask.session.get("role") == "staff"
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        if not is_staff and (
            not requester_discord_id
            or suggestion.requester_discord_id != requester_discord_id
        ):
            flask.abort(403)
        if not is_staff and suggestion.status not in (
            rainwave_library.models.suggestions.Suggestion.owner_editable_statuses
        ):
            flask.abort(
                409,
                "Links can only be added while a suggestion is draft, new, or claimed.",
            )

        if flask.request.method == "GET":
            if "close" in flask.request.args:
                return rainwave_library.components.suggestion_link_button(suggestion_id)
            return rainwave_library.components.suggestion_link_form(suggestion_id)

        url = flask.request.form.get("url", "")
        label = flask.request.form.get("label", "")
        try:
            added = rainwave_library.models.suggestions.suggestion_link_add(
                storage_cnx_,
                suggestion_id,
                url=url,
                label=label,
                actor_name=flask.g.discord_display_name,
                actor_discord_id=requester_discord_id,
                is_staff=is_staff,
            )
        except ValueError as error:
            response = flask.make_response(
                rainwave_library.components.suggestion_link_form(
                    suggestion_id, url=url, label=label, error=str(error)
                )
            )
            response.headers["HX-Retarget"] = f"#suggestion-add-link-{suggestion_id}"
            response.headers["HX-Reswap"] = "innerHTML"
            return response
        if not added:
            flask.abort(403)
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    return rainwave_library.components.suggestion_links_block(suggestion)


@app.route(
    "/suggestions/<suggestion_id>/link/<link_id>",
    methods=["DELETE"],
)
@signed_in
def suggestion_link_delete(suggestion_id: str, link_id: str) -> str:
    actor_discord_id = str(flask.g.discord_id or "")
    is_staff = flask.session.get("role") == "staff"
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        is_owner = bool(actor_discord_id) and (
            suggestion.requester_discord_id == actor_discord_id
        )
        if not is_owner and not is_staff:
            flask.abort(403)
        if not is_staff and suggestion.status not in (
            rainwave_library.models.suggestions.Suggestion.owner_editable_statuses
        ):
            flask.abort(
                409,
                "Links can only be deleted while a suggestion is draft, new, or "
                "claimed.",
            )
        if not any(link.id == link_id for link in suggestion.links):
            flask.abort(404)

        deleted = rainwave_library.models.suggestions.suggestion_link_delete(
            storage_cnx,
            suggestion_id,
            link_id,
            actor_name=flask.g.discord_display_name,
            actor_discord_id=actor_discord_id,
            is_staff=is_staff,
        )
    finally:
        storage_cnx.close()

    if not deleted:
        flask.abort(404)
    return ""


@app.route("/suggestions/<suggestion_id>/claim", methods=["POST"])
@secure
def suggestion_claim(suggestion_id: str) -> werkzeug.Response | str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        claimed = rainwave_library.models.suggestions.suggestion_claim(
            storage_cnx_,
            suggestion_id,
            flask.g.discord_display_name or "",
            str(flask.g.discord_id or ""),
        )
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    except ValueError as error:
        flask.abort(400, str(error))
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    if not claimed:
        flask.abort(409, "This suggestion is no longer available to claim.")
    return _suggestion_action_response(suggestion)


@app.route("/suggestions/<suggestion_id>/assign", methods=["GET", "POST"])
@secure
def suggestion_assign(suggestion_id: str) -> werkzeug.Response | str:
    actor_discord_id = str(flask.g.discord_id or "")
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        is_assigned = bool(
            suggestion.claimed_by_name or suggestion.claimed_by_discord_id
        )
        if (
            suggestion.status
            not in rainwave_library.models.suggestions.Suggestion.assignable_statuses
            or (is_assigned and suggestion.status != "claimed")
        ):
            flask.abort(
                409,
                "Only claimed suggestions or unassigned new, accepted, completed, "
                "or declined suggestions can be assigned.",
            )

        excluded_staff_id = None
        if suggestion.status == "new":
            excluded_staff_id = actor_discord_id
        elif suggestion.status == "claimed":
            excluded_staff_id = suggestion.claimed_by_discord_id
        staff_users = rainwave_library.models.storage.staff_users_get(
            storage_cnx,
            exclude_discord_id=excluded_staff_id,
        )
        if flask.request.method == "GET":
            return rainwave_library.components.suggestion_assign_form(
                suggestion,
                staff_users,
            )

        assignee_discord_id = flask.request.form.get("assignee-discord-id", "")
        try:
            assigned = rainwave_library.models.suggestions.suggestion_assign(
                storage_cnx,
                suggestion_id,
                assignee_discord_id,
                actor_name=flask.g.discord_display_name,
                actor_discord_id=actor_discord_id,
            )
        except ValueError as error:
            response = flask.make_response(
                rainwave_library.components.suggestion_assign_form(
                    suggestion,
                    staff_users,
                    assignee_discord_id=assignee_discord_id,
                    error=str(error),
                )
            )
            response.headers["HX-Retarget"] = "#modal-lg-content"
            response.headers["HX-Reswap"] = "outerHTML"
            return response

        if not assigned:
            flask.abort(409, "This suggestion is no longer available to assign.")
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx, suggestion_id
        )
    finally:
        storage_cnx.close()

    if suggestion is None:
        flask.abort(404)
    return _suggestion_action_response(suggestion)


@app.route("/suggestions/<suggestion_id>/release", methods=["POST"])
@signed_in
def suggestion_release(suggestion_id: str) -> werkzeug.Response | str:
    storage_cnx_ = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        released = rainwave_library.models.suggestions.suggestion_release(
            storage_cnx_,
            suggestion_id,
            flask.g.discord_display_name or "",
            str(flask.g.discord_id or ""),
        )
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx_, suggestion_id
        )
    except ValueError as error:
        flask.abort(400, str(error))
    finally:
        storage_cnx_.close()

    if suggestion is None:
        flask.abort(404)
    if not released:
        flask.abort(409, "Only the claimant can release this suggestion claim.")
    return _suggestion_action_response(suggestion)


def _suggestion_resolve(
    suggestion_id: str, resolution: typing.Literal["accept", "decline"]
) -> werkzeug.Response | str:
    accepting = resolution == "accept"
    status = "accepted" if accepting else "declined"
    actor_id = str(flask.g.discord_id) if flask.g.discord_id else None
    actor_name = flask.g.discord_display_name
    commenter = f"<@{actor_id}>" if actor_id else actor_name or "A staff member"
    attribution = f"\n\n{commenter} said: "
    comment = flask.request.form.get("comment", "").replace("\r\n", "\n").strip()
    send_notification = flask.request.form.get("send-discord-notification") == "1"

    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            con, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        if suggestion.status not in ("new", "claimed"):
            flask.abort(409, f"Only new or claimed suggestions can be {status}.")

        content = _suggestion_resolution_text(suggestion, status)
        footer = _suggestion_discord_footer(suggestion_id)
        discord = rainwave_library.models.discord
        remaining = discord.MESSAGE_CONTENT_LIMIT - discord.message_length(
            content + footer
        )
        comment_limit = max(0, remaining - discord.message_length(attribution))
        error = None
        if send_notification and remaining < 0:
            error = (
                "The suggestion details alone exceed Discord's message limit. "
                "Shorten the suggestion title or turn off the Discord notification."
            )
        elif send_notification and discord.message_length(comment) > comment_limit:
            error = (
                f"Shorten the comment to {comment_limit:,} characters or fewer, "
                "or turn off the Discord notification."
            )
        if flask.request.method == "GET" or error:
            form = rainwave_library.components.suggestion_resolution_form(
                suggestion,
                resolution=resolution,
                comment_limit=comment_limit,
                comment=comment,
                error=error,
            )
            if not error:
                return form
            response = flask.make_response(form)
            response.headers["HX-Retarget"] = "#modal-lg-content"
            response.headers["HX-Reswap"] = "outerHTML"
            if flask.request.headers.get("HX-Request") != "true":
                response.status_code = 422
            return response

        mentioned_ids = (
            (suggestion.requester_discord_id,)
            if suggestion.requester_discord_id
            else ()
        )
        if send_notification and comment:
            content += attribution + comment
            if actor_id and actor_id not in mentioned_ids:
                mentioned_ids += (actor_id,)
        resolve = (
            rainwave_library.models.suggestions.suggestion_accept
            if accepting
            else rainwave_library.models.suggestions.suggestion_decline
        )
        if not resolve(
            con,
            suggestion_id,
            actor_name=actor_name,
            actor_discord_id=actor_id,
            comment=comment,
        ):
            flask.abort(409, f"This suggestion is no longer available to {resolution}.")
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            con, suggestion_id
        )

    if suggestion is None:
        flask.abort(404)
    if send_notification:
        _suggestion_discord_message_send(suggestion_id, content, mentioned_ids)
    return _suggestion_action_response(suggestion, redirect_without_htmx=True)


@app.route("/suggestions/<suggestion_id>/decline", methods=["GET", "POST"])
@secure
def suggestion_decline(suggestion_id: str) -> werkzeug.Response | str:
    return _suggestion_resolve(suggestion_id, "decline")


@app.route("/suggestions/<suggestion_id>/accept", methods=["GET", "POST"])
@secure
def suggestion_accept(suggestion_id: str) -> werkzeug.Response | str:
    return _suggestion_resolve(suggestion_id, "accept")


@app.route("/suggestions/<suggestion_id>/complete", methods=["POST"])
@secure
def suggestion_complete(suggestion_id: str) -> werkzeug.Response | str:
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        completed = rainwave_library.models.suggestions.suggestion_complete(
            storage_cnx,
            suggestion_id,
            actor_name=flask.g.discord_display_name,
            actor_discord_id=(str(flask.g.discord_id) if flask.g.discord_id else None),
        )
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx, suggestion_id
        )
    finally:
        storage_cnx.close()

    if suggestion is None:
        flask.abort(404)
    if not completed:
        flask.abort(409, "Only accepted suggestions can be marked as completed.")
    return _suggestion_action_response(suggestion)


@app.route("/suggestions/<suggestion_id>", methods=["POST"])
@secure
def suggestion_update(suggestion_id: str) -> werkzeug.Response | str:
    def optional_value(name: str) -> str | None:
        value = flask.request.form.get(name, "").strip()
        return value or None

    detail_page = flask.request.values.get("view") == "page"
    with closing(
        rainwave_library.models.storage.connection_get(app.config["STORAGE_CNX"])
    ) as con:
        previous_suggestion = rainwave_library.models.suggestions.suggestion_get(
            con, suggestion_id
        )
        if previous_suggestion is None:
            flask.abort(404)
        try:
            channel_ids = [
                int(channel_id)
                for channel_id in flask.request.form.getlist("channels")
                if channel_id.isdigit()
            ]
            primary_channel = flask.request.form.get("primary-channel", "")
            updated = rainwave_library.models.suggestions.suggestion_update(
                con,
                suggestion_id,
                title=flask.request.form.get("title", ""),
                kind=flask.request.form.get("kind", ""),
                status=flask.request.form.get("status", ""),
                description=flask.request.form.get("description", ""),
                requester_name=optional_value("requester-name"),
                requester_discord_id=optional_value("requester-discord-id"),
                requested_at=optional_value("requested-at"),
                channel_ids=channel_ids,
                primary_channel_id=(
                    int(primary_channel) if primary_channel.isdigit() else None
                ),
                actor_name=flask.g.discord_display_name,
                actor_discord_id=(
                    str(flask.g.discord_id) if flask.g.discord_id else None
                ),
            )
        except ValueError as error:
            if detail_page:
                is_htmx = flask.request.headers.get("HX-Request") == "true"
                return flask.Response(
                    str(error),
                    status=200 if is_htmx else 400,
                    mimetype="text/plain",
                )
            return rainwave_library.components.suggestion_detail_row(
                previous_suggestion,
                editable=True,
                edit_result=("alert-danger", str(error)),
            )
        if not updated:
            flask.abort(404)
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            con, suggestion_id
        )

    if suggestion is None:
        flask.abort(404)
    if previous_suggestion.status != suggestion.status and suggestion.status in (
        "accepted",
        "declined",
    ):
        _suggestion_discord_message_send(
            suggestion.id,
            _suggestion_resolution_text(suggestion, suggestion.status),
            (suggestion.requester_discord_id,)
            if suggestion.requester_discord_id
            else (),
        )
    if detail_page:
        return _suggestion_action_response(suggestion)
    return rainwave_library.components.suggestion_detail_row(
        suggestion, editable=True, edit_result=("alert-success", "Suggestion updated.")
    )


@app.route("/suggestions/<suggestion_id>", methods=["DELETE"])
@signed_in
def suggestion_delete(suggestion_id: str) -> werkzeug.Response | str:
    requester_discord_id = str(flask.g.discord_id or "")
    staff_delete = (
        flask.session.get("role") == "staff"
        and flask.request.args.get("draft_only") != "1"
    )
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx, suggestion_id
        )
        if suggestion is None:
            flask.abort(404)
        if not staff_delete:
            if (
                not requester_discord_id
                or suggestion.requester_discord_id != requester_discord_id
            ):
                flask.abort(403)
            if suggestion.status != "draft":
                flask.abort(
                    409, "Only draft suggestions can be deleted by their owner."
                )

        deleted = rainwave_library.models.suggestions.suggestion_delete(
            storage_cnx,
            suggestion_id,
            requester_discord_id=None if staff_delete else requester_discord_id,
        )
    finally:
        storage_cnx.close()

    if not deleted:
        if staff_delete:
            flask.abort(404)
        flask.abort(409, "This suggestion is no longer available to delete.")
    return _suggestion_action_response(None)


@app.route("/suggestions/<suggestion_id>/row", methods=["GET"])
@signed_in
def suggestion_row(suggestion_id: str) -> str:
    storage_cnx = rainwave_library.models.storage.connection_get(
        app.config["STORAGE_CNX"]
    )
    try:
        suggestion = rainwave_library.models.suggestions.suggestion_get(
            storage_cnx, suggestion_id
        )
    finally:
        storage_cnx.close()
    if suggestion is None:
        flask.abort(404)
    if suggestion.status == "draft" and suggestion.requester_discord_id != str(
        flask.g.discord_id or ""
    ):
        flask.abort(404)
    return rainwave_library.components.suggestion_row(suggestion)


@app.route("/sign-in", methods=["GET"])
def sign_in() -> werkzeug.Response:
    state = secrets.token_urlsafe()
    flask.session.update({"state": state})
    redirect_uri = external_url_for("authorize")
    query = {
        "client_id": app.config["OPENID_CLIENT_ID"],
        "prompt": "none",
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "guilds.members.read",
        "state": state,
    }
    auth_endpoint = "https://discord.com/oauth2/authorize"
    auth_url = f"{auth_endpoint}?{urllib.parse.urlencode(query)}"
    return flask.redirect(auth_url, 307)


@app.route("/sign-out", methods=["GET"])
def sign_out() -> werkzeug.Response:
    for key in (*_IDENTITY_SESSION_KEYS, "impersonator"):
        flask.session.pop(key, None)
    return flask.redirect(flask.url_for("index"))


@app.route("/songs", methods=["GET"])
@secure
def songs() -> str:
    return rainwave_library.components.songs_index()


@app.route("/songs/<int:song_id>", methods=["GET"])
@secure
def songs_detail(song_id: int) -> str:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    file_info = (
        rainwave_library.models.mp3.mp3_file_info_get(song.filename)
        if song.verified
        else None
    )
    return rainwave_library.components.songs_detail(
        song,
        file_size_bytes=file_info.file_size_bytes if file_info else None,
        audio_bitrate_bps=file_info.bitrate_bps if file_info else None,
    )


@app.route("/songs/<int:song_id>/change-channels/target", methods=["GET"])
@secure
def songs_change_channels_target(song_id: int) -> str:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    try:
        new_filename = rainwave_library.models.rainwave.song_channel_filename_get(
            song.filename,
            app.config["LIBRARY_ROOT"],
            flask.request.args.get("channel-root-folder", ""),
        )
    except ValueError as error:
        return rainwave_library.components.songs_change_channels_target(
            error=str(error)
        )
    return rainwave_library.components.songs_change_channels_target(
        new_filename=str(new_filename)
    )


@app.route("/songs/<int:song_id>/change-channels", methods=["POST"])
@secure
def songs_change_channels(song_id: int) -> werkzeug.Response | str:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    channel_root_folder = flask.request.form.get("channel-root-folder", "")
    new_filename: pathlib.Path | None = None
    try:
        new_filename = rainwave_library.models.rainwave.song_channel_filename_get(
            song.filename,
            app.config["LIBRARY_ROOT"],
            channel_root_folder,
        )
        destination = rainwave_library.models.rainwave.song_channel_change(
            song.filename,
            app.config["LIBRARY_ROOT"],
            channel_root_folder,
        )
    except ValueError as error:
        return rainwave_library.components.songs_change_channels_form(
            song,
            channel_root_folder=channel_root_folder,
            new_filename=str(new_filename) if new_filename is not None else None,
            error=str(error),
        )
    except OSError:
        app.logger.exception("Could not change channels for song %s", song_id)
        return rainwave_library.components.songs_change_channels_form(
            song,
            channel_root_folder=channel_root_folder,
            new_filename=str(new_filename) if new_filename is not None else None,
            error="The song file could not be moved.",
        )

    app.logger.info(
        "Changed channels for song %s by moving it to %s",
        song_id,
        destination,
    )
    # Give the scanner time to update the filename and channel in the database.
    time.sleep(1)
    redirect_url = flask.url_for("songs_detail", song_id=song_id)
    if flask.request.headers.get("HX-Request") == "true":
        response = flask.make_response()
        response.headers["HX-Redirect"] = redirect_url
        return response
    return flask.redirect(redirect_url)


@app.route("/songs/<int:song_id>/download", methods=["GET"])
@secure
def songs_download(song_id: int) -> flask.Response:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    if not song.verified:
        flask.abort(404)
    return flask.send_file(song.filename, as_attachment=True)


@app.route("/songs/<int:song_id>/edit", methods=["GET", "POST"])
@secure
def songs_edit(song_id: int) -> str:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    if flask.request.method == "GET":
        return rainwave_library.components.songs_edit(song)

    kwargs = {
        "album": flask.request.values["album"],
        "artist": flask.request.values["artist"],
        "categories": flask.request.values["categories"],
        "link_text": flask.request.values["link-text"],
        "title": flask.request.values["title"],
        "url": flask.request.values["url"],
    }
    result = rainwave_library.models.mp3.set_tags(song.filename, **kwargs)
    if result:
        edit_result = result
        alert_class = "alert-danger"
    else:
        edit_result = "Song tags updated"
        alert_class = "alert-success"
    # give the scanner some time to catch the file changes and update the database
    time.sleep(1)
    return rainwave_library.components.songs_edit_result(alert_class, edit_result)


@app.route("/songs/<int:song_id>/play", methods=["GET"])
@secure
def songs_play(song_id: int) -> str:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    if not song.verified:
        flask.abort(404)
    return rainwave_library.components.songs_play(song)


@app.route("/songs/<int:song_id>/remove", methods=["GET", "POST"])
@secure
def songs_remove(song_id: int) -> werkzeug.Response | str:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    song_filename = pathlib.Path(song.filename)
    new_loc = rainwave_library.models.rainwave.calculate_removed_location(
        song_filename,
        app.config["LIBRARY_ROOT"],
    )

    if flask.request.method == "GET":
        return rainwave_library.components.songs_remove(song, str(new_loc))

    reason = flask.request.values.get("reason")
    if new_loc.exists():
        flask.flash(f"Cannot proceed, there is already a file at {new_loc}")
        return flask.redirect(flask.url_for("songs_detail", song_id=song_id))

    new_loc.parent.mkdir(parents=True, exist_ok=True)
    song_filename.rename(new_loc)
    note_text = textwrap.dedent(f"""\
        Song ID: {song_id}
        Original location: {song_filename}
        Removed: {dt.datetime.now(tz=dt.UTC)}
        Removed by: {flask.g.discord_username} ({flask.g.discord_id})
        Removal reason: {reason}
        """)
    note_loc = new_loc.with_suffix(".txt")
    note_loc.write_text(note_text)
    return flask.redirect(flask.url_for("index"))


@app.route("/songs/<int:song_id>/stream", methods=["GET"])
@secure
def stream_song(song_id: int) -> flask.Response:
    db = app.config["RAINWAVE_DATABASE"]
    song = rainwave_library.models.rainwave.get_song(db, song_id)
    if not song.verified:
        flask.abort(404)
    return flask.send_file(song.filename)


@app.route("/songs/rows", methods=["POST"])
@secure
def songs_rows() -> str:
    db = app.config["RAINWAVE_DATABASE"]
    q = flask.request.values.get("q")
    page = int(flask.request.values.get("page", 1))
    sort_col = flask.request.values.get("sort-col", "song_id")
    sort_dir = flask.request.values.get("sort-dir", "asc")
    input_channels = flask.request.values.getlist("channels")
    valid_channels = [int(c) for c in input_channels if c.isdigit() and 0 < int(c) < 7]
    app.logger.debug(f"{valid_channels=}")
    if not valid_channels:
        valid_channels = None
    include_unrated = "include-unrated" in flask.request.values
    verified = flask.request.values.get("verification", "verified") != "unverified"
    songs_ = rainwave_library.models.rainwave.get_songs(
        db,
        q,
        page,
        sort_col,
        sort_dir,
        valid_channels,
        include_unrated,
        verified,
    )
    return rainwave_library.components.songs_rows(songs_, page)


@app.route("/songs.xlsx", methods=["POST"])
@secure
def songs_xlsx() -> flask.Response:
    db = app.config["RAINWAVE_DATABASE"]
    query = flask.request.values.get("q")
    page = 0
    sort_col = flask.request.values["sort-col"]
    sort_dir = flask.request.values["sort-dir"]
    input_channels = flask.request.values.getlist("channels")
    channels = [
        int(c) for c in input_channels if c.isdigit() and 0 < int(c) < 7
    ] or None
    include_unrated = "include-unrated" in flask.request.values
    verified = flask.request.values.get("verification", "verified") != "unverified"
    data = rainwave_library.models.rainwave.get_songs(
        db,
        query,
        page,
        sort_col,
        sort_dir,
        channels,
        include_unrated,
        verified,
    )
    headers = [
        "song_id",
        "channels",
        "album_name",
        "song_title",
        "song_artist_tag",
        "song_added_on",
        "song_filename",
        "song_groups",
        "song_length",
        "song_rating",
        "song_rating_count",
        "song_url",
        "song_link_text",
    ]
    col_widths = [len(h) for h in headers]
    output = io.BytesIO()
    workbook_options = {
        "default_date_format": "yyyy-mm-dd HH:mm:ss",
        "in_memory": True,
        "remove_timezone": True,
        "strings_to_formulas": False,
    }
    workbook = xlsxwriter.Workbook(output, workbook_options)
    rating_format = workbook.add_format({"num_format": "0.00"})
    worksheet = workbook.add_worksheet()
    for i, row in enumerate(data, start=1):
        for j, col_name in enumerate(headers):
            if col_name == "channels":
                col_data = ", ".join(
                    [
                        rainwave_library.models.rainwave.channels[c]
                        for c in row.channel_ids
                    ]
                )
                col_widths[j] = max(col_widths[j], len(col_data))
                worksheet.write(i, j, col_data)
            elif col_name == "song_groups":
                col_data = ", ".join(row.groups)
                col_widths[j] = max(col_widths[j], len(col_data))
                worksheet.write(i, j, col_data)
            elif col_name == "song_id":
                col_data = str(row.id)
                col_widths[j] = max(10, col_widths[j], len(col_data))
                worksheet.write(i, j, col_data)
            elif col_name == "song_length":
                col_data = rainwave_library.models.rainwave.length_display(len(row))
                col_widths[j] = max(14, col_widths[j], len(col_data))
                worksheet.write(i, j, col_data)
            elif col_name == "song_rating":
                col_data = row.rating
                col_widths[j] = max(13, col_widths[j], len(str(col_data)))
                worksheet.write(i, j, col_data, rating_format)
            else:
                col_data = row.data.get(col_name)
                col_widths[j] = max(col_widths[j], len(str(col_data)))
                worksheet.write(i, j, col_data)
    for i, width in enumerate(col_widths):
        worksheet.set_column(i, i, width)
    table_options = {"name": "songs", "columns": [{"header": h} for h in headers]}
    worksheet.add_table(0, 0, len(data), len(headers) - 1, table_options)
    workbook.close()
    response = flask.make_response(output.getvalue())
    cd = 'attachment; filename="rainwave-songs.xlsx"'
    ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response.headers.update({"Content-Disposition": cd, "Content-Type": ct})
    return response


def main(port: int) -> None:
    waitress.serve(app, port=port, ident=None)
