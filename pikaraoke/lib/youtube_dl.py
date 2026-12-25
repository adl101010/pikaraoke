from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from pikaraoke.lib.get_platform import get_installed_js_runtime

yt_dlp_cmd = [sys.executable, "-m", "yt_dlp"]

# YouTube video IDs are always exactly 11 characters
YOUTUBE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")

NUM_SEARCH_RESULTS = 10
SEARCH_TIMEOUT_SECONDS = 10
MAX_SEARCHES_AT_ONCE = 3
SEARCH_MEMORY_SECONDS = 600

# Search -> (when to forget it, results)
_recent_searches: dict[str, tuple[float, list[list[str]]]] = {}
# yt_dlp.YoutubeDL instances waiting for their next search
_idle_searchers: list[Any] = []
_search_slots = threading.BoundedSemaphore(MAX_SEARCHES_AT_ONCE)
# Set once yt-dlp is upgraded: a running process can't swap its loaded copy.
_loaded_copy_outdated = False


def _js_runtime_args() -> list[str]:
    """Return yt-dlp args to select the preferred JS runtime, if any."""
    runtime = get_installed_js_runtime()
    if runtime and runtime != "deno":
        # Deno is automatically assumed by yt-dlp, and does not need specification here
        return ["--js-runtimes", runtime]
    return []


def get_youtubedl_version() -> str:
    """Get the installed yt-dlp version.

    Returns:
        Version string of the installed yt-dlp or an error message.
    """
    try:
        cmd = yt_dlp_cmd + ["--version"]
        return subprocess.check_output(cmd).strip().decode("utf8")
    except (subprocess.CalledProcessError, FileNotFoundError, PermissionError) as e:
        logging.warning(f"Could not get yt-dlp version: {e}")
        return "Not found"
    except Exception as e:
        logging.error(f"Unexpected error getting yt-dlp version: {e}")
        return "Error"


def get_youtubedl_build(version: str | None = None) -> str:
    """Whether the installed yt-dlp is a stable or nightly build.

    Stable releases are dated YYYY.MM.DD. Nightlies carry a time component
    (2026.08.16.020253) or a pip pre-release suffix, so anything with more
    than three parts -- or a "dev" marker -- came from the nightly channel.

    Returns:
        "stable", "nightly", or "unknown" if the version couldn't be read.
    """
    version = get_youtubedl_version() if version is None else version
    if not version or not version[0].isdigit():
        return "unknown"
    if "dev" in version:
        return "nightly"
    return "nightly" if len(version.split(".")) > 3 else "stable"


def get_youtube_id_from_url(url: str) -> str | None:
    """Extract the YouTube video ID from a URL.

    Supports youtube.com/watch?v=, m.youtube.com/?v=, and youtu.be/ formats.

    The ID is validated against the canonical 11-character shape so tracking
    params (&pp=, &t=, &si=) can never leak into the ID and silently break
    lookups of the downloaded file.

    Args:
        url: YouTube video URL.

    Returns:
        The video ID string, or None if parsing failed.
    """
    parsed = urlparse(url)
    if parsed.hostname and parsed.hostname.endswith("youtu.be"):
        video_id = parsed.path.lstrip("/").split("/")[0]
    else:
        video_id = parse_qs(parsed.query).get("v", [""])[0]

    if not YOUTUBE_ID_PATTERN.fullmatch(video_id):
        logging.error(f"Error parsing youtube id from url: {url}")
        return None
    return video_id


def upgrade_youtubedl(channel: str = "stable") -> str:
    """Upgrade yt-dlp on the stable or nightly channel.

    Nightly exists as an escape hatch: stable releases trail YouTube's changes
    by weeks, and when YouTube breaks a player client the fix usually lands in
    nightly long before the next stable.

    Args:
        channel: "stable" or "nightly". Anything else is treated as stable.

    Returns:
        The new version string after upgrade.
    """
    global _loaded_copy_outdated  # pylint: disable=global-statement
    nightly = channel == "nightly"
    # Standalone builds can switch channels themselves; pip installs answer
    # both of these by telling us to use pip, which is handled below.
    update_args = ["--update-to", "nightly"] if nightly else ["-U"]

    try:
        output = (
            subprocess.check_output(yt_dlp_cmd + update_args, stderr=subprocess.STDOUT)
            .decode("utf8")
            .strip()
        )
        logging.debug(output)
    except subprocess.CalledProcessError as e:
        output = e.output.decode("utf8")
    except (FileNotFoundError, PermissionError) as e:
        logging.warning(f"Could not run yt-dlp for upgrade: {e}")
        return get_youtubedl_version()

    # Check if already up to date
    if "is up to date" in output.lower():
        logging.debug("yt-dlp is already up to date")
        return get_youtubedl_version()

    upgrade_success = False
    if "pip" in output.lower():
        # Install the extras too, or an upgrade can leave yt-dlp without the
        # optional dependencies the image was built with.
        pip_cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp[default]"]

        if nightly:
            pip_cmd.append("--pre")
        elif "dev" in get_youtubedl_version():
            # Switching back to stable from a nightly: pip considers the
            # installed dev build newer, so --upgrade alone is a no-op.
            pip_cmd.append("--force-reinstall")

        # Outside a venv, pip requires --break-system-packages on modern Python
        if sys.prefix == sys.base_prefix:
            pip_cmd.append("--break-system-packages")

        try:
            logging.info(f"yt-dlp is outdated! Attempting upgrade via {pip_cmd}...")
            subprocess.check_output(pip_cmd, stderr=subprocess.STDOUT)
            upgrade_success = True
            # Not loaded yet, it will load as the new version.
            _loaded_copy_outdated = "yt_dlp" in sys.modules
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            logging.error(f"Failed to upgrade yt-dlp using pip: {e}")

    youtubedl_version = get_youtubedl_version()
    if upgrade_success:
        logging.info(f"Done. Installed version: {youtubedl_version}")
    else:
        logging.error(f"Failed to upgrade yt-dlp. Current version: {youtubedl_version}")
    return youtubedl_version


def build_ytdl_download_command(
    video_url: str,
    download_path: str,
    high_quality: bool = False,
    youtubedl_proxy: str | None = None,
    additional_args: str | None = None,
) -> list[str]:
    """Build the yt-dlp command line for downloading a video.

    Args:
        video_url: URL of the video to download.
        download_path: Directory path where videos will be saved.
        high_quality: If True, download up to 1080p; otherwise download mp4.
        youtubedl_proxy: Optional proxy server URL.
        additional_args: Optional additional command-line arguments as a string.

    Returns:
        List of command-line arguments for subprocess execution.
    """
    dl_path = os.path.join(download_path, "%(title)s---%(id)s.%(ext)s")
    file_quality = (
        "bestvideo[ext!=webm][height<=1080]+bestaudio[ext!=webm]/best[ext!=webm]"
        if high_quality
        else "mp4"
    )
    args = [
        "-f",
        file_quality,
        "-o",
        dl_path,
        "-S",
        "vcodec:h264",
        "--compat-options",
        "filename-sanitization",
    ]
    cmd = yt_dlp_cmd + args + _js_runtime_args()
    if youtubedl_proxy:
        cmd += ["--proxy", youtubedl_proxy]
    if additional_args:
        cmd += shlex.split(additional_args)
    cmd += [video_url]
    return cmd


class YoutubeSearchError(Exception):
    """YouTube couldn't be searched."""


def get_search_results(query: str) -> list[list[str]]:
    """Search YouTube for videos matching the query.

    Repeats within a few minutes are answered from memory: guests retype, and
    at a party several look up the same song.

    Args:
        query: Search query string.

    Returns:
        List of [title, url, video_id, channel, duration] for each result.
        Duration is formatted as M:SS; channel and duration may be empty strings.

    Raises:
        YoutubeSearchError: If the search fails.
    """
    key = " ".join(query.lower().split())
    now = time.monotonic()
    for old in [k for k, (expires, _results) in _recent_searches.items() if expires <= now]:
        del _recent_searches[old]
    if key in _recent_searches:
        return _recent_searches[key][1]

    logging.info(f"Searching YouTube for: {query}")
    # Unquoted deliberately. Everything after the colon is already taken as one
    # query, so quotes add nothing for multi-word searches -- they reach YouTube
    # as its exact-phrase operator instead. Since the route appends "karaoke",
    # searching "when i was" asked for the literal phrase "when i was karaoke",
    # which nothing contains, and YouTube answered with unrelated filler rather
    # than Bruno Mars. Partial titles are how people search at a party, so this
    # broke the common case.
    yt_search = f"ytsearch{NUM_SEARCH_RESULTS}:{query}"
    entries = _search_as_command(yt_search) if _loaded_copy_outdated else _search(yt_search)
    results = [
        _search_result(entry) for entry in entries if entry.get("title") and entry.get("url")
    ]
    if results:
        _recent_searches[key] = (now + SEARCH_MEMORY_SECONDS, results)
    return results


def _create_searcher() -> Any:
    # Imported on first use, so gevent has patched the networking it relies on.
    import yt_dlp

    return yt_dlp.YoutubeDL(
        {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "extract_flat": True,
            "socket_timeout": SEARCH_TIMEOUT_SECONDS,
        }
    )


def warm_up_search() -> None:
    """Load yt-dlp and connect to YouTube before the first guest searches.

    Both hold up the whole server for a moment, which mid-song could make the
    TV stutter. At startup nobody notices.
    """
    from yt_dlp.networking.exceptions import RequestError

    while len(_idle_searchers) < MAX_SEARCHES_AT_ONCE:
        searcher = _create_searcher()
        _idle_searchers.append(searcher)
        try:
            searcher.urlopen("https://www.youtube.com/generate_204").close()
        except RequestError as e:
            logging.warning(f"Couldn't connect to YouTube ahead of the first search: {e}")
            return


def _search(yt_search: str) -> list[dict]:
    """Search with yt-dlp loaded into this process, which skips its slow startup."""
    import yt_dlp

    # Reusing a searcher reuses its open connection to YouTube, but each can
    # only do one search at a time.
    with _search_slots:
        searcher = _idle_searchers.pop() if _idle_searchers else _create_searcher()
        try:
            return list(searcher.extract_info(yt_search, download=False)["entries"])
        except yt_dlp.utils.YoutubeDLError as e:
            raise YoutubeSearchError(str(e)) from e
        finally:
            _idle_searchers.append(searcher)


def _search_as_command(yt_search: str) -> list[dict]:
    """Search by running yt-dlp afresh, so an upgrade counts before a restart."""
    cmd = yt_dlp_cmd + ["-j", "--no-playlist", "--flat-playlist", yt_search]
    logging.debug(f"yt-dlp search command: {' '.join(cmd)}")
    try:
        output = subprocess.check_output(cmd).decode("utf-8", "ignore")
        return [json.loads(line) for line in output.splitlines() if line.strip()]
    except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
        raise YoutubeSearchError(str(e)) from e


def _search_result(entry: dict) -> list[str]:
    seconds = entry.get("duration")
    duration = ""
    if isinstance(seconds, (int, float)):
        duration = f"{int(seconds) // 60}:{int(seconds) % 60:02d}"
    channel = entry.get("channel") or entry.get("uploader") or ""
    return [entry["title"], entry["url"], entry["id"], channel, duration]


def get_stream_url(video_url: str) -> str | None:
    """Get a direct stream URL for a YouTube video without downloading it.

    Args:
        video_url: YouTube video URL.

    Returns:
        Direct playable stream URL, or None if yt-dlp failed.
    """
    cmd = yt_dlp_cmd + ["-g", "-f", "worst[ext=mp4]/worst"] + _js_runtime_args()
    cmd += [video_url]
    logging.debug(f"yt-dlp get stream URL command: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15)
        if result.returncode != 0:
            logging.warning(
                f"yt-dlp stream URL failed for {video_url}: {result.stderr.decode('utf-8', 'ignore')}"
            )
            return None
        output = result.stdout.decode("utf-8").strip()
        if not output:
            logging.warning(f"yt-dlp returned empty output for: {video_url}")
            return None
        return output.splitlines()[0]
    except subprocess.TimeoutExpired:
        logging.error(f"yt-dlp stream URL timed out for: {video_url}")
        return None
    except (FileNotFoundError, PermissionError) as e:
        logging.error(f"Could not run yt-dlp: {e}")
        return None
