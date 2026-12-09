"""Search results point out songs the library already has."""

from unittest.mock import MagicMock

from pikaraoke.lib.song_manager import SongManager
from pikaraoke.routes.search import _with_library_copies


def test_results_carry_the_library_copy(tmp_path):
    song = tmp_path / "Goo Goo Dolls - Iris.mp4"
    song.write_text("fake")
    k = MagicMock()
    k.song_manager = SongManager(str(tmp_path), db=MagicMock(), get_title_tidy=lambda: False)
    k.song_manager.songs.add_if_valid(str(song))

    results = _with_library_copies(
        k,
        [
            ["Iris - Goo Goo Dolls (Karaoke)", "https://y/1", "aaaaaaaaaaa", "KaraFun", "3:40"],
            ["Toto - Africa", "https://y/2", "bbbbbbbbbbb", "", ""],
        ],
    )

    assert results[0]["library_path"] == str(song)
    assert results[0]["library_name"] == "Goo Goo Dolls - Iris"
    assert results[0]["same_video"] is False
    assert results[0]["channel"] == "KaraFun"
    assert results[1]["library_path"] is None
    assert results[1]["title"] == "Toto - Africa"
