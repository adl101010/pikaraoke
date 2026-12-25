"""Ranking and matching for the "Add a song" search.

Guests type on phones, mid-party: words out of order, words misspelled. This
decides which library songs they meant, and which YouTube upload to suggest.
"""

import os
from functools import lru_cache

from pikaraoke.lib.metadata_parser import (
    normalize_for_search,
    search_matches,
    searchable_song_text,
)

# Words guests add that a song's name usually lacks ("dancing queen by abba").
_FILLER_WORDS = {"a", "by", "karaoke", "the", "version"}

# Uploads most guests don't expect, unless they typed the word themselves.
_VARIANT_PHRASES = (
    "acoustic",
    "backing vocals",
    "cover",
    "duet",
    "female key",
    "guide vocal",
    "guide vocals",
    "higher key",
    "lesson",
    "live",
    "lower key",
    "male key",
    "medley",
    "piano",
    "reaction",
    "remix",
    "tutorial",
    "with vocals",
)
_LONGEST_SONG_SECONDS = 10 * 60

# In places moved up or down YouTube's own list, which is a good start.
_PREFERRED_CHANNEL_BOOST = 4
_VARIANT_PENALTY = 6
_COMPILATION_PENALTY = 10


@lru_cache(maxsize=20000)
def _song_words(song_path: str) -> tuple[str, ...]:
    """The words of a song's file name; folders and the YouTube ID don't count."""
    return tuple(normalize_for_search(os.path.basename(searchable_song_text(song_path))).split())


def _allowed_typos(word: str) -> int:
    if len(word) < 4:
        return 0
    return 1 if len(word) < 8 else 2


def _edit_distance(a: str, b: str) -> int:
    """Edits between two words, counting swapped neighbours ("ei"/"ie") as one."""
    before_previous: list[int] = []
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            cost = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b))
            if i > 1 and j > 1 and char_a == b[j - 2] and a[i - 2] == char_b:
                cost = min(cost, before_previous[j - 2] + 1)
            current.append(cost)
        before_previous, previous = previous, current
    return previous[-1]


def _is_close(typed: str, word: str) -> bool:
    """Whether a typed word is a misspelling of a word, or of the start of it."""
    allowed = _allowed_typos(typed)
    if word.startswith(typed):
        return True
    if not allowed or len(typed) - len(word) > allowed:
        return False
    if len(word) - len(typed) <= allowed and _edit_distance(typed, word) <= allowed:
        return True
    return len(word) > len(typed) and _edit_distance(typed, word[: len(typed)]) <= allowed


def find_library_songs(query: str, songs: list[str]) -> tuple[list[str], bool]:
    """Library songs matching what was typed, best first, and whether they're guesses.

    Songs containing the words as typed come first, then the same words in any
    order. Only when neither finds anything are misspellings considered.
    """
    as_typed = [song for song in songs if search_matches(query, searchable_song_text(song))]
    words = [word for word in normalize_for_search(query).split() if word not in _FILLER_WORDS]
    if not words:
        return as_typed, False

    found = set(as_typed)
    any_order = [
        song
        for song in songs
        if song not in found
        and all(any(have.startswith(word) for have in _song_words(song)) for word in words)
    ]
    if as_typed or any_order:
        return as_typed + any_order, False

    # Compared against each distinct word once, not against every song.
    vocabulary = {word for song in songs for word in _song_words(song)}
    close_words = [{have for have in vocabulary if _is_close(word, have)} for word in words]
    if not all(close_words):
        return [], False
    guesses = [
        song for song in songs if all(close & set(_song_words(song)) for close in close_words)
    ]
    return guesses, bool(guesses)


def _duration_seconds(duration: str) -> int:
    """Seconds in the "M:SS" a search result carries, or 0 if it has none."""
    minutes, _separator, seconds = (duration or "").partition(":")
    return int(minutes) * 60 + int(seconds) if minutes.isdigit() and seconds.isdigit() else 0


def rank_youtube_results(
    query: str, results: list[list[str]], preferred_channels: str
) -> list[list[str]]:
    """YouTube results with the upload most guests want first.

    Args:
        query: What the guest typed.
        results: [title, url, video_id, channel, duration] lists, in YouTube's order.
        preferred_channels: Comma-separated channel names to favour.
    """
    preferred = [name for name in map(normalize_for_search, preferred_channels.split(",")) if name]
    typed = f" {normalize_for_search(query)} "

    def rank(entry: tuple[int, list[str]]) -> int:
        position, (title, _url, _video_id, channel, duration) = entry
        words = f" {normalize_for_search(title)} "
        channel_name = normalize_for_search(channel)
        if any(name in channel_name for name in preferred):
            position -= _PREFERRED_CHANNEL_BOOST
        if any(f" {v} " in words and f" {v} " not in typed for v in _VARIANT_PHRASES):
            position += _VARIANT_PENALTY
        if _duration_seconds(duration) > _LONGEST_SONG_SECONDS:
            position += _COMPILATION_PENALTY
        return position

    return [result for _position, result in sorted(enumerate(results), key=rank)]
