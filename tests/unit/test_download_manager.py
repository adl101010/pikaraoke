"""Unit tests for download_manager module."""

import time
from unittest.mock import MagicMock, patch

import pytest

from pikaraoke.lib.download_manager import (
    MAX_DOWNLOAD_RETRIES,
    DownloadManager,
    _is_transient_failure,
)
from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.preference_manager import PreferenceManager


@pytest.fixture
def events():
    """Create a real EventSystem instance for testing."""
    return EventSystem()


@pytest.fixture
def preferences():
    """Create a real PreferenceManager instance for testing."""
    return PreferenceManager()


@pytest.fixture
def song_manager():
    """Create a mock SongManager."""
    mock = MagicMock()
    mock.songs = MagicMock()
    # Nothing on disk yet, so a download goes ahead.
    mock.songs.find_by_id.return_value = None
    return mock


@pytest.fixture
def queue_manager():
    """Create a mock QueueManager that accepts every song."""
    mock = MagicMock()
    mock.enqueue.return_value = [True, "Added"]
    return mock


@pytest.fixture
def download_manager(events, preferences, song_manager, queue_manager):
    """Create a DownloadManager with real Events/Prefs and mocked managers."""
    return DownloadManager(
        events=events,
        preferences=preferences,
        song_manager=song_manager,
        queue_manager=queue_manager,
        download_path="/songs",
        youtubedl_proxy=None,
        additional_ytdl_args=None,
    )


class TestDownloadManagerInit:
    """Tests for DownloadManager initialization."""

    def test_init_creates_queue(self, download_manager):
        """Test that init creates an empty queue."""
        assert download_manager.download_queue.empty()
        assert download_manager._is_downloading is False
        assert download_manager._worker is None

    def test_start_creates_worker_greenlet(self, download_manager):
        """Test that start spawns a live worker greenlet."""
        download_manager.start()

        assert download_manager._worker is not None
        assert not download_manager._worker.dead

        # Reap the idle worker so it can't block the suite on the (unpatched) queue
        download_manager._worker.kill()


class TestDownloadManagerQueueDownload:
    """Tests for DownloadManager.queue_download method."""

    @patch("flask_babel._", side_effect=lambda x: x)
    def test_queue_download_first_item(self, mock_gettext, download_manager, events):
        """Test queueing first download shows 'starting' message and emits event."""
        notifications = []
        events.on("notification", lambda msg, *args: notifications.append(msg))

        download_events = []
        events.on("download_started", lambda: download_events.append("started"))

        download_manager.queue_download("https://youtube.com/watch?v=test", user="TestUser")

        assert download_manager.download_queue.qsize() == 1
        assert len(notifications) == 1
        assert "Download starting" in notifications[0]
        assert len(download_events) == 1

    @patch("flask_babel._", side_effect=lambda x: x)
    def test_queue_download_with_pending(self, mock_gettext, download_manager, events):
        """Test queueing when items are pending shows queue position."""
        notifications = []
        events.on("notification", lambda msg, *args: notifications.append(msg))

        download_manager._is_downloading = True  # Simulate active download

        download_manager.queue_download("https://youtube.com/watch?v=test", user="TestUser")

        assert len(notifications) == 1
        assert "Download queued" in notifications[0]

    @patch("flask_babel._", side_effect=lambda x: x)
    def test_queue_download_with_title(self, mock_gettext, download_manager, events):
        """Test queueing with custom title uses title in message."""
        notifications = []
        events.on("notification", lambda msg, *args: notifications.append(msg))

        download_manager.queue_download(
            "https://youtube.com/watch?v=test",
            title="My Custom Title",
            user="TestUser",
        )

        assert len(notifications) == 1
        assert "My Custom Title" in notifications[0]

    @patch("flask_babel._", side_effect=lambda x: x)
    def test_queue_download_stores_request_data(self, mock_gettext, download_manager):
        """Test that queue stores all request data."""
        download_manager.queue_download(
            "https://youtube.com/watch?v=test123",
            enqueue=True,
            user="TestUser",
            title="Test Song",
        )

        item = download_manager.download_queue.get_nowait()
        assert item["video_url"] == "https://youtube.com/watch?v=test123"
        assert item["enqueue"] is True
        assert item["user"] == "TestUser"
        assert item["title"] == "Test Song"

    @patch("flask_babel._", side_effect=lambda x: x)
    def test_queue_download_strips_playlist_param(self, mock_gettext, download_manager):
        """Test that playlist parameter is stripped from URL."""
        download_manager.queue_download(
            "https://youtube.com/watch?v=test123&list=PLxxx",
            user="TestUser",
        )

        item = download_manager.download_queue.get_nowait()
        assert item["video_url"] == "https://youtube.com/watch?v=test123"


class TestDownloadManagerExecuteDownload:
    """Tests for DownloadManager._execute_download method."""

    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_execute_download_success(
        self, mock_build_cmd, mock_popen, mock_gettext, download_manager, song_manager, events
    ):
        """Test successful download execution."""
        notifications = []
        events.on("notification", lambda msg, *args: notifications.append(msg))

        mock_build_cmd.return_value = ["yt-dlp", "-o", "/songs/", "url"]

        # Mock Popen process
        mock_process = MagicMock()
        mock_process.stdout.readline.side_effect = ["Starting download...", ""]
        mock_process.poll.return_value = 0
        mock_popen.return_value = mock_process

        # Not on disk before the download, there after it
        song_manager.songs.find_by_id.side_effect = [None, "/songs/Artist - Song---dQw4w9WgXcQ.mp4"]

        rc = download_manager._execute_download(
            "https://youtube.com/watch?v=dQw4w9WgXcQ", False, "User", "Title"
        )

        assert rc == 0
        song_manager.songs.find_by_id.assert_called_with("/songs", "dQw4w9WgXcQ")
        mock_popen.assert_called_once()
        # add_if_valid is no longer called directly; a "song_downloaded" event is emitted instead
        assert any("Downloaded" in n for n in notifications)

    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_execute_download_with_enqueue(
        self,
        mock_build_cmd,
        mock_popen,
        mock_gettext,
        download_manager,
        song_manager,
        queue_manager,
    ):
        """Test download with enqueue adds to queue."""
        mock_build_cmd.return_value = ["yt-dlp", "url"]

        # Mock Popen process
        mock_process = MagicMock()
        mock_process.stdout.readline.side_effect = ["Starting download...", ""]
        mock_process.poll.return_value = 0
        mock_popen.return_value = mock_process

        song_manager.songs.find_by_id.side_effect = [None, "/songs/Song---dQw4w9WgXcQ.mp4"]
        song_manager.songs.add_if_valid.return_value = True

        download_manager._execute_download(
            "https://youtube.com/watch?v=dQw4w9WgXcQ",
            True,
            "TestUser",
            "Title",
            device_id="phone-a",
        )

        # Queued as the requesting device's song, not as nobody's.
        queue_manager.enqueue.assert_called_once_with(
            "/songs/Song---dQw4w9WgXcQ.mp4", "TestUser", log_action=False, device_id="phone-a"
        )

    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.run")
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.youtube_dl.build_ytdl_download_command")
    def test_execute_download_failure(
        self, mock_build_cmd, mock_popen, mock_run, mock_gettext, download_manager, events
    ):
        """Test download failure is handled without retry."""
        notifications = []
        events.on("notification", lambda msg, cat="info": notifications.append((msg, cat)))

        mock_build_cmd.return_value = ["yt-dlp", "url"]

        # First call (Popen) fails
        mock_process = MagicMock()
        mock_process.stdout.readline.return_value = ""
        mock_process.poll.return_value = 1
        mock_popen.return_value = mock_process

        rc = download_manager._execute_download("url", False, "User", "Title")

        assert rc == 1
        # Should have "Error downloading" message with danger category
        assert any("Error downloading" in msg and cat == "danger" for msg, cat in notifications)

        # Should populate download_errors
        assert len(download_manager.download_errors) == 1
        assert download_manager.download_errors[0]["title"] == "Title"
        assert "error" in download_manager.download_errors[0]

    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_execute_download_enqueue_without_path(
        self, mock_build_cmd, mock_popen, mock_gettext, download_manager, song_manager, events
    ):
        """Test enqueue fails gracefully when path can't be parsed."""
        notifications = []
        events.on("notification", lambda msg, cat="info": notifications.append((msg, cat)))

        mock_build_cmd.return_value = ["yt-dlp", "url"]

        # Mock Popen process
        mock_process = MagicMock()
        mock_process.stdout.readline.side_effect = ["No parseable path in output", ""]
        mock_process.poll.return_value = 0
        mock_popen.return_value = mock_process

        # Mock find_by_id to return None (file not found)
        song_manager.songs.find_by_id.return_value = None

        download_manager._execute_download("https://youtube.com/watch?v=abc", True, "User", "Title")

        # Should log error about queueing
        assert any("Error queueing" in msg and cat == "danger" for msg, cat in notifications)


class TestDownloadManagerAuditLog:
    """Successful downloads should be recorded to the audit log; failures shouldn't."""

    @pytest.fixture
    def audit_log(self):
        return MagicMock()

    @pytest.fixture
    def download_manager_with_audit(
        self, events, preferences, song_manager, queue_manager, audit_log
    ):
        return DownloadManager(
            events=events,
            preferences=preferences,
            song_manager=song_manager,
            queue_manager=queue_manager,
            download_path="/songs",
            youtubedl_proxy=None,
            additional_ytdl_args=None,
            audit_log=audit_log,
        )

    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_successful_download_is_logged(
        self,
        mock_build_cmd,
        mock_popen,
        mock_gettext,
        download_manager_with_audit,
        song_manager,
        audit_log,
    ):
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        mock_process = MagicMock()
        mock_process.stdout.readline.side_effect = [""]
        mock_process.poll.return_value = 0
        mock_popen.return_value = mock_process
        song_manager.songs.find_by_id.side_effect = [None, "/songs/Artist - Song---dQw4w9WgXcQ.mp4"]

        download_manager_with_audit._execute_download(
            "https://youtube.com/watch?v=dQw4w9WgXcQ", False, "Grace", "Title", "10.0.0.7"
        )

        audit_log.record.assert_called_once_with(
            "Grace", "Downloaded song", "Title", "10.0.0.7", ""
        )

    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_failed_download_is_not_logged(
        self, mock_build_cmd, mock_popen, mock_gettext, download_manager_with_audit, audit_log
    ):
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        mock_process = MagicMock()
        mock_process.stdout.readline.return_value = ""
        mock_process.poll.return_value = 1
        mock_popen.return_value = mock_process

        download_manager_with_audit._execute_download("url", False, "Grace", "Title")

        audit_log.record.assert_not_called()


class TestDownloadManagerStatus:
    """Tests for DownloadManager.get_downloads_status method."""

    def test_get_downloads_status_empty(self, download_manager):
        """Test status with no downloads."""
        status = download_manager.get_downloads_status()

        assert status["active"] is None
        assert status["pending"] == []

    def test_get_downloads_status_pending(self, download_manager):
        """Test status with pending downloads."""
        download_manager.queue_download("http://example.com/1", title="Song 1")
        download_manager.queue_download("http://example.com/2", title="Song 2")

        status = download_manager.get_downloads_status()

        assert status["active"] is None
        assert len(status["pending"]) == 2
        assert status["pending"][0]["title"] == "Song 1"
        assert status["pending"][1]["title"] == "Song 2"

    def test_get_downloads_status_never_shows_who_asked(self, download_manager):
        """Any guest can poll this: a device ID would let them skip as that guest."""
        download_manager.queue_download(
            "http://example.com/1", title="Song 1", ip_address="10.0.0.7", device_id="phone-a"
        )

        pending = download_manager.get_downloads_status()["pending"][0]

        assert pending["title"] == "Song 1"
        assert "device_id" not in pending
        assert "ip_address" not in pending
        # ...while the worker still has them.
        assert download_manager.pending_downloads[0]["device_id"] == "phone-a"

    def test_the_worker_hands_the_device_to_the_download(self, download_manager):
        """The request is captured in one greenlet and run in another; nothing may drop it."""

        class StopWorker(BaseException):
            pass

        download_manager.queue_download(
            "https://youtube.com/watch?v=abc", enqueue=True, user="Liv", device_id="phone-a"
        )
        request = download_manager.download_queue.get_nowait()
        download_manager.download_queue.get = MagicMock(side_effect=[request, StopWorker()])
        download_manager._execute_download = MagicMock(return_value=0)

        with pytest.raises(StopWorker):
            download_manager._process_queue()

        assert download_manager._execute_download.call_args.args[-1] == "phone-a"

    def test_get_downloads_status_active(self, download_manager):
        """Test status with active download."""
        # Simulate active download
        download_manager.active_download = {
            "title": "Active Song",
            "progress": 50.0,
            "status": "downloading",
        }

        status = download_manager.get_downloads_status()

        assert status["active"]["title"] == "Active Song"
        assert status["active"]["progress"] == 50.0

    def test_get_downloads_status_errors(self, download_manager):
        """Test status with download errors."""
        download_manager.download_errors = [
            {
                "id": "1234",
                "title": "Failed Song",
                "url": "http://example.com/fail",
                "user": "User",
                "error": "Error message",
            }
        ]

        status = download_manager.get_downloads_status()

        assert len(status["errors"]) == 1
        assert status["errors"][0]["title"] == "Failed Song"

    def test_remove_error(self, download_manager):
        """Test removing an error by ID."""
        download_manager.download_errors = [
            {"id": "1234", "title": "Failed Song", "error": "Error"}
        ]

        # Test remove invalid ID
        result = download_manager.remove_error("9999")
        assert result is False
        assert len(download_manager.download_errors) == 1

        # Test remove valid ID
        result = download_manager.remove_error("1234")
        assert result is True
        assert len(download_manager.download_errors) == 0


class TestDownloadManagerSpecialCharacters:
    """Tests for handling special characters in downloaded filenames.

    These tests prevent regressions where special characters in song titles
    (common in non-English songs) break the enqueue functionality.
    See commit f399b57 for the original fix.
    """

    @pytest.mark.parametrize(
        "video_id,file_path",
        [
            ("abc12345678", "/songs/Babymetal - ギミチョコ---abc12345678.mp4"),
            ("xyz98765432", "/songs/BTS - 봄날---xyz98765432.mp4"),
            ("def456789ab", "/songs/Tom & Jerry - What's Up---def456789ab.mp4"),
        ],
        ids=["japanese", "korean", "special_chars"],
    )
    @patch("flask_babel._", side_effect=lambda x: x)
    @patch("subprocess.Popen")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_execute_download_special_characters_enqueue(
        self,
        mock_build_cmd,
        mock_popen,
        mock_gettext,
        video_id,
        file_path,
        download_manager,
        song_manager,
        queue_manager,
    ):
        """Test enqueue works with special characters in filename."""
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        mock_process = MagicMock()
        mock_process.stdout.readline.side_effect = ["Done", ""]
        mock_process.poll.return_value = 0
        mock_popen.return_value = mock_process

        song_manager.songs.find_by_id.side_effect = [None, file_path]
        song_manager.songs.add_if_valid.return_value = True

        download_manager._execute_download(
            f"https://youtube.com/watch?v={video_id}",
            enqueue=True,
            user="TestUser",
            title="Test",
        )

        queue_manager.enqueue.assert_called_once_with(
            file_path, "TestUser", log_action=False, device_id=""
        )


class TestTransientFailureDetection:
    """403/429/5xx from YouTube usually clear; a private video never will."""

    @pytest.mark.parametrize(
        "output",
        [
            "ERROR: unable to download video data: HTTP Error 403: Forbidden",
            "ERROR: HTTP Error 429: Too Many Requests",
            "ERROR: HTTP Error 503: Service Unavailable",
            "ERROR: Unable to download webpage: The read operation timed out",
            "ERROR: [youtube] Connection reset by peer",
            "ERROR: Giving up after 3 fragment retries",
        ],
    )
    def test_retryable_failures(self, output):
        assert _is_transient_failure(output) is True

    @pytest.mark.parametrize(
        "output",
        [
            "ERROR: Video unavailable. This video is private",
            "ERROR: Sign in to confirm your age",
            "ERROR: HTTP Error 404: Not Found",
            "ERROR: Unsupported URL: https://example.com/nope",
            "",
        ],
    )
    def test_permanent_failures_are_not_retried(self, output):
        assert _is_transient_failure(output) is False

    def test_handles_none_output(self):
        assert _is_transient_failure(None) is False


class TestDownloadRetry:
    @pytest.fixture
    def manager(self, events, preferences, song_manager, queue_manager):
        return DownloadManager(
            events=events,
            preferences=preferences,
            song_manager=song_manager,
            queue_manager=queue_manager,
            download_path="/songs",
        )

    @patch("pikaraoke.lib.download_manager.time.sleep")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_transient_failure_is_retried_then_succeeds(self, mock_build_cmd, mock_sleep, manager):
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        manager._run_download = MagicMock(
            side_effect=[(1, "HTTP Error 403: Forbidden"), (0, "done")]
        )
        manager._finish_download = MagicMock(return_value=0)

        manager._execute_download("https://youtu.be/abc", False, "Alex", "Song")

        assert manager._run_download.call_count == 2
        # The successful attempt's result is what gets recorded.
        assert manager._finish_download.call_args.args[0] == 0

    @patch("pikaraoke.lib.download_manager.time.sleep")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_retries_are_bounded(self, mock_build_cmd, mock_sleep, manager):
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        manager._run_download = MagicMock(return_value=(1, "HTTP Error 403: Forbidden"))
        manager._finish_download = MagicMock(return_value=1)

        manager._execute_download("https://youtu.be/abc", False, "Alex", "Song")

        assert manager._run_download.call_count == 1 + MAX_DOWNLOAD_RETRIES

    @patch("pikaraoke.lib.download_manager.time.sleep")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_permanent_failure_is_not_retried(self, mock_build_cmd, mock_sleep, manager):
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        manager._run_download = MagicMock(return_value=(1, "ERROR: This video is private"))
        manager._finish_download = MagicMock(return_value=1)

        manager._execute_download("https://youtu.be/abc", False, "Alex", "Song")

        manager._run_download.assert_called_once()

    @patch("pikaraoke.lib.download_manager.time.sleep")
    @patch("pikaraoke.lib.download_manager.build_ytdl_download_command")
    def test_success_first_time_never_sleeps(self, mock_build_cmd, mock_sleep, manager):
        mock_build_cmd.return_value = ["yt-dlp", "url"]
        manager._run_download = MagicMock(return_value=(0, "ok"))
        manager._finish_download = MagicMock(return_value=0)

        manager._execute_download("https://youtu.be/abc", False, "Alex", "Song")

        manager._run_download.assert_called_once()
        mock_sleep.assert_not_called()


class TestFollowingADownload:
    """The phone that asked for a song can see how it turned out."""

    URL = "https://youtube.com/watch?v=dQw4w9WgXcQ"
    PATH = "/songs/Song---dQw4w9WgXcQ.mp4"

    def _work_off(self, manager):
        """Run the worker over what's queued, then stop it."""

        class StopWorker(BaseException):
            pass

        requests = [manager.download_queue.get_nowait() for _ in manager.pending_downloads]
        manager.download_queue.get = MagicMock(side_effect=[*requests, StopWorker()])
        with (
            patch("flask_babel._", side_effect=lambda x: x),
            patch.object(manager, "_claim_download", return_value=None),
            pytest.raises(StopWorker),
        ):
            manager._process_queue()

    def _request(self, manager, **kwargs):
        with patch("flask_babel._", side_effect=lambda x: x):
            manager.queue_download(
                self.URL, **{"enqueue": True, "user": "Liv", "device_id": "phone-a", **kwargs}
            )

    def test_only_the_phone_that_asked_sees_it(self, download_manager):
        self._request(download_manager)
        (mine,) = download_manager.downloads_for("phone-a")
        assert mine["state"] == "waiting"
        assert "requested_by" not in mine
        assert download_manager.downloads_for("phone-b") == []
        assert download_manager.downloads_for("") == []

    def test_ends_up_queued(self, download_manager, song_manager):
        song_manager.songs.find_by_id.return_value = self.PATH
        self._request(download_manager)
        self._work_off(download_manager)
        (mine,) = download_manager.downloads_for("phone-a")
        assert (mine["state"], mine["song_path"]) == ("queued", self.PATH)

    def test_says_when_the_queue_would_not_take_it(
        self, download_manager, song_manager, queue_manager, events
    ):
        said = []
        events.on("notification", lambda message, *_args: said.append(message))
        song_manager.songs.find_by_id.return_value = self.PATH
        queue_manager.enqueue.return_value = [False, "You reached the limit"]
        self._request(download_manager)
        self._work_off(download_manager)
        (mine,) = download_manager.downloads_for("phone-a")
        assert (mine["state"], mine["message"]) == ("refused", "You reached the limit")
        assert not any("queued:" in message for message in said)

    def test_a_crash_counts_as_failed(self, download_manager):
        self._request(download_manager)
        download_manager._execute_download = MagicMock(side_effect=OSError("disk full"))
        self._work_off(download_manager)
        assert download_manager.downloads_for("phone-a")[0]["state"] == "failed"

    def test_a_song_added_for_someone_else(self, download_manager, song_manager, queue_manager):
        """The host follows the download, but the song isn't the host's own."""
        song_manager.songs.find_by_id.return_value = self.PATH
        self._request(download_manager, user="Grandma", for_guest=True)
        self._work_off(download_manager)
        assert queue_manager.enqueue.call_args.kwargs["device_id"] == ""
        assert download_manager.downloads_for("phone-a")[0]["singer"] == "Grandma"

    def test_old_outcomes_are_forgotten(self, download_manager, song_manager):
        song_manager.songs.find_by_id.return_value = self.PATH
        self._request(download_manager)
        self._work_off(download_manager)
        with patch("pikaraoke.lib.download_manager.time.time", return_value=time.time() + 3600):
            assert download_manager.downloads_for("phone-a") == []
