"""song_key: spotting two names of the same song."""

import pytest

from pikaraoke.lib.metadata_parser import song_key


@pytest.mark.parametrize(
    "a, b",
    [
        ("Goo Goo Dolls - Iris", "Iris - Goo Goo Dolls | Karaoke Version | KaraFun"),
        ("Sing King Karaoke - Perfect - Ed Sheeran", "KARAOKE Ed Sheeran - Perfect"),
        (
            "Passenger - Let Her Go - Karaoke Version from Zoom Karaoke",
            "Let Her Go  - Passenger (Karaoke Version)",
        ),
        ("22 - Taylor Swift Karaoke【With Guide Melody】", "Taylor Swift - 22 (Karaoke Version)"),
        ("The Killers - Mr. Brightside", "Mr. Brightside - The Killers (Lyrics)"),
        ("Some_Artist_-_Some_Song", "Some Artist - Some Song [HD]"),
        ("The Goo Goo Dolls - Iris (Piano Karaoke)", "Goo Goo Dolls - Iris"),
    ],
)
def test_names_of_the_same_song_share_a_key(a, b):
    assert song_key(a) == song_key(b) != ""


def test_different_songs_by_one_artist_differ():
    assert song_key("Ed Sheeran - Perfect") != song_key("Ed Sheeran - Shape of You")


def test_versions_of_a_song_share_a_key():
    # Deliberate: it's a hint for a person to judge, not a decision.
    assert song_key("Yuuri - Betelgeuse (No Guide Melody)") == song_key(
        "Yuuri - Betelgeuse (Romaji Karaoke with Guide Melody)"
    )


def test_nothing_but_noise_gives_an_empty_key():
    assert song_key("(Karaoke Version) [HD]") == ""
