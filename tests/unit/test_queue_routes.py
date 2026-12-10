import json
from unittest.mock import MagicMock, patch

import pytest
import werkzeug
from flask import Flask

# Monkeypatch werkzeug.__version__ for Flask compatibility if missing
if not hasattr(werkzeug, "__version__"):
    werkzeug.__version__ = "3.0.0"

from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.preference_manager import PreferenceManager
from pikaraoke.lib.queue_manager import QueueManager
from pikaraoke.routes.queue import queue_bp


@pytest.fixture
def app():
    """Create a Flask app for testing."""
    test_app = Flask(__name__)
    test_app.register_blueprint(queue_bp)
    return test_app


@pytest.fixture
def client(app):
    """Create a test client."""
    return app.test_client()


def _unblocked_karaoke():
    """A MagicMock karaoke instance with the block check passing through."""
    k = MagicMock()
    k.ip_blocklist.is_blocked.return_value = False
    k.queue_manager.queue = []
    k.get_now_playing.return_value = {"now_playing": None}
    return k


class TestEnqueueAuditLogging:
    """Successful enqueues should be recorded to the audit log."""

    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue.broadcast_event")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_successful_enqueue_is_logged(
        self, mock_gettext, mock_broadcast, mock_get_instance, client
    ):
        mock_karaoke = _unblocked_karaoke()
        mock_karaoke.queue_manager.enqueue.return_value = [True, "Song added to the queue"]
        mock_karaoke.song_manager.display_name_from_path.return_value = "Artist - Song"
        mock_get_instance.return_value = mock_karaoke

        client.set_cookie("device_id", "device-frank")

        response = client.get("/enqueue?song=/songs/a.mp4&user=Frank")

        assert response.status_code == 200
        mock_karaoke.audit_log.record.assert_called_once_with(
            "Frank", "Queued song", "Artist - Song", "127.0.0.1", "device-frank"
        )
        mock_karaoke.queue_manager.enqueue.assert_called_once_with(
            "/songs/a.mp4", "Frank", device_id="device-frank"
        )
        mock_karaoke.db.record_device.assert_called_once_with("device-frank", "Frank")

    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue.broadcast_event")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_failed_enqueue_is_not_logged(
        self, mock_gettext, mock_broadcast, mock_get_instance, client
    ):
        mock_karaoke = _unblocked_karaoke()
        mock_karaoke.queue_manager.enqueue.return_value = [False, "Song is already in the queue"]
        mock_karaoke.song_manager.display_name_from_path.return_value = "Artist - Song"
        mock_get_instance.return_value = mock_karaoke

        response = client.get("/enqueue?song=/songs/a.mp4&user=Frank")

        assert response.status_code == 200
        mock_karaoke.audit_log.record.assert_not_called()


class TestEnqueueBlocking:
    """A blocked IP or a request with no user identity silently no-ops."""

    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue.broadcast_event")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_enqueue_without_user_is_not_added(
        self, mock_gettext, mock_broadcast, mock_get_instance, client
    ):
        mock_karaoke = _unblocked_karaoke()
        mock_karaoke.song_manager.display_name_from_path.return_value = "Artist - Song"
        mock_get_instance.return_value = mock_karaoke

        response = client.get("/enqueue?song=/songs/a.mp4&user=")

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["success"][0] is False
        mock_karaoke.queue_manager.enqueue.assert_not_called()
        mock_karaoke.audit_log.record.assert_not_called()
        mock_broadcast.assert_not_called()

    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue.broadcast_event")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_enqueue_from_flagged_ip_is_not_added(
        self, mock_gettext, mock_broadcast, mock_get_instance, client
    ):
        mock_karaoke = MagicMock()
        mock_karaoke.ip_blocklist.is_blocked.return_value = True
        mock_karaoke.song_manager.display_name_from_path.return_value = "Artist - Song"
        mock_get_instance.return_value = mock_karaoke

        response = client.get("/enqueue?song=/songs/a.mp4&user=RealPerson")

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["success"][0] is False
        mock_karaoke.queue_manager.enqueue.assert_not_called()
        mock_karaoke.audit_log.record.assert_not_called()


class TestQueueRoutes:
    """Tests for queue routes."""

    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    def test_get_current_downloads(self, mock_get_instance, client):
        """Test the get_current_downloads route."""
        mock_karaoke = MagicMock()
        mock_get_instance.return_value = mock_karaoke

        # Mock successful status return
        expected_status = {"active": {"title": "Test Song", "progress": 50}, "pending": []}
        mock_karaoke.download_manager.get_downloads_status.return_value = expected_status

        response = client.get("/queue/downloads")

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data == expected_status

    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    def test_delete_download_error(self, mock_get_instance, client):
        """Test the delete_download_error route."""
        mock_karaoke = MagicMock()
        mock_get_instance.return_value = mock_karaoke

        # Test successful deletion
        mock_karaoke.download_manager.remove_error.return_value = True
        response = client.delete("/queue/downloads/errors/123")
        assert response.status_code == 200
        assert json.loads(response.data)["success"] is True

        # Test not found
        mock_karaoke.download_manager.remove_error.return_value = False
        response = client.delete("/queue/downloads/errors/999")
        assert response.status_code == 404
        assert json.loads(response.data)["success"] is False


class TestPlaceInLine:
    """A successful enqueue tells the guest how many songs are ahead and roughly how long."""

    @pytest.fixture
    def karaoke(self, tmp_path):
        durations = {"/songs/a.mp4": 200, "/songs/b.mp4": 100, "/songs/c.mp4": None}
        qm = QueueManager(
            preferences=PreferenceManager(config_file_path=str(tmp_path / "config.ini")),
            events=EventSystem(),
            get_now_playing_user=lambda: None,
            filename_from_path=lambda path, *args: path.split("/")[-1].split(".")[0],
            get_available_songs=lambda: [],
            get_duration=lambda path: durations.get(path, 180),
        )
        k = MagicMock()
        k.ip_blocklist.is_blocked.return_value = False
        k.queue_manager = qm
        k.song_manager.display_name_from_path.return_value = "Artist - Song"
        k.get_now_playing.return_value = {"now_playing": None}
        with (
            patch("pikaraoke.routes.queue.get_karaoke_instance", return_value=k),
            patch("pikaraoke.routes.queue.broadcast_event"),
            patch("pikaraoke.routes.queue._", side_effect=lambda x: x),
            patch("pikaraoke.lib.queue_manager._", side_effect=lambda x: x),
        ):
            yield k

    def _queue(self, client, song, user="Frank"):
        return json.loads(client.get(f"/enqueue?song={song}&user={user}").data)

    def test_first_song_with_nothing_playing_has_nobody_ahead(self, karaoke, client):
        place = self._queue(client, "/songs/a.mp4")["place"]
        assert place == {"songs_ahead": 0, "wait_seconds": 0, "wait_is_minimum": False}

    def test_counts_songs_ahead_and_what_is_left_of_the_current_one(self, karaoke, client):
        karaoke.queue_manager.enqueue("/songs/a.mp4", "Alice")
        karaoke.queue_manager.enqueue("/songs/b.mp4", "Bob")
        karaoke.get_now_playing.return_value = {
            "now_playing": "Song on now",
            "now_playing_duration": 240,
            "now_playing_position": 60,
        }

        place = self._queue(client, "/songs/d.mp4")["place"]

        assert place == {
            "songs_ahead": 3,
            "wait_seconds": 200 + 100 + 180,
            "wait_is_minimum": False,
        }

    def test_song_that_has_not_reported_a_position_counts_in_full(self, karaoke, client):
        karaoke.get_now_playing.return_value = {
            "now_playing": "Song on now",
            "now_playing_duration": 240,
            "now_playing_position": None,
        }

        place = self._queue(client, "/songs/a.mp4")["place"]

        assert place == {"songs_ahead": 1, "wait_seconds": 240, "wait_is_minimum": False}

    def test_unknown_lengths_make_the_wait_a_minimum(self, karaoke, client):
        karaoke.queue_manager.enqueue("/songs/c.mp4", "Alice")

        place = self._queue(client, "/songs/a.mp4")["place"]

        assert place == {"songs_ahead": 1, "wait_seconds": 0, "wait_is_minimum": True}

    def test_fair_queue_position_is_looked_up_not_assumed_last(self, karaoke, client):
        karaoke.queue_manager._preferences.set("enable_fair_queue", True)
        karaoke.queue_manager.enqueue("/songs/a.mp4", "Alice")
        karaoke.queue_manager.enqueue("/songs/b.mp4", "Alice")

        place = self._queue(client, "/songs/d.mp4", user="Bob")["place"]

        assert [item["user"] for item in karaoke.queue_manager.queue] == ["Alice", "Bob", "Alice"]
        assert place["songs_ahead"] == 1

    def test_failed_enqueue_has_no_place(self, karaoke, client):
        self._queue(client, "/songs/a.mp4")
        assert "place" not in self._queue(client, "/songs/a.mp4")


class TestQueueApiContract:
    """Tests that verify the queue API returns expected data structure.

    These tests prevent regressions where API changes break the frontend.
    The queue and home pages depend on these endpoints returning specific fields.
    """

    @pytest.fixture
    def real_queue(self, tmp_path):
        """A real QueueManager behind /get_queue, so these tests check what it really serves."""
        qm = QueueManager(
            preferences=PreferenceManager(config_file_path=str(tmp_path / "config.ini")),
            events=EventSystem(),
            get_now_playing_user=lambda: None,
            filename_from_path=lambda path, *args: path.split("/")[-1].split(".")[0],
            get_available_songs=lambda: [],
            get_duration=lambda path: 200,
        )
        karaoke = MagicMock()
        karaoke.queue_manager = qm
        with patch("pikaraoke.routes.queue.get_karaoke_instance", return_value=karaoke):
            yield qm

    def test_get_queue_returns_required_fields(self, real_queue, client):
        """GET /get_queue must return all fields the frontend expects."""
        real_queue.enqueue("/songs/Artist - Song---abc123.mp4", "TestUser", device_id="phone-a")

        response = client.get("/get_queue")

        assert response.status_code == 200
        data = json.loads(response.data)
        assert isinstance(data, list)
        assert len(data) == 1
        for field in ("user", "file", "title", "semitones", "duration", "mine"):
            assert field in data[0], field

    def test_get_queue_serves_the_public_view_not_the_raw_queue(self, real_queue, client):
        """Guards the device token: /get_queue must never serialize raw queue items."""
        real_queue.enqueue("/songs/a.mp4", "Alice", device_id="secret-token")
        client.set_cookie("device_id", "secret-token")

        response = client.get("/get_queue")

        assert response.status_code == 200
        assert b"secret-token" not in response.data
        assert "device_id" not in json.loads(response.data)[0]

    def test_get_queue_empty_returns_empty_array(self, real_queue, client):
        """GET /get_queue must return empty array when queue is empty."""
        response = client.get("/get_queue")

        assert response.status_code == 200
        assert json.loads(response.data) == []

    def test_get_queue_marks_only_the_asking_devices_songs(self, real_queue, client):
        """The your-turn card finds the guest's own songs from this flag."""
        real_queue.enqueue("/songs/a.mp4", "Alice", device_id="phone-a")
        real_queue.enqueue("/songs/b.mp4", "Bob", device_id="phone-b")
        real_queue.enqueue("/songs/c.mp4", "Alice", device_id="phone-a")
        client.set_cookie("device_id", "phone-a")

        data = json.loads(client.get("/get_queue").data)

        assert [item["mine"] for item in data] == [True, False, True]

    def test_get_queue_goes_by_device_not_by_name(self, real_queue, client):
        """Typing someone else's name doesn't make their songs yours."""
        real_queue.enqueue("/songs/a.mp4", "Alice", device_id="phone-a")
        client.set_cookie("device_id", "phone-impostor")

        data = json.loads(client.get("/get_queue").data)

        assert data[0]["mine"] is False

    def test_get_queue_without_a_device_cookie_claims_nothing(self, real_queue, client):
        """A first-time visitor has no ID yet, and an empty ID must never match."""
        real_queue.enqueue("/songs/a.mp4", "Alice", device_id="")

        data = json.loads(client.get("/get_queue").data)

        assert data[0]["mine"] is False


def _make_queue_item(n: int) -> dict:
    """Create a queue item dict for testing."""
    return {"file": f"/songs/song{n}.mp4", "title": f"Song {n}", "user": f"User{n}", "semitones": 0}


class TestQueueEditSocketUpdates:
    """Tests that queue edit actions call appropriate QueueManager methods.

    These tests prevent regressions where queue changes don't trigger updates.
    QueueManager methods emit events (queue_update, now_playing_update) which
    update the splash screen's "up next" display. See commit 7b3909a for context.
    """

    @pytest.fixture
    def app_with_secret(self):
        """Create a Flask app with secret key for session support."""
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(queue_bp)
        app.extensions["babel"] = MagicMock()
        return app

    @pytest.fixture
    def client_with_session(self, app_with_secret):
        """Create a test client with session support."""
        return app_with_secret.test_client()

    @pytest.fixture
    def queue_env(self, tmp_path):
        """Create a QueueManager with event tracking and mock karaoke instance.

        Returns (queue_manager, mock_karaoke, queue_updates, now_playing_updates).
        """
        events = EventSystem()
        preferences = PreferenceManager(config_file_path=str(tmp_path / "config.ini"))
        qm = QueueManager(
            preferences=preferences,
            events=events,
            get_now_playing_user=lambda: None,
            filename_from_path=lambda path, *args: path.split("/")[-1],
            get_available_songs=lambda: [],
        )

        queue_updates = []
        now_playing_updates = []
        events.on("queue_update", lambda: queue_updates.append(True))
        events.on("now_playing_update", lambda: now_playing_updates.append(True))

        mock_karaoke = MagicMock()
        mock_karaoke.queue_manager = qm
        mock_karaoke.song_manager.display_name_from_path.return_value = "song"

        return qm, mock_karaoke, queue_updates, now_playing_updates

    @pytest.mark.parametrize(
        "action,song_param",
        [
            ("delete", "&song=/songs/song1.mp4"),
            ("up", "&song=/songs/song2.mp4"),
            ("down", "&song=/songs/song1.mp4"),
            ("clear", ""),
        ],
    )
    @patch("pikaraoke.routes.queue.is_admin", return_value=True)
    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue.broadcast_event")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_queue_edit_emits_events(
        self,
        mock_gettext,
        mock_broadcast,
        mock_get_instance,
        mock_is_admin,
        client_with_session,
        action,
        song_param,
        queue_env,
    ):
        """Queue edit actions emit queue_update and now_playing_update events."""
        qm, mock_karaoke, queue_updates, now_playing_updates = queue_env
        qm.queue = [_make_queue_item(1), _make_queue_item(2)]
        mock_get_instance.return_value = mock_karaoke

        response = client_with_session.get(f"/queue/edit?action={action}{song_param}")

        assert response.status_code == 302
        assert len(queue_updates) >= 1, "queue_update event should be emitted"
        assert len(now_playing_updates) >= 1, "now_playing_update event should be emitted"

    @pytest.mark.parametrize(
        "action,song_param,expected_new_index",
        [
            ("top", "&song=/songs/song2.mp4", 0),
            ("bottom", "&song=/songs/song1.mp4", 2),
        ],
    )
    @patch("pikaraoke.routes.queue.is_admin", return_value=True)
    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_queue_edit_top_bottom_emits_events(
        self,
        mock_gettext,
        mock_get_instance,
        mock_is_admin,
        client_with_session,
        action,
        song_param,
        expected_new_index,
        queue_env,
    ):
        """Top/Bottom actions use QueueManager.reorder() which emits events."""
        qm, mock_karaoke, queue_updates, now_playing_updates = queue_env
        qm.queue = [_make_queue_item(1), _make_queue_item(2), _make_queue_item(3)]
        mock_get_instance.return_value = mock_karaoke

        response = client_with_session.get(f"/queue/edit?action={action}{song_param}")

        assert response.status_code == 302
        assert qm.queue[expected_new_index]["file"] in song_param.split("=")[1]
        assert len(queue_updates) == 1, "queue_update event should be emitted once"
        assert len(now_playing_updates) == 1, "now_playing_update event should be emitted once"

    @pytest.mark.parametrize(
        "device,action,allowed",
        [
            ("device-1", "delete", True),
            ("device-2", "delete", False),
            ("", "delete", False),
            ("device-1", "top", False),
        ],
    )
    @patch("pikaraoke.routes.queue.is_admin", return_value=False)
    @patch("pikaraoke.routes.queue.get_device_id")
    @patch("pikaraoke.routes.queue.get_client_ip", return_value="1.2.3.4")
    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    @patch("pikaraoke.routes.queue._", side_effect=lambda x: x)
    def test_guest_can_only_remove_own_song(
        self,
        mock_gettext,
        mock_get_instance,
        mock_ip,
        mock_device,
        mock_is_admin,
        client_with_session,
        queue_env,
        device,
        action,
        allowed,
    ):
        """A guest may remove a song their device queued, and do nothing else."""
        qm, mock_karaoke, _updates, _np = queue_env
        qm.queue = [
            {**_make_queue_item(1), "device_id": "device-1"},
            {**_make_queue_item(2), "device_id": "device-2"},
        ]
        mock_get_instance.return_value = mock_karaoke
        mock_device.return_value = device

        response = client_with_session.get(
            f"/queue/edit?action={action}&song=/songs/song1.mp4",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

        files = [item["file"] for item in qm.queue]
        if allowed:
            assert response.status_code == 200
            assert files == ["/songs/song2.mp4"]
            mock_karaoke.audit_log.record.assert_called_once()
            assert mock_karaoke.audit_log.record.call_args.args[0] == "User1"
        else:
            assert response.status_code == 403
            assert files == ["/songs/song1.mp4", "/songs/song2.mp4"]
            mock_karaoke.audit_log.record.assert_not_called()

    @patch("pikaraoke.routes.queue.is_admin", return_value=True)
    @patch("pikaraoke.routes.queue.get_karaoke_instance")
    def test_queue_reorder_drag_drop_emits_events(
        self, mock_get_instance, mock_is_admin, client_with_session, queue_env
    ):
        """Drag-and-drop reorder uses QueueManager.reorder() which emits events."""
        qm, mock_karaoke, queue_updates, now_playing_updates = queue_env
        qm.queue = [_make_queue_item(n) for n in range(1, 5)]
        mock_get_instance.return_value = mock_karaoke

        response = client_with_session.post(
            "/queue/reorder", data={"old_index": "1", "new_index": "3"}
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["success"] is True
        assert qm.queue[3]["file"] == "/songs/song2.mp4"
        assert len(queue_updates) == 1, "queue_update event should be emitted once"
        assert len(now_playing_updates) == 1, "now_playing_update event should be emitted once"
