"""Tests for the "Add a song" page's YouTube search, and the host adding for others."""

import json
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from pikaraoke.lib.youtube_dl import YoutubeSearchError
from pikaraoke.routes.queue import queue_bp
from pikaraoke.routes.search import _popular_songs, search_bp

SONG = "/songs/ABBA - Dancing Queen---aB3_x9-Zq1K.mp4"


@pytest.fixture
def client():
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(search_bp)
    app.register_blueprint(queue_bp)
    app.extensions["babel"] = MagicMock()
    return app.test_client()


@pytest.fixture
def k():
    karaoke = MagicMock()
    karaoke.queue_manager.queue = []
    karaoke.queue_manager.enqueue.return_value = [True, "Added"]
    karaoke.get_now_playing.return_value = {"now_playing": None}
    karaoke.song_manager.display_name_from_path.return_value = "ABBA - Dancing Queen"
    karaoke.preferences.get_or_default.return_value = "Sing King"
    with (
        patch("pikaraoke.routes.search.get_karaoke_instance", return_value=karaoke),
        patch("pikaraoke.routes.queue.get_karaoke_instance", return_value=karaoke),
        patch("pikaraoke.routes.queue.is_action_blocked", return_value=False),
        patch("pikaraoke.routes.queue.broadcast_event"),
        patch("pikaraoke.routes.queue._", side_effect=lambda x: x),
        patch("pikaraoke.routes.queue.get_device_id", return_value="phone-1"),
        patch("pikaraoke.routes.search.get_device_id", return_value="phone-1"),
    ):
        yield karaoke


class TestYoutubeSearch:
    @patch("pikaraoke.routes.search.get_search_results")
    def test_moves_library_songs_out_of_the_youtube_list(self, get_results, client, k):
        get_results.return_value = [
            ["Dancing Queen", "https://y/1", "aB3_x9-Zq1K", "KaraFun", "3:50"],
            ["Dancing Queen (Karaoke)", "https://y/2", "bbbbbbbbbbb", "Sing King", "3:52"],
        ]
        k.song_manager.find_library_copies.return_value = [(SONG, False), (SONG, True)]

        body = client.get("/search/youtube?q=dancing queen").get_json()

        get_results.assert_called_once_with("dancing queen karaoke")
        assert body["library"] == [{"path": SONG, "fileName": "ABBA - Dancing Queen"}]
        # The other upload stays on offer; the exact same video doesn't.
        assert len(body["results"]) == 1

    @patch("pikaraoke.routes.search.get_search_results", return_value=[])
    def test_can_include_versions_that_are_not_karaoke(self, get_results, client, k):
        k.song_manager.find_library_copies.return_value = []
        client.get("/search/youtube?q=creep&non_karaoke=true")
        get_results.assert_called_once_with("creep")

    @patch("pikaraoke.routes.search.get_search_results")
    def test_says_so_when_youtube_fails(self, get_results, client, k):
        get_results.side_effect = YoutubeSearchError("blocked")
        assert client.get("/search/youtube?q=creep").status_code == 502


def test_popular_songs_skips_deleted_files(k):
    k.db.get_top_songs.return_value = [{"file_path": "/songs/gone.mp4"}, {"file_path": SONG}]
    k.song_manager.songs = [SONG]
    assert _popular_songs(k) == [{"path": SONG, "fileName": "ABBA - Dancing Queen"}]


class TestAddingForSomeoneElse:
    def _enqueue(self, client):
        return json.loads(
            client.post(
                "/enqueue",
                data={"song_to_add": SONG, "song_added_by": "Grandma", "for_guest": "true"},
            ).data
        )

    def _download(self, client):
        return client.post(
            "/download",
            json={
                "song_url": "https://www.youtube.com/watch?v=aB3_x9-Zq1K",
                "song_added_by": "Grandma",
                "song_title": "Dancing Queen",
                "queue": True,
                "for_guest": True,
            },
        )

    @patch("pikaraoke.routes.queue.is_admin", return_value=True)
    def test_the_hosts_phone_does_not_own_the_song(self, _admin, client, k):
        reply = self._enqueue(client)

        k.queue_manager.enqueue.assert_called_once_with(SONG, "Grandma", device_id="")
        assert reply["singer"] == "Grandma"
        # The host's phone mustn't be renamed after the guest.
        k.db.record_device.assert_not_called()

    @patch("pikaraoke.routes.queue.is_admin", return_value=False)
    def test_guests_cannot_use_it_to_dodge_their_limit(self, _admin, client, k):
        reply = self._enqueue(client)

        k.queue_manager.enqueue.assert_called_once_with(SONG, "Grandma", device_id="phone-1")
        assert "singer" not in reply

    @pytest.mark.parametrize("admin", [True, False])
    def test_downloads_follow_the_same_rule(self, client, k, admin):
        with (
            patch("pikaraoke.routes.search.is_admin", return_value=admin),
            patch("pikaraoke.routes.search._library_copy_of", return_value=None),
        ):
            self._download(client)
        assert k.download_manager.queue_download.call_args.kwargs["for_guest"] is admin


class TestMyDownloads:
    def _mine(self, client, k, **download):
        k.download_manager.downloads_for.return_value = [{"song_path": SONG, **download}]
        return json.loads(client.get("/queue/downloads/mine").data)

    def test_asks_only_for_this_device(self, client, k):
        self._mine(client, k, state="waiting")
        k.download_manager.downloads_for.assert_called_once_with("phone-1")

    def test_a_queued_song_says_where_it_is_in_line(self, client, k):
        k.queue_manager.queue = [{"file": "/songs/x.mp4", "duration": 60}, {"file": SONG}]
        k.queue_manager.is_song_in_queue.return_value = True
        (download,) = self._mine(client, k, state="queued")
        assert download["place"]["songs_ahead"] == 1
        assert "song_path" not in download

    def test_a_song_that_left_the_queue_is_dropped(self, client, k):
        k.queue_manager.is_song_in_queue.return_value = False
        assert self._mine(client, k, state="queued", just_finished=False) == []

    @pytest.mark.parametrize("playing,on_stage", [(SONG, True), (None, False)])
    def test_a_song_going_straight_on_stage_is_still_reported(self, client, k, playing, on_stage):
        """With an empty queue it's popped at once; the guest still needs telling."""
        k.queue_manager.is_song_in_queue.return_value = False
        k.playback_controller.now_playing_filename = playing
        (download,) = self._mine(client, k, state="queued", just_finished=True)
        assert download["on_stage"] is on_stage
