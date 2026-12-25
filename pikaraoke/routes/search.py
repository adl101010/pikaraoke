"""YouTube search and download routes."""

from __future__ import annotations

import json
import logging
import os
import subprocess

import flask_babel
from flask import current_app, jsonify, render_template, request, url_for
from flask_smorest import Blueprint
from marshmallow import Schema, fields

from pikaraoke.lib.current_app import (
    get_client_ip,
    get_device_id,
    get_karaoke_instance,
    get_site_name,
    is_admin,
)
from pikaraoke.lib.song_search import find_library_songs, rank_youtube_results
from pikaraoke.lib.youtube_dl import (
    get_search_results,
    get_stream_url,
    get_youtube_id_from_url,
)
from pikaraoke.routes.queue import place_in_line

_ = flask_babel.gettext

search_bp = Blueprint("search", __name__)

POPULAR_SONG_COUNT = 15


class AutocompleteQuery(Schema):
    q = fields.String(required=True, metadata={"description": "Search query for autocomplete"})


class YoutubeSearchQuery(Schema):
    q = fields.String(required=True, metadata={"description": "Song or artist to search for"})
    non_karaoke = fields.Boolean(
        load_default=False,
        metadata={"description": "Whether to include versions that aren't karaoke"},
    )


class PreviewQuery(Schema):
    url = fields.String(required=True, metadata={"description": "YouTube video URL to preview"})


class DownloadBody(Schema):
    song_url = fields.String(required=True, metadata={"description": "YouTube URL to download"})
    song_added_by = fields.String(
        required=True, metadata={"description": "Name of the user requesting the download"}
    )
    song_title = fields.String(
        required=True, metadata={"description": "Display title for the song"}
    )
    queue = fields.Boolean(
        load_default=False, metadata={"description": "Whether to queue the song after download"}
    )
    for_guest = fields.Boolean(
        load_default=False,
        metadata={"description": "Whether an admin is adding this on behalf of someone else"},
    )


@search_bp.route("/search", methods=["GET"])
def search():
    """The "Add a song" page. Its results are fetched as the guest types."""
    k = get_karaoke_instance()
    return render_template(
        "search.html",
        site_title=get_site_name(),
        title="Search",
        admin=is_admin(),
        popular_songs=_popular_songs(k),
        search_string=request.args.get("search_string", ""),
    )


def _popular_songs(k) -> list[dict]:
    """The most-sung songs still in the library, for guests who'd rather not type."""
    # Asked for more than are shown, since a played song may since be deleted.
    top = k.db.get_top_songs(POPULAR_SONG_COUNT * 2)
    paths = [song["file_path"] for song in top if song["file_path"] in k.song_manager.songs]
    return [_library_entry(k, path) for path in paths[:POPULAR_SONG_COUNT]]


def _library_entry(k, path: str) -> dict:
    return {"path": path, "fileName": k.song_manager.display_name_from_path(path)}


@search_bp.route("/search/youtube")
@search_bp.arguments(YoutubeSearchQuery, location="query")
def search_youtube(query):
    """YouTube matches, best first, apart from those the library already has."""
    k = get_karaoke_instance()
    q = query["q"].strip()
    try:
        found = get_search_results(q if query["non_karaoke"] else f"{q} karaoke")
    except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
        logging.error(f"YouTube search failed: {e}")
        return jsonify({"error": "YouTube search failed"}), 502

    channels = k.preferences.get_or_default("preferred_karaoke_channels")
    results = _with_library_copies(k, rank_youtube_results(q, found, channels))
    library_paths = dict.fromkeys(r["library_path"] for r in results if r["library_path"])
    return jsonify(
        {
            "library": [_library_entry(k, path) for path in library_paths],
            "results": [r for r in results if not r["same_video"]],
        }
    )


def _with_library_copies(k, search_results: list[list[str]]) -> list[dict]:
    """Search results, each with the library's copy of that song if it has one.

    Guests search YouTube rather than the library, so they often download a
    different upload of a song that's already there. Pointing out the copy we
    have lets them queue it instead.
    """
    copies = k.song_manager.find_library_copies(
        [(video_id, title) for title, _url, video_id, _channel, _duration in search_results]
    )
    results = []
    for (title, url, video_id, channel, duration), copy in zip(search_results, copies):
        result = {
            "title": title,
            "url": url,
            "id": video_id,
            "channel": channel,
            "duration": duration,
            "library_path": None,
            "same_video": False,
        }
        if copy:
            path, same_video = copy
            result["library_path"] = path
            result["library_name"] = k.song_manager.display_name_from_path(path)
            result["same_video"] = same_video
        results.append(result)
    return results


@search_bp.route("/autocomplete")
@search_bp.arguments(AutocompleteQuery, location="query")
def autocomplete(query):
    """Search available songs for autocomplete."""
    k = get_karaoke_instance()
    songs, is_guess = find_library_songs(query["q"], list(k.song_manager.songs))
    result = [{**_library_entry(k, song), "is_guess": is_guess} for song in songs]
    response = current_app.response_class(response=json.dumps(result), mimetype="application/json")
    return response


@search_bp.route("/preview")
@search_bp.arguments(PreviewQuery, location="query")
def preview(query):
    """Get a direct stream URL for previewing a YouTube video."""
    stream_url = get_stream_url(query["url"])
    if stream_url is None:
        return jsonify({"error": "Could not fetch stream URL"}), 500
    return jsonify({"stream_url": stream_url})


@search_bp.route("/download", methods=["POST"])
@search_bp.arguments(DownloadBody, location="json")
def download(form):
    """Download a video from YouTube."""
    k = get_karaoke_instance()
    song = form["song_url"]
    user = form["song_added_by"]
    title = form["song_title"]
    queue = form["queue"]
    for_guest = form["for_guest"] and is_admin()

    existing = _library_copy_of(k, song)
    if existing is not None:
        return _use_existing_copy(k, existing, user, queue, for_guest)

    # Queue the download (processed serially by the download worker)
    k.download_manager.queue_download(
        song,
        queue,
        user,
        title,
        ip_address=get_client_ip(),
        device_id=get_device_id(),
        for_guest=for_guest,
    )

    return jsonify({"status": "ok"})


def _library_copy_of(k, song_url: str) -> str | None:
    """The path of an already-downloaded copy of this video, if we have one.

    Guests search YouTube rather than the library, so the same popular song
    gets requested over and over. Downloading it again costs the guest a wait
    for a file we already have, and leaves a near-duplicate behind.
    """
    video_id = get_youtube_id_from_url(song_url)
    if not video_id:
        return None
    existing = k.db.get_song_by_youtube_id(video_id)
    # A row can outlive its file if it was deleted outside the app. Falling
    # through to a real download beats queueing a song that can't play.
    if existing and os.path.isfile(existing):
        return existing
    # Another server sharing the song folder may have saved it since this
    # one's last library scan.
    on_disk = k.song_manager.songs.find_by_id(k.download_path, video_id)
    if on_disk:
        k.song_manager.register_download(on_disk)
    return on_disk


def _use_existing_copy(k, song_path: str, user: str, queue: bool, for_guest: bool):
    """Queue (or just report) a song the library already holds."""
    title = k.song_manager.display_name_from_path(song_path, True)
    if not queue:
        k.events.emit(
            "notification",
            # MSG: Shown when a guest downloads a song the library already has.
            _("Already in the library: %s") % title,
            "info",
        )
        return jsonify({"status": "already_downloaded", "queued": False})

    # enqueue() raises its own notification, including when it refuses --
    # a full queue or a song already waiting both need saying out loud.
    added, message = k.queue_manager.enqueue(
        song_path, user, device_id="" if for_guest else get_device_id()
    )
    response = {"status": "already_downloaded", "queued": bool(added), "success": [added, message]}
    if not added:
        k.events.emit("notification", message, "danger")
    else:
        response["place"] = place_in_line(k, song_path)
        if for_guest:
            response["singer"] = user
    return jsonify(response)
