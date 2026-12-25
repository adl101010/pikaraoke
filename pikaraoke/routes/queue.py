"""Song queue management routes."""

from __future__ import annotations

import json
from urllib.parse import unquote

import flask_babel
from flask import flash, redirect, render_template, request, url_for
from flask_smorest import Blueprint
from marshmallow import Schema, fields

from pikaraoke.lib.current_app import (
    broadcast_event,
    get_client_ip,
    get_device_id,
    get_karaoke_instance,
    get_site_name,
    is_action_blocked,
    is_admin,
)

_ = flask_babel.gettext

queue_bp = Blueprint("queue", __name__)


class ReorderForm(Schema):
    old_index = fields.Integer(
        required=True, metadata={"description": "Current index of the item to move"}
    )
    new_index = fields.Integer(
        required=True, metadata={"description": "Target index to move the item to"}
    )


class EnqueueQuery(Schema):
    song = fields.String(required=True, metadata={"description": "Path to the song file"})
    user = fields.String(
        load_default="", metadata={"description": "Name of the user adding the song"}
    )


class EnqueueForm(Schema):
    song_to_add = fields.String(required=True, metadata={"description": "Path to the song file"})
    song_added_by = fields.String(
        load_default="", metadata={"description": "Name of the user adding the song"}
    )
    for_guest = fields.Boolean(
        load_default=False,
        metadata={"description": "Whether an admin is adding this on behalf of someone else"},
    )


class QueueEditQuery(Schema):
    action = fields.String(required=True, metadata={"description": "Queue edit action to perform"})
    song = fields.String(
        metadata={"description": "Path to the song file (required unless action is 'clear')"}
    )


@queue_bp.route("/queue")
def queue():
    """Queue management page."""
    k = get_karaoke_instance()
    site_name = get_site_name()
    return render_template(
        "queue.html",
        queue=k.queue_manager.public_queue,
        site_title=site_name,
        title="Queue",
        admin=is_admin(),
    )


@queue_bp.route("/get_queue")
def get_queue():
    """Get the current song queue, with this device's own songs marked."""
    k = get_karaoke_instance()
    return json.dumps(k.queue_manager.public_queue_for(get_device_id()))


@queue_bp.route("/queue/addrandom/<int:amount>", methods=["GET"])
def add_random(amount):
    """Add random songs to the queue."""
    if not is_admin():
        flash(_("You don't have permission to add random songs"), "is-danger")
        return redirect(url_for("queue.queue"))
    k = get_karaoke_instance()
    rc = k.queue_manager.queue_add_random(amount)
    if rc:
        # MSG: Message shown after adding random tracks
        flash(_("Added %s random tracks") % amount, "is-success")
    else:
        # MSG: Message shown after running out songs to add during random track addition
        flash(_("Ran out of songs!"), "is-warning")
    broadcast_event("queue_update")
    return redirect(url_for("queue.queue"))


@queue_bp.route("/queue/reorder", methods=["POST"])
@queue_bp.arguments(ReorderForm, location="form")
def reorder(form):
    """Handle drag-and-drop reordering of the queue."""
    if not is_admin():
        return json.dumps({"success": False, "error": "Unauthorized"}), 403

    k = get_karaoke_instance()
    try:
        success = k.queue_manager.reorder(form["old_index"], form["new_index"])
        return json.dumps({"success": success})
    except (ValueError, IndexError):
        pass

    return json.dumps({"success": False})


@queue_bp.route("/queue/edit", methods=["GET"])
@queue_bp.arguments(QueueEditQuery, location="query")
def queue_edit(query):
    """Edit queue items (admin only, except that guests may remove their own songs)."""
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    k = get_karaoke_instance()
    admin = is_admin()
    song = unquote(query.get("song", ""))
    # Keyed on the device that queued it, like skipping: a matching name grants nothing.
    own_removal = query["action"] == "delete" and k.queue_manager.is_queued_by(
        song, get_device_id()
    )

    if not admin and not own_removal:
        if is_ajax:
            return json.dumps({"success": False, "error": "Unauthorized"}), 403
        # MSG: Message shown when non-admin tries to edit queue
        flash(_("Unauthorized"), "is-danger")
        return redirect(url_for("queue.queue"))

    action = query["action"]
    success = False
    message = ""

    if action == "clear":
        k.queue_manager.queue_clear()
        message = _("Cleared the queue!")
        if not is_ajax:
            # MSG: Message shown after clearing the queue
            flash(message, "is-warning")
        broadcast_event("skip", "clear queue")
        success = True
    else:
        song_title = k.song_manager.display_name_from_path(song)
        singer = next((i.get("user", "") for i in k.queue_manager.queue if i["file"] == song), "")

        # MSG labels for each action
        success_labels = {
            "top": _("Moved to top of queue"),
            "bottom": _("Moved to bottom of queue"),
            "up": _("Moved up in queue"),
            "down": _("Moved down in queue"),
            "delete": _("Deleted from queue"),
        }
        error_labels = {
            "top": _("Error moving to top of queue"),
            "bottom": _("Error moving to bottom of queue"),
            "up": _("Error moving up in queue"),
            "down": _("Error moving down in queue"),
            "delete": _("Error deleting from queue"),
        }

        if action == "top":
            success = k.queue_manager.move_to_top(song)
        elif action == "bottom":
            success = k.queue_manager.move_to_bottom(song)
        else:
            success = k.queue_manager.queue_edit(song, action)

        if success and not admin:
            k.audit_log.record(
                singer,
                # MSG: Audit log entry when a guest removes a song they queued.
                _("Removed own song"),
                song_title,
                get_client_ip(),
                get_device_id(),
            )

        if action in success_labels:
            message = (
                (success_labels[action] if success else error_labels[action]) + ": " + song_title
            )

        if message and not is_ajax:
            flash(message, "is-success" if success else "is-danger")

    # Note: No need to manually emit events here - all QueueManager methods
    # (queue_clear, queue_edit, reorder) already emit queue_update and now_playing_update events

    if is_ajax:
        return json.dumps({"success": success, "message": message})
    return redirect(url_for("queue.queue"))


def _do_enqueue(song: str, user: str, for_guest: bool = False) -> str:
    k = get_karaoke_instance()
    song_title = k.song_manager.display_name_from_path(song)
    if is_action_blocked(k, user):
        # Deliberately generic -- avoids revealing the anti-bot mechanism to
        # whatever's on the other end of the request.
        return json.dumps(
            {"song": song_title, "success": [False, _("Song could not be added to the queue")]}
        )
    device_id = get_device_id()
    # A song the host adds for someone else isn't the host's own: left without a
    # device, it counts toward that singer's limit and turn, by name.
    for_guest = for_guest and is_admin()
    rc = k.queue_manager.enqueue(song, user, device_id="" if for_guest else device_id)
    broadcast_event("queue_update")
    response: dict = {"song": song_title, "success": rc}
    if rc[0]:
        if for_guest:
            response["singer"] = user
        else:
            k.db.record_device(device_id, user)
        k.audit_log.record(user, _("Queued song"), song_title, get_client_ip(), device_id)
        response["place"] = place_in_line(k, song)
    return json.dumps(response)


def place_in_line(k, song: str) -> dict:
    """How many songs come before a just-queued one, and roughly how long they take.

    Lets a new guest know when they're up the moment they queue. The fair queue
    can slot a song in mid-queue, so its position is looked up, not assumed to
    be last. Counts what's left of the song on now; a song whose length isn't
    known adds nothing and marks the wait as a minimum, like the queue total.
    """
    queue = k.queue_manager.queue
    index = next((i for i, item in enumerate(queue) if item["file"] == song), len(queue))
    lengths = [item.get("duration") for item in queue[:index]]
    now = k.get_now_playing()
    if now.get("now_playing"):
        # No position yet means the player hasn't reported in: it's at the start.
        duration, position = now.get("now_playing_duration"), now.get("now_playing_position") or 0
        lengths.append(max(0, duration - position) if duration else None)
    known = [length for length in lengths if isinstance(length, (int, float))]
    return {
        "songs_ahead": len(lengths),
        "wait_seconds": round(sum(known)),
        "wait_is_minimum": len(known) < len(lengths),
    }


@queue_bp.route("/enqueue", methods=["GET"])
@queue_bp.arguments(EnqueueQuery, location="query")
def enqueue(query):
    """Add a song to the queue (used by the file browser)."""
    return _do_enqueue(query["song"], query["user"])


@queue_bp.route("/enqueue", methods=["POST"])
@queue_bp.arguments(EnqueueForm, location="form")
def enqueue_form(form):
    """Add a song to the queue (used by the search page)."""
    return _do_enqueue(form["song_to_add"], form["song_added_by"], form["for_guest"])


@queue_bp.route("/queue/downloads")
def get_current_downloads():
    """Get the status of current and pending downloads."""
    k = get_karaoke_instance()
    return json.dumps(k.download_manager.get_downloads_status())


@queue_bp.route("/queue/downloads/mine")
def get_my_downloads():
    """Downloads this device asked for, and where the finished ones are in line."""
    k = get_karaoke_instance()
    downloads = []
    for download in k.download_manager.downloads_for(get_device_id()):
        song = download.pop("song_path")
        if download["state"] == "queued":
            if k.queue_manager.is_song_in_queue(song):
                download["place"] = place_in_line(k, song)
            elif download["just_finished"]:
                # With nothing ahead of it, it goes straight on.
                download["on_stage"] = song == k.playback_controller.now_playing_filename
            else:
                continue  # Sung already, or taken back out.
        downloads.append(download)
    return json.dumps(downloads)


@queue_bp.route("/queue/downloads/errors/<error_id>", methods=["DELETE"])
def delete_download_error(error_id):
    """Remove a download error from the list."""
    k = get_karaoke_instance()
    if k.download_manager.remove_error(error_id):
        return json.dumps({"success": True})
    return json.dumps({"success": False, "error": "Error not found"}), 404
