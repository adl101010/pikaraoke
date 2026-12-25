"""Tests for matching what guests type, and choosing which upload to suggest."""

import time

import pytest

from pikaraoke.lib.preference_manager import PreferenceManager
from pikaraoke.lib.song_search import find_library_songs, rank_youtube_results

QUEEN = "/songs/ABBA - Dancing Queen---aB3_x9-Zq1K.mp4"
BOHEMIAN = "/songs/Queen - Bohemian Rhapsody---cD5_y8-Wp2L.mp4"
JOURNEY = "/songs/Journey - Don't Stop Believin'---dQw4w9WgXcQ.mp4"
STAND = "/songs/Ben E. King - Stand By Me.mp4"
LIBRARY = [QUEEN, BOHEMIAN, JOURNEY, STAND]


class TestFindLibrarySongs:
    @pytest.mark.parametrize(
        "query,expected",
        [
            ("dancing queen abba", QUEEN),
            ("dancing queen by abba", QUEEN),
            ("dancing queen karaoke", QUEEN),
            ("queen dancing", QUEEN),
            ("stand by me", STAND),
            ("stand by me ben king", STAND),
        ],
    )
    def test_word_order_and_filler_do_not_matter(self, query, expected):
        assert find_library_songs(query, LIBRARY) == ([expected], False)

    @pytest.mark.parametrize(
        "query,expected",
        [
            ("bohemian rapsody", BOHEMIAN),
            ("dont stop beleiving", JOURNEY),
            ("dont stop beleiv", JOURNEY),
            ("dancin quen", QUEEN),
            ("jurney", JOURNEY),
        ],
    )
    def test_misspellings_are_found_and_marked_as_guesses(self, query, expected):
        assert find_library_songs(query, LIBRARY) == ([expected], True)

    def test_a_real_match_is_never_diluted_with_guesses(self):
        songs = ["/songs/Adele - Hello.mp4", "/songs/Geto Boys - Hallo.mp4"]
        assert find_library_songs("hello", songs) == ([songs[0]], False)

    def test_the_phrase_as_typed_comes_first(self):
        shuffled = "/songs/Queen - Dancing In The Street.mp4"
        assert find_library_songs("dancing queen", [shuffled, QUEEN])[0] == [QUEEN, shuffled]

    @pytest.mark.parametrize("query", ["", "!!", "the", "xyz", "smells like teen spirit"])
    def test_no_match(self, query):
        assert find_library_songs(query, [QUEEN, JOURNEY]) == ([], False)

    def test_stays_quick_on_a_large_library(self):
        """It runs as guests type, on the same process that serves the TV."""
        songs = [f"/songs/Artist{i} Word{i * 7} - Title{i} Thing{i * 3}.mp4" for i in range(3000)]
        find_library_songs("warm up", songs)
        start = time.perf_counter()
        find_library_songs("bohemian rapsody quen", songs)
        assert time.perf_counter() - start < 2


def _result(title, channel="Someone", duration="3:50"):
    return [title, f"https://y/{title}", title, channel, duration]


class TestRankYoutubeResults:
    def _titles(self, query, results, channels="Sing King, KaraFun"):
        return [r[0] for r in rank_youtube_results(query, results, channels)]

    def test_keeps_youtubes_order_otherwise(self):
        results = [_result("A"), _result("B"), _result("C")]
        assert self._titles("a", results) == ["A", "B", "C"]

    def test_favours_known_karaoke_channels(self):
        results = [_result("A"), _result("B"), _result("C", "Sing King Karaoke")]
        assert self._titles("a", results)[0] == "C"

    @pytest.mark.parametrize("extra", ["Duet", "Higher Key", "with backing vocals", "Live"])
    def test_moves_unrequested_variants_down(self, extra):
        results = [_result(f"Creep ({extra})"), _result("Creep")]
        assert self._titles("creep", results)[0] == "Creep"

    def test_leaves_a_variant_the_guest_asked_for(self):
        results = [_result("Creep (Duet)"), _result("Creep")]
        assert self._titles("creep duet", results)[0] == "Creep (Duet)"

    def test_moves_hour_long_compilations_down(self):
        results = [_result("Best Of", duration="62:10"), _result("Creep")]
        assert self._titles("creep", results)[0] == "Creep"

    def test_no_preferred_channels(self):
        results = [_result("A"), _result("B", "KaraFun")]
        assert self._titles("a", results, channels=" , ") == ["A", "B"]

    def test_the_default_channels_are_usable(self):
        channels = PreferenceManager.DEFAULTS["preferred_karaoke_channels"]
        results = [_result("A"), _result("B", "Sing King")]
        assert self._titles("a", results, channels)[0] == "B"
