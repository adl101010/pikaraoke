"""Download queue manager for serialized video downloads."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import uuid
from queue import Queue

from gevent import Greenlet, spawn

from pikaraoke.lib.audit_log import AuditLog
from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.preference_manager import PreferenceManager
from pikaraoke.lib.queue_manager import QueueManager
from pikaraoke.lib.song_manager import SongManager
from pikaraoke.lib.youtube_dl import (
    build_ytdl_download_command,
    get_youtube_id_from_url,
)

MAX_DOWNLOAD_RETRIES = 2
# YouTube's rate limiter is the failure this exists for, and it doesn't clear in
# a couple of seconds. Waits 15s then 30s, in the background worker, so a guest
# waits at most ~45s longer before being told the song isn't coming.
RETRY_BACKOFF_SECONDS = 15

# The song folder can be shared by several servers, so a download in progress
# leaves a lock file there naming its video; another server asked for the same
# video waits for it and uses its file. The holder refreshes the lock as yt-dlp
# reports progress, so one that goes this long untouched belongs to a server
# that died mid-download -- it shouldn't hold that song back forever.
DOWNLOAD_LOCK_STALE_SECONDS = 180
DOWNLOAD_LOCK_POLL_SECONDS = 2

# Kept on a pending download for the worker, but never shown to guests.
_PRIVATE_REQUEST_FIELDS = ("ip_address", "device_id", "tracked")

JUST_FINISHED_SECONDS = 30
# How long whoever asked can still see how a finished download turned out.
FINISHED_DOWNLOAD_SECONDS = 600

# Failures worth trying again: YouTube hands out 403s and 429s when it doesn't
# like the traffic pattern (a party queueing songs in bursts will provoke them),
# and those usually clear on their own. A missing or private video won't, so
# retrying it just delays telling the guest it isn't coming.
_TRANSIENT_ERROR_PATTERNS = re.compile(
    r"HTTP Error (403|429|5\d\d)"
    r"|\b(?:read|connection) timed out"
    r"|connection reset"
    r"|temporary failure"
    r"|unable to download (?:webpage|video data)"
    r"|giving up after",
    re.IGNORECASE,
)


def _is_transient_failure(output: str) -> bool:
    """Whether a failed download looks worth retrying."""
    return bool(_TRANSIENT_ERROR_PATTERNS.search(output or ""))


class DownloadManager:
    """Manages a queue of video downloads, processing them serially.

    This prevents rate limiting from download sources and reduces CPU load
    by ensuring only one download runs at a time.

    Attributes:
        download_queue: Queue holding pending download requests.
    """

    def __init__(
        self,
        events: EventSystem,
        preferences: PreferenceManager,
        song_manager: SongManager,
        queue_manager: QueueManager,
        download_path: str,
        youtubedl_proxy: str | None = None,
        additional_ytdl_args: str | None = None,
        audit_log: AuditLog | None = None,
    ) -> None:
        """Initialize the download manager.

        Args:
            events: Event system for notifications and broadcasts.
            preferences: Configuration manager for persistent settings.
            song_manager: Manager for song library operations.
            queue_manager: Manager for playback queue.
            download_path: Directory where downloads are saved.
            youtubedl_proxy: Optional proxy URL for yt-dlp.
            additional_ytdl_args: Optional additional arguments for yt-dlp.
            audit_log: Optional audit log to record completed downloads to.
        """
        self._events = events
        self._preferences = preferences
        self._song_manager = song_manager
        self._queue_manager = queue_manager
        self._download_path = download_path
        self._youtubedl_proxy = youtubedl_proxy
        self._additional_ytdl_args = additional_ytdl_args
        self._audit_log = audit_log
        self.download_queue: Queue = Queue()
        self.pending_downloads: list[dict] = []  # Shadow queue for visibility
        self.download_errors: list[dict] = []  # Track failed downloads
        self.active_download: dict | None = None
        self._worker: Greenlet | None = None
        self._is_downloading: bool = False  # Track if a download is currently in progress
        self._download_lock: str | None = None  # Lock file of the download in progress
        # Every recent request, so the phone that asked can follow it to the end.
        self._tracked_downloads: list[dict] = []
        self._current: dict | None = None  # The tracked request being downloaded

    def start(self) -> None:
        """Start the download worker greenlet.

        Runs as a greenlet on the main gevent hub rather than a raw OS thread:
        a separate thread touching monkey-patched primitives (Queue, subprocess)
        spins up a second hub, which races the main hub at WSGIServer startup and
        can deadlock (observed hanging PiKaraoke launch on macOS).
        """
        self._worker = spawn(self._process_queue)
        logging.debug("Download queue worker started")

    def get_downloads_status(self) -> dict:
        """Get the status of active and pending downloads.

        Returns:
            Dict containing 'active' download info and list of 'pending' downloads.
        """
        return {
            "active": self.active_download,
            # Pending requests carry who asked: their IP is private, and their
            # device ID is what authorizes "Skip mine". Any guest can poll this.
            "pending": [
                {k: v for k, v in request.items() if k not in _PRIVATE_REQUEST_FIELDS}
                for request in self.pending_downloads
            ],
            "errors": self.download_errors,
        }

    def downloads_for(self, device_id: str) -> list[dict]:
        """Recent downloads this device asked for, oldest first.

        "just_finished" covers the moments a song takes to get from the queue
        onto the stage, when it's in neither.

        Each has a "state": waiting, downloading, queued (it's in the queue),
        saved (downloaded only), refused (downloaded, but the queue wouldn't
        take it, see "message") or failed.
        """
        oldest = time.time() - FINISHED_DOWNLOAD_SECONDS
        self._tracked_downloads = [
            d for d in self._tracked_downloads if not d["finished_at"] or d["finished_at"] > oldest
        ]
        if not device_id:
            return []
        return [
            {
                **{k: v for k, v in d.items() if k not in ("requested_by", "finished_at")},
                "progress": (
                    self.active_download["progress"]
                    if d is self._current and self.active_download
                    else 0
                ),
                "just_finished": bool(d["finished_at"])
                and time.time() - d["finished_at"] < JUST_FINISHED_SECONDS,
            }
            for d in self._tracked_downloads
            if d["requested_by"] == device_id
        ]

    def _settle(self, state: str, song_path: str | None = None, message: str = "") -> None:
        """Record how the current download turned out, for whoever asked for it."""
        if self._current:
            self._current.update(
                state=state, song_path=song_path, message=message, finished_at=time.time()
            )

    def remove_error(self, error_id: str) -> bool:
        """Remove an error from the list by ID.

        Args:
            error_id: The ID of the error to remove.

        Returns:
            True if removed, False if not found.
        """
        initial_len = len(self.download_errors)
        self.download_errors = [e for e in self.download_errors if e["id"] != error_id]
        return len(self.download_errors) < initial_len

    def queue_download(
        self,
        video_url: str,
        enqueue: bool = False,
        user: str = "Pikaraoke",
        title: str | None = None,
        ip_address: str = "",
        device_id: str = "",
        for_guest: bool = False,
    ) -> None:
        """Queue a video for download.

        Downloads are processed serially to prevent rate limiting and CPU overload.

        Args:
            video_url: YouTube video URL.
            enqueue: Whether to add to playback queue after download.
            user: Username to attribute the download to.
            title: Display title (defaults to URL if not provided).
            ip_address: Requesting client's IP, for the audit log. Captured here
                (not in the worker) since the worker runs outside a request context.
            device_id: Requesting device, so a song queued once it downloads
                belongs to whoever asked for it -- for "Skip mine", the
                per-device queue limit and the your-turn card. Captured here
                for the same reason as ip_address.
            for_guest: Whether the host is adding this for someone else. The
                song then isn't tied to the host's device, which still gets to
                follow the download.
        """
        from flask_babel import _

        # Strip playlist parameter to avoid downloading entire playlists
        if "&list=" in video_url:
            video_url = video_url.split("&list=")[0]

        displayed_title = title if title else video_url

        # Check how many items are ahead (in queue + currently downloading)
        pending_count = self.download_queue.qsize() + (1 if self._is_downloading else 0)

        if pending_count > 0:
            # MSG: Message shown when download is added to queue (not first in line)
            self._events.emit(
                "notification",
                _("Download queued (#%d): %s") % (pending_count + 1, displayed_title),
            )
        else:
            # MSG: Message shown when download is added and will start immediately
            self._events.emit("notification", _("Download starting: %s") % displayed_title)

        # If queue was just started (was not downloading before), emit event
        if not self._is_downloading and self.download_queue.empty():
            self._events.emit("download_started")

        tracked = {
            "id": str(uuid.uuid4()),
            "title": displayed_title,
            "singer": user if for_guest else None,
            "enqueue": enqueue,
            "state": "waiting",
            "message": "",
            "song_path": None,
            "requested_by": device_id,
            "finished_at": None,
        }
        self._tracked_downloads.append(tracked)

        download_data = {
            "video_url": video_url,
            "enqueue": enqueue,
            "user": user,
            "title": title,
            "display_title": displayed_title,
            "ip_address": ip_address,
            "device_id": "" if for_guest else device_id,
            "tracked": tracked,
        }

        # Add to the download queue and shadow list
        self.download_queue.put(download_data)
        self.pending_downloads.append(download_data)

    def _process_queue(self) -> None:
        """Worker thread that processes downloads from the queue serially.

        Runs indefinitely, blocking on queue.get() until items are available.
        Each download is processed completely before the next one starts.
        """
        while True:
            download_request = self.download_queue.get()

            # Remove from shadow queue
            # Note: Since this is a single worker thread and append happens on main thread,
            # we simply pop the first item as it corresponds to FIFO queue.
            # In a multi-worker scenario, this would need a lock.
            if self.pending_downloads:
                self.pending_downloads.pop(0)

            self._is_downloading = True
            self._current = download_request["tracked"]
            self._current["state"] = "downloading"

            # Initialize active download state
            self.active_download = {
                "title": download_request.get("display_title", download_request["video_url"]),
                "url": download_request["video_url"],
                "user": download_request["user"],
                "progress": 0.0,
                "status": "starting",
                "eta": "--:--",
                "speed": "---",
            }

            try:
                self._execute_download(
                    download_request["video_url"],
                    download_request["enqueue"],
                    download_request["user"],
                    download_request["title"],
                    download_request.get("ip_address", ""),
                    download_request.get("device_id", ""),
                )
            except Exception as e:
                logging.error(f"Error processing download: {e}")
            finally:
                if not self._current["finished_at"]:
                    self._settle("failed")
                self._current = None
                self._is_downloading = False
                self.active_download = None
                self.download_queue.task_done()

                # Check if we are done with all downloads
                if self.download_queue.empty():
                    self._events.emit("download_stopped")

    def _execute_download(
        self,
        video_url: str,
        enqueue: bool,
        user: str,
        title: str | None,
        ip_address: str = "",
        device_id: str = "",
    ) -> int:
        """Execute a video download.

        Args:
            video_url: YouTube video URL.
            enqueue: Whether to add to queue after download.
            user: Username to attribute the download to.
            title: Display title (defaults to URL if not provided).
            ip_address: Requesting client's IP, for the audit log.
            device_id: Requesting device, which owns the song if it's queued.

        Returns:
            Return code from the download process (0 = success).
        """
        displayed_title = title if title else video_url

        video_id = get_youtube_id_from_url(video_url)
        self._download_lock = self._claim_download(video_id) if video_id else None
        try:
            # Another server sharing the folder may have fetched it while this
            # request waited -- or a second guest here asked for the same song.
            if video_id and self._song_manager.songs.find_by_id(self._download_path, video_id):
                logging.info(f"Already downloaded, using the existing file: {displayed_title}")
                return self._finish_download(
                    0, "", video_url, enqueue, user, displayed_title, ip_address, device_id
                )
            return self._download(video_url, enqueue, user, displayed_title, ip_address, device_id)
        finally:
            self._release_download()

    def _download(
        self,
        video_url: str,
        enqueue: bool,
        user: str,
        displayed_title: str,
        ip_address: str,
        device_id: str,
    ) -> int:
        """Run yt-dlp for a video, retrying transient failures, and record the outcome."""
        from flask_babel import _

        # MSG: Message shown when download actually starts (after waiting in queue)
        self._events.emit("notification", _("Downloading video: %s") % displayed_title)

        cmd = build_ytdl_download_command(
            video_url,
            self._download_path,
            self._preferences.get_or_default("high_quality"),
            self._youtubedl_proxy,
            self._additional_ytdl_args,
        )
        logging.debug("yt-dlp command: " + " ".join(cmd))

        rc, output = self._run_download(cmd, video_url)

        for attempt in range(1, MAX_DOWNLOAD_RETRIES + 1):
            if rc == 0 or not _is_transient_failure(output):
                break
            delay = RETRY_BACKOFF_SECONDS * attempt
            logging.warning(
                f"Download failed with a transient error, retrying in {delay}s "
                f"(attempt {attempt} of {MAX_DOWNLOAD_RETRIES}): {displayed_title}"
            )
            if self.active_download:
                self.active_download["status"] = "retrying"
            time.sleep(delay)
            rc, output = self._run_download(cmd, video_url)

        return self._finish_download(
            rc, output, video_url, enqueue, user, displayed_title, ip_address, device_id
        )

    def _claim_download(self, video_id: str) -> str | None:
        """Take the lock on downloading this video, waiting while another server holds it.

        Returns the lock file's path, or None if the folder won't take one --
        then the download goes ahead unguarded, as it did before locks existed.
        """
        lock_path = os.path.join(self._download_path, f".pikaraoke-downloading-{video_id}")
        waiting = False
        while True:
            try:
                os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return lock_path
            except FileExistsError:
                pass
            except OSError as e:
                logging.warning(f"Couldn't create download lock {lock_path}: {e}")
                return None
            try:
                age = time.time() - os.path.getmtime(lock_path)
            except FileNotFoundError:
                continue  # Released between the two calls: try again now.
            if age > DOWNLOAD_LOCK_STALE_SECONDS:
                logging.warning(f"Taking over an abandoned download lock: {lock_path}")
                try:
                    os.remove(lock_path)
                except FileNotFoundError:
                    pass  # Someone else took it over first; the next try finds theirs.
                continue
            if not waiting:
                waiting = True
                logging.info(f"Another server is downloading {video_id}, waiting for it")
                if self.active_download:
                    self.active_download["status"] = "waiting"
            time.sleep(DOWNLOAD_LOCK_POLL_SECONDS)

    def _refresh_download_lock(self) -> None:
        """Show other servers this download is still alive."""
        if not self._download_lock:
            return
        try:
            os.utime(self._download_lock)
        except OSError as e:
            logging.warning(f"Couldn't refresh download lock {self._download_lock}: {e}")

    def _release_download(self) -> None:
        if not self._download_lock:
            return
        try:
            os.remove(self._download_lock)
        except FileNotFoundError:
            logging.warning(f"Download lock was already gone: {self._download_lock}")
        self._download_lock = None

    def _run_download(self, cmd: list[str], video_url: str) -> tuple[int | None, str]:
        """Run yt-dlp once, streaming progress into active_download."""
        # Use Popen to capture output in real-time
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,  # Line buffered
            universal_newlines=True,
        )

        output_buffer = []

        # Regex to parse progress from yt-dlp stdout
        # Example: [download]   0.0% of    4.62MiB at  396.66KiB/s ETA 00:12
        progress_regex = re.compile(
            r"\[download\]\s+(\d+\.?\d*)%\s+of\s+.*?\s+at\s+([^\s]+)\s+ETA\s+([^\s]+)"
        )

        while True:
            line = process.stdout.readline()
            if not line and process.poll() is not None:
                break
            if line:
                output_buffer.append(line)
                self._refresh_download_lock()
                match = progress_regex.search(line)
                if match and self.active_download:
                    percent = float(match.group(1))
                    speed = match.group(2)
                    eta = match.group(3)

                    self.active_download["progress"] = percent
                    self.active_download["status"] = "downloading"
                    self.active_download["speed"] = speed
                    self.active_download["eta"] = eta
                # Log only non-progress lines to avoid spamming logs, or log everything at debug
                # logging.debug(line.strip())

        return process.poll(), "".join(output_buffer)

    def _finish_download(
        self,
        rc: int | None,
        output: str,
        video_url: str,
        enqueue: bool,
        user: str,
        displayed_title: str,
        ip_address: str,
        device_id: str = "",
    ) -> int:
        """Record the outcome of a download that has run out of retries."""
        from flask_babel import _

        video_id = get_youtube_id_from_url(video_url)

        if rc != 0:
            # MSG: Message shown after the download process is completed but the song is not found
            self._events.emit(
                "notification", _("Error downloading song: ") + displayed_title, "danger"
            )
            logging.error(f"yt-dlp stderr: {output}")
            self._settle("failed")
            self.download_errors.append(
                {
                    "id": str(uuid.uuid4()),
                    "title": displayed_title,
                    "url": video_url,
                    "user": user,
                    "error": output or "Unknown error",
                }
            )
        else:
            if self.active_download:
                self.active_download["progress"] = 100
                self.active_download["status"] = "complete"

            if self._audit_log:
                self._audit_log.record(
                    user, _("Downloaded song"), displayed_title, ip_address, device_id
                )

            if not enqueue:
                # MSG: Message shown after the download is completed but not queued
                self._events.emit("notification", _("Downloaded: %s") % displayed_title, "success")

            # After download, find the file path by ID
            song_path = None
            if video_id:
                logging.debug(f"Searching for downloaded file by ID: {video_id}")
                song_path = self._song_manager.songs.find_by_id(self._download_path, video_id)
            else:
                logging.warning("No video ID available to find downloaded song")

            if song_path:
                self._events.emit("song_downloaded", song_path)
            else:
                logging.warning(
                    f"Could not find downloaded song in {self._download_path} matching ID: {video_id}"
                )

            if not enqueue:
                self._settle("saved", song_path)
            else:
                if song_path:
                    added, message = self._queue_manager.enqueue(
                        song_path, user, log_action=False, device_id=device_id
                    )
                    if added:
                        self._settle("queued", song_path)
                        # MSG: Message shown after the download is completed and queued
                        self._events.emit(
                            "notification",
                            _("Downloaded and queued: %s") % displayed_title,
                            "success",
                        )
                    else:
                        self._settle("refused", song_path, message)
                        self._events.emit("notification", message, "danger")
                else:
                    self._settle("failed")
                    # MSG: Message shown after the download is completed but the adding to queue fails
                    self._events.emit(
                        "notification", _("Error queueing song: ") + displayed_title, "danger"
                    )

        return rc
