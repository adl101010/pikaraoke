"""Unit tests for youtube_dl module."""

import json
import subprocess
import sys
import time
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
import yt_dlp

from pikaraoke.lib import youtube_dl
from pikaraoke.lib.youtube_dl import (
    YoutubeSearchError,
    build_ytdl_download_command,
    get_search_results,
    get_youtube_id_from_url,
    get_youtubedl_build,
    get_youtubedl_version,
    upgrade_youtubedl,
    warm_up_search,
)


class TestGetYoutubeIdFromUrl:
    """Tests for the get_youtube_id_from_url function."""

    def test_standard_watch_url(self):
        """Test parsing standard youtube.com/watch URL."""
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_mobile_watch_url(self):
        """Test parsing m.youtube.com URL."""
        url = "https://m.youtube.com/watch?v=dQw4w9WgXcQ"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_short_url(self):
        """Test parsing youtu.be short URL."""
        url = "https://youtu.be/dQw4w9WgXcQ"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_url_with_trailing_params(self):
        """Test that params after the video ID are stripped."""
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&pp=ygUHa2FyYW9rZQ%3D%3D"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_url_with_leading_params(self):
        """Test parsing when v= is not the first query parameter."""
        url = "https://www.youtube.com/watch?app=desktop&v=dQw4w9WgXcQ"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_short_url_with_params(self):
        """Test parsing short URL with parameters."""
        url = "https://youtu.be/dQw4w9WgXcQ?t=30"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_short_url_with_tracking_params(self):
        """Test parsing share-style short URL with tracking params."""
        url = "https://youtu.be/dQw4w9WgXcQ?si=abcdefghijkl"
        assert get_youtube_id_from_url(url) == "dQw4w9WgXcQ"

    def test_malformed_id_returns_none(self):
        """Test that a value which isn't a valid 11-char ID is rejected."""
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ?extra=param"
        assert get_youtube_id_from_url(url) is None

    def test_invalid_url_returns_none(self):
        """Test that invalid URL returns None."""
        url = "https://example.com/video"
        assert get_youtube_id_from_url(url) is None

    def test_empty_url_returns_none(self):
        """Test that empty URL returns None."""
        url = ""
        assert get_youtube_id_from_url(url) is None


class TestBuildYtdlDownloadCommand:
    """Tests for the build_ytdl_download_command function."""

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_basic_command(self, mock_js):
        """Test building basic download command."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
        )
        assert cmd[0] == sys.executable
        assert cmd[1] == "-m"
        assert cmd[2] == "yt_dlp"
        assert "-f" in cmd
        assert "-o" in cmd
        output_idx = cmd.index("-o") + 1
        assert cmd[output_idx].endswith("%(title)s---%(id)s.%(ext)s")
        assert "/songs" in cmd[output_idx]
        assert "https://www.youtube.com/watch?v=test123" in cmd

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_high_quality_format(self, mock_js):
        """Test that high quality uses correct format string."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
            high_quality=True,
        )
        format_idx = cmd.index("-f") + 1
        assert "bestvideo" in cmd[format_idx]
        assert "1080" in cmd[format_idx]

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_standard_quality_format(self, mock_js):
        """Test that standard quality uses mp4 format."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
            high_quality=False,
        )
        format_idx = cmd.index("-f") + 1
        assert cmd[format_idx] == "mp4"

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_with_proxy(self, mock_js):
        """Test command with proxy setting."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
            youtubedl_proxy="http://proxy:8080",
        )
        assert "--proxy" in cmd
        proxy_idx = cmd.index("--proxy") + 1
        assert cmd[proxy_idx] == "http://proxy:8080"

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_with_additional_args(self, mock_js):
        """Test command with additional arguments."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
            additional_args="--no-playlist --age-limit 18",
        )
        assert "--no-playlist" in cmd
        assert "--age-limit" in cmd
        assert "18" in cmd

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value="node")
    def test_with_js_runtime_node(self, mock_js):
        """Test that node JS runtime is added to command."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
        )
        assert "--js-runtimes" in cmd
        js_idx = cmd.index("--js-runtimes") + 1
        assert cmd[js_idx] == "node"

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value="deno")
    def test_deno_not_added(self, mock_js):
        """Test that deno JS runtime is NOT added (it's yt-dlp default)."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
        )
        assert "--js-runtimes" not in cmd

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value="bun")
    def test_with_js_runtime_bun(self, mock_js):
        """Test that bun JS runtime is added to command."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
        )
        assert "--js-runtimes" in cmd
        js_idx = cmd.index("--js-runtimes") + 1
        assert cmd[js_idx] == "bun"

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_vcodec_sort(self, mock_js):
        """Test that h264 codec sorting is included."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
        )
        assert "-S" in cmd
        sort_idx = cmd.index("-S") + 1
        assert cmd[sort_idx] == "vcodec:h264"

    @patch("pikaraoke.lib.youtube_dl.get_installed_js_runtime", return_value=None)
    def test_url_is_last_argument(self, mock_js):
        """Test that video URL is always the last argument."""
        cmd = build_ytdl_download_command(
            video_url="https://www.youtube.com/watch?v=test123",
            download_path="/songs",
            youtubedl_proxy="http://proxy:8080",
            additional_args="--no-playlist",
        )
        assert cmd[-1] == "https://www.youtube.com/watch?v=test123"


class TestGetYoutubedlVersion:
    """Tests for the get_youtubedl_version function."""

    def test_returns_version_string(self):
        """Test that version string is returned."""
        with patch("subprocess.check_output", return_value=b"2024.01.01\n"):
            result = get_youtubedl_version()
            assert result == "2024.01.01"

    def test_calls_with_version_flag(self):
        """Test that --version flag is passed."""
        with patch("subprocess.check_output", return_value=b"2024.01.01") as mock_check:
            get_youtubedl_version()
            mock_check.assert_called_once_with([sys.executable, "-m", "yt_dlp", "--version"])


class TestUpgradeYoutubedl:
    """Tests for the upgrade_youtubedl function."""

    @patch("pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2024.02.01")
    def test_successful_self_upgrade(self, mock_version):
        """Test successful self-upgrade via yt-dlp -U."""
        with patch("subprocess.check_output", return_value=b"Updated to 2024.02.01"):
            result = upgrade_youtubedl()
            assert result == "2024.02.01"

    def test_fallback_to_pip_upgrade(self):
        """Test fallback to pip when yt-dlp -U suggests pip (in venv, no --break-system-packages)."""
        pip_message = b"You installed yt-dlp with pip or using the wheel from PyPi"
        error = subprocess.CalledProcessError(1, "yt-dlp", pip_message)
        error.output = pip_message

        with patch(
            "pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2024.02.01"
        ), patch("shutil.which", return_value=None), patch(
            "subprocess.check_output"
        ) as mock_check, patch(
            "pikaraoke.lib.youtube_dl.sys.prefix", "/venv"
        ), patch(
            "pikaraoke.lib.youtube_dl.sys.base_prefix", "/different"
        ):
            # First call raises error suggesting pip, second call succeeds
            mock_check.side_effect = [error, b"Successfully installed yt-dlp"]
            result = upgrade_youtubedl()

            assert result == "2024.02.01"
            # Check sys.executable -m pip was called (in a venv, no --break-system-packages)
            assert mock_check.call_count == 2
            second_call_args = mock_check.call_args_list[1][0][0]
            assert "-m" in second_call_args
            assert "pip" in second_call_args
            assert "--break-system-packages" not in second_call_args

    def test_pip_upgrade_adds_break_system_packages_for_system_install(self):
        """Test that --break-system-packages is added when in system install."""
        pip_message = b"You installed yt-dlp with pip or using the wheel from PyPi"
        error = subprocess.CalledProcessError(1, "yt-dlp", pip_message)
        error.output = pip_message

        with patch(
            "pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2024.02.01"
        ), patch("shutil.which", return_value=None), patch(
            "subprocess.check_output"
        ) as mock_check, patch(
            "pikaraoke.lib.youtube_dl.sys.prefix", "/usr"
        ), patch(
            "pikaraoke.lib.youtube_dl.sys.base_prefix", "/usr"
        ):
            # First call raises error suggesting pip, second call succeeds
            mock_check.side_effect = [error, b"Successfully installed yt-dlp"]
            result = upgrade_youtubedl()

            assert result == "2024.02.01"
            # Check --break-system-packages was added for system install
            assert mock_check.call_count == 2
            second_call_args = mock_check.call_args_list[1][0][0]
            assert "-m" in second_call_args
            assert "pip" in second_call_args
            assert "--break-system-packages" in second_call_args

    @patch("pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2024.01.01")
    def test_returns_version_after_upgrade(self, mock_version):
        """Test that current version is returned after upgrade."""
        with patch("subprocess.check_output", return_value=b"Already up to date"):
            result = upgrade_youtubedl()
            assert result == "2024.01.01"
            mock_version.assert_called_once_with()


class TestUpgradeChannel:
    """Stable trails YouTube by weeks, so the nightly channel must actually work."""

    def _pip_error(self):
        msg = b"You installed yt-dlp with pip or using the wheel from PyPi"
        err = subprocess.CalledProcessError(1, "yt-dlp", msg)
        err.output = msg
        return err

    def _run(self, channel, installed="2024.02.01"):
        """Drive upgrade_youtubedl through the pip path, return the pip argv."""
        with patch("pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value=installed), patch(
            "subprocess.check_output"
        ) as mock_check, patch("pikaraoke.lib.youtube_dl.sys.prefix", "/venv"), patch(
            "pikaraoke.lib.youtube_dl.sys.base_prefix", "/different"
        ):
            mock_check.side_effect = [self._pip_error(), b"Successfully installed"]
            upgrade_youtubedl(channel)
            return mock_check.call_args_list[0][0][0], mock_check.call_args_list[1][0][0]

    def test_nightly_asks_yt_dlp_to_switch_channel(self):
        probe_argv, _ = self._run("nightly")
        assert "--update-to" in probe_argv
        assert "nightly" in probe_argv

    def test_nightly_installs_prereleases(self):
        _, pip_argv = self._run("nightly")
        assert "--pre" in pip_argv
        assert "yt-dlp[default]" in pip_argv

    def test_stable_does_not_install_prereleases(self):
        probe_argv, pip_argv = self._run("stable")
        assert "-U" in probe_argv
        assert "--update-to" not in probe_argv
        assert "--pre" not in pip_argv

    def test_default_channel_is_stable(self):
        with patch(
            "pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2024.02.01"
        ), patch("subprocess.check_output") as mock_check, patch(
            "pikaraoke.lib.youtube_dl.sys.prefix", "/venv"
        ), patch(
            "pikaraoke.lib.youtube_dl.sys.base_prefix", "/different"
        ):
            mock_check.side_effect = [self._pip_error(), b"ok"]
            upgrade_youtubedl()
            assert "--pre" not in mock_check.call_args_list[1][0][0]

    def test_returning_to_stable_from_a_nightly_forces_reinstall(self):
        """pip sees the installed dev build as newer, so --upgrade alone is a no-op."""
        _, pip_argv = self._run("stable", installed="2026.08.16.020253.dev0")
        assert "--force-reinstall" in pip_argv
        assert "--pre" not in pip_argv

    def test_nightly_does_not_force_reinstall(self):
        _, pip_argv = self._run("nightly", installed="2026.08.16.020253.dev0")
        assert "--force-reinstall" not in pip_argv

    def test_unknown_channel_is_treated_as_stable(self):
        _, pip_argv = self._run("banana")
        assert "--pre" not in pip_argv


class TestGetYoutubedlBuild:
    """Stable is dated YYYY.MM.DD; nightlies carry a time component or a dev marker."""

    @pytest.mark.parametrize("version", ["2026.07.04", "2025.12.01", "2024.2.1"])
    def test_stable_releases(self, version):
        assert get_youtubedl_build(version) == "stable"

    @pytest.mark.parametrize(
        "version", ["2026.08.16.020253", "2026.8.16.20253.dev0", "2026.07.04.123456"]
    )
    def test_nightly_builds(self, version):
        assert get_youtubedl_build(version) == "nightly"

    @pytest.mark.parametrize("version", ["Not found", "Error", "", "unknown"])
    def test_unreadable_versions(self, version):
        assert get_youtubedl_build(version) == "unknown"

    def test_reads_the_installed_version_when_not_given_one(self):
        with patch(
            "pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2026.08.16.020253"
        ):
            assert get_youtubedl_build() == "nightly"


@pytest.fixture
def searcher():
    """The loaded yt-dlp, faked, with nothing remembered from other tests."""
    fake = MagicMock()
    fake.extract_info.return_value = {"entries": []}
    with (
        patch("yt_dlp.YoutubeDL", return_value=fake),
        patch.object(youtube_dl, "_recent_searches", {}),
        patch.object(youtube_dl, "_idle_searchers", []),
        patch.object(youtube_dl, "_loaded_copy_outdated", False),
    ):
        yield fake


class TestSearchQueryIsNotQuoted:
    """The search term must reach YouTube unquoted.

    Quotes are YouTube's exact-phrase operator, not a way of grouping words.
    Since the route appends "karaoke" to whatever the guest typed, a quoted
    search for "when i was" asked YouTube for the literal phrase "when i was
    karaoke" -- which nothing contains, so it answered with unrelated filler
    instead of the song. Partial titles are how people search at a party, so
    quoting broke the common case.
    """

    @pytest.fixture
    def search_term(self, searcher):
        def run(query):
            get_search_results(query)
            return searcher.extract_info.call_args[0][0]

        return run

    def test_the_query_carries_no_quotes(self, search_term):
        assert search_term("when i was karaoke") == "ytsearch10:when i was karaoke"

    @pytest.mark.parametrize(
        "query",
        [
            "when i was karaoke",
            "dont stop believin karaoke",
            "bohemian rhapsody karaoke",
            "AC/DC thunderstruck karaoke",
            "Beyonce karaoke",
            "99 problems karaoke",
        ],
    )
    def test_queries_pass_through_verbatim(self, search_term, query):
        """Everything after the colon is already one query; don't reshape it."""
        assert search_term(query) == f"ytsearch10:{query}"

    def test_a_guest_can_still_ask_for_an_exact_phrase(self, search_term):
        """Quotes the guest typed are theirs to keep -- we just add none."""
        assert search_term('"exact phrase" karaoke') == 'ytsearch10:"exact phrase" karaoke'


class TestSearchResults:
    ENTRY = {
        "title": "Song A",
        "url": "http://a",
        "id": "aaaaaaaaaaa",
        "channel": "Chan",
        "duration": 125.0,
    }
    RESULT = ["Song A", "http://a", "aaaaaaaaaaa", "Chan", "2:05"]

    def test_reads_an_entry(self, searcher):
        searcher.extract_info.return_value = {"entries": [self.ENTRY, {"id": "x", "title": None}]}
        assert get_search_results("anything") == [self.RESULT]

    def test_repeats_do_not_ask_youtube_again(self, searcher):
        searcher.extract_info.return_value = {"entries": [self.ENTRY]}
        get_search_results("Dancing  Queen")
        assert get_search_results("dancing queen ") == [self.RESULT]
        searcher.extract_info.assert_called_once()

    def test_repeats_are_forgotten_in_time(self, searcher):
        searcher.extract_info.return_value = {"entries": [self.ENTRY]}
        get_search_results("creep")
        later = time.monotonic() + youtube_dl.SEARCH_MEMORY_SECONDS + 1
        with patch("pikaraoke.lib.youtube_dl.time.monotonic", return_value=later):
            get_search_results("creep")
        assert searcher.extract_info.call_count == 2

    def test_an_empty_answer_is_not_remembered(self, searcher):
        get_search_results("creep")
        get_search_results("creep")
        assert searcher.extract_info.call_count == 2

    def test_a_searcher_is_reused_even_after_a_failure(self, searcher):
        searcher.extract_info.side_effect = yt_dlp.utils.DownloadError("HTTP Error 403")
        with pytest.raises(YoutubeSearchError):
            get_search_results("halo")
        assert youtube_dl._idle_searchers == [searcher]

    def test_warming_up_readies_every_searcher(self, searcher):
        warm_up_search()
        assert len(youtube_dl._idle_searchers) == youtube_dl.MAX_SEARCHES_AT_ONCE

    def test_warming_up_offline_is_harmless(self, searcher):
        searcher.urlopen.side_effect = yt_dlp.networking.exceptions.TransportError("offline")
        warm_up_search()
        get_search_results("creep")
        searcher.extract_info.assert_called_once()

    def test_an_upgrade_takes_effect_without_a_restart(self, searcher):
        line = json.dumps(self.ENTRY).encode() + b"\n"
        with (
            patch.object(youtube_dl, "_loaded_copy_outdated", True),
            patch("pikaraoke.lib.youtube_dl.subprocess.check_output", return_value=line),
        ):
            assert get_search_results("creep") == [self.RESULT]
        searcher.extract_info.assert_not_called()

    def test_upgrading_marks_the_loaded_copy_outdated(self):
        with (
            patch.object(youtube_dl, "_loaded_copy_outdated", False),
            patch("pikaraoke.lib.youtube_dl.get_youtubedl_version", return_value="2026.12.01"),
            patch("subprocess.check_output", return_value=b"installed with pip"),
        ):
            upgrade_youtubedl()
            assert youtube_dl._loaded_copy_outdated
