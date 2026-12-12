const withBasePath = (path) => `${window.pikaraokeConfig.basePath}${path}`;
let socket = io({ path: window.pikaraokeConfig.socketioPath });
let mouseTimer = null;
let cursorVisible = false;
let nowPlaying = {};
let octopusInstance = null;
let showMenu = false;
let menuButtonVisible = false;
let autoplayConfirmed = false;
let volume = 0.85;
const playbackStartTimeout = 10000;
const bgMediaResumeDelay = 2000;
let isScoreShown = false;
const hasBgVideo = PikaraokeConfig.hasBgVideo;
let currentVideoUrl = null;
let hlsInstance = null;
let idleTime = 0;
let screensaverTimeoutSeconds = PikaraokeConfig.screensaverTimeout;
let bg_playlist = [];
let bgMediaResumeTimeout = null;
let scoreReviews = {
  low: ["Better luck next time!"],
  mid: ["Not bad!"],
  high: ["Great job!"],
};
let isMaster = false;
let uiScale = null;
let clockIntervalId = null;

// How far a follower screen may drift before it seeks to match the master.
// Tight enough that lyrics still track the audio coming from the master's TV;
// seeks are audible, so don't tighten this without muting the other screens.
const SYNC_TOLERANCE_SECONDS = 0.5;
// Consecutive over-tolerance readings required before seeking, so network
// jitter alone can't cause a jump.
const SYNC_STRIKES_BEFORE_SEEK = 2;
let driftStrikes = 0;

// Browser detection
const isSafari = /^((?!chrome|android).)*safari/i.test(navigator.userAgent);
const isMobileSafari = isSafari && (/iPhone|iPad|iPod/i.test(navigator.userAgent) || navigator.maxTouchPoints > 1);
const isChrome = /chrome/i.test(navigator.userAgent) && !/edg/i.test(navigator.userAgent);
const isFirefox = /firefox/i.test(navigator.userAgent);
const isEdge = /edg/i.test(navigator.userAgent);
const isSupportedBrowser = isSafari || isChrome || isFirefox || isEdge;

const isMediaPlaying = (media) =>
  !!(
    media.currentTime > 0 &&
    !media.paused &&
    !media.ended &&
    media.readyState > 2
  );

const formatTime = (seconds) => {
  if (isNaN(seconds)) {
    return "00:00";
  }
  const totalSeconds = Math.floor(seconds);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const secs = totalSeconds % 60;
  const formattedMinutes = String(minutes).padStart(2, "0");
  const formattedSeconds = String(secs).padStart(2, "0");
  return `${formattedMinutes}:${formattedSeconds}`;
}

const testAutoplayCapability = async () => {
  // Test if autoplay with audio is allowed using a real video file
  try {
    const testVideo = document.createElement('video');
    testVideo.playsInline = true;
    testVideo.muted = true;  // Start muted (always allowed)
    testVideo.src = withBasePath("/static/video/test_autoplay.mp4");

    // Wait for video to be ready
    await new Promise((resolve, reject) => {
      testVideo.onloadeddata = resolve;
      testVideo.onerror = reject;
    });

    await testVideo.play();
    // Now try to unmute - this is the real test
    testVideo.muted = false;
    testVideo.volume = 0.01;

    // Brief delay to let browser enforce policy
    await new Promise(resolve => setTimeout(resolve, 500));

    // Check if browser paused or muted the video
    if (testVideo.muted || testVideo.paused) {
      testVideo.pause();
      $('#permissions-modal').addClass('is-active');
    } else {
      testVideo.pause();
      handleConfirmation();
    }
  } catch (e) {
    // Autoplay blocked
    console.log("Autoplay error thrown", e);
    $('#permissions-modal').addClass('is-active');
  }
};

const handleConfirmation = () => {
  $('#permissions-modal').removeClass('is-active');
  autoplayConfirmed = true;
  updateBackgroundMediaState(true);
  loadNowPlaying();
};

const hideVideo = () => {
  $("#video-container").hide();
}

// The markup feeds the player through a <source> child, but hls.js bypasses
// that and assigns its MediaSource straight to video.src as a blob: URL.
// Clearing only the child therefore leaves the blob in place, and once hls.js
// has been destroyed that blob is revoked -- so the next load() asks for a
// blob that no longer exists (ERR_FILE_NOT_FOUND) and the element is left
// wedged, unable to start the following song.
const clearVideoSource = (video) => {
  video.removeAttribute("src");
  $("#video-source").attr("src", "");
  video.load();
};

// Skipping a song kills ffmpeg and deletes the segments out from under any
// other screen still streaming them. Without this, those screens take a fatal
// error, stall, and are torn down by the "failed to start" timeout instead of
// simply moving on to the next song.
const attachHlsErrorRecovery = (hls) => {
  hls.on(Hls.Events.ERROR, (event, data) => {
    if (!data.fatal) return;
    if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
      console.warn("HLS network error, retrying:", data.details);
      hls.startLoad();
    } else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
      console.warn("HLS media error, recovering:", data.details);
      hls.recoverMediaError();
    } else {
      console.warn("HLS fatal error, waiting for the next song:", data.details);
    }
  });
};

const endSong = async (reason = null, showScore = false) => {
  if (showScore && !PikaraokeConfig.disableScore) {
    isScoreShown = true;
    await startScore(withBasePath("/static/"));
    isScoreShown = false;
  }
  currentVideoUrl = null;
  const video = getVideoPlayer();
  video.pause();
  if (hlsInstance) {
    hlsInstance.destroy();
    hlsInstance = null;
  }
  // Must drop video.src too: destroy() revokes the blob hls.js put there, and
  // reloading with it still set is what produced ERR_FILE_NOT_FOUND.
  clearVideoSource(video);
  hideVideo();
  if (isMaster) {
    socket.emit("end_song", reason);
  } else {
    console.log("Slave active (read-only): skipping end_song emission");
  }
}

const getBackgroundMusicPlayer = () => document.getElementById('background-music');
const getBackgroundVideoPlayer = () => document.getElementById('bg-video');
const getVideoPlayer = () => $("#video")[0]

const getNextBgMusicSong = () => {
  let currentSong = getBackgroundMusicPlayer().getAttribute('src');
  let nextSong = bg_playlist[0];
  if (currentSong) {
    let currentIndex = bg_playlist.indexOf(currentSong);
    if (currentIndex >= 0 && currentIndex < bg_playlist.length - 1) {
      nextSong = bg_playlist[currentIndex + 1];
    }
  }
  return nextSong;
}

const playBGMusic = async (play) => {
  const audio = getBackgroundMusicPlayer();
  if (play) {
    if (PikaraokeConfig.disableBgMusic) return;
    if (!autoplayConfirmed) return;
    if (bg_playlist.length === 0) return;

    if (!audio.getAttribute('src')) audio.setAttribute('src', getNextBgMusicSong());

    if (isMediaPlaying(audio)) return;
    audio.volume = 0;
    if (audio.readyState <= 2) await audio.load();
    await audio.play().catch(e => console.log("Autoplay blocked (music)"));
    $(audio).animate({ volume: PikaraokeConfig.bgMusicVolume }, 2000);
  } else {
    if (audio) {
      $(audio).animate({ volume: 0 }, 2000, () => audio.pause());
    }
  }
}

const playBGVideo = async (play) => {
  const bgVideo = getBackgroundVideoPlayer();
  const bgVideoContainer = $('#bg-video-container');

  if (play) {
    if (PikaraokeConfig.disableBgVideo) return;
    if (!autoplayConfirmed) return;

    if (isMediaPlaying(bgVideo)) return;
    $("#bg-video").attr("src", withBasePath("/stream/bg_video"));
    if (bgVideo.readyState <= 2) await bgVideo.load();
    bgVideo.play().catch(() => console.log("Autoplay blocked (video)"));
    bgVideoContainer.fadeIn(2000);
  } else {
    if (bgVideo && isMediaPlaying(bgVideo)) {
      bgVideo.pause();
      bgVideoContainer.fadeOut(2000);
    }
  }
}

const shouldBackgroundMediaPlay = () => {
  return autoplayConfirmed &&
    !nowPlaying.now_playing &&
    !nowPlaying.up_next;
};

const updateBackgroundMediaState = (immediate = false) => {
  // Clear any pending resume
  if (bgMediaResumeTimeout) {
    clearTimeout(bgMediaResumeTimeout);
    bgMediaResumeTimeout = null;
  }

  if (shouldBackgroundMediaPlay()) {
    if (immediate) {
      playBGMusic(true);
      if (hasBgVideo) playBGVideo(true);
    } else {
      bgMediaResumeTimeout = setTimeout(() => {
        bgMediaResumeTimeout = null;
        if (shouldBackgroundMediaPlay()) {
          playBGMusic(true);
          if (hasBgVideo) playBGVideo(true);
        }
      }, bgMediaResumeDelay);
    }
  } else {
    playBGMusic(false);
    playBGVideo(false);
  }
};

const flashNotification = (message, categoryClass) => {
  const sn = $("#splash-notification");
  if (sn.html()) return;
  sn.html(message);
  sn.addClass(categoryClass);
  sn.fadeIn();
  setTimeout(() => {
    sn.fadeOut();
    setTimeout(() => {
      sn.html("");
      sn.removeClass(categoryClass);
    }, 450);
  }, 3000);
}

const setupScreensaver = () => {
  if (screensaverTimeoutSeconds > 0) {
    setInterval(() => {
      let screensaver = document.getElementById('screensaver');
      let video = getVideoPlayer();
      if (isMediaPlaying(video) || cursorVisible) {
        idleTime = 0;
      }
      if (idleTime >= screensaverTimeoutSeconds) {
        if (screensaver.style.visibility === 'hidden') {
          screensaver.style.visibility = 'visible';
          playBGVideo(false);
          startScreensaver(); // depends on upstream screensaver.js import
        }
        if (idleTime > screensaverTimeoutSeconds + 36000) idleTime = screensaverTimeoutSeconds;
      } else {
        if (screensaver.style.visibility === 'visible') {
          screensaver.style.visibility = 'hidden';
          stopScreensaver(); // depends on upstream screensaver.js import
          updateBackgroundMediaState(true);
        }
      }
      idleTime++;
    }, 1000)
  }
}

// Point guests at the QR code: big and centred while idle, and in the empty
// "Up next" spot while the last queued song plays.
const updateScanPrompts = () => {
  const qrShown = !PikaraokeConfig.hideUrl && !PikaraokeConfig.hideOverlay;
  const idle = !nowPlaying.now_playing && !nowPlaying.up_next;
  const showHero = qrShown && idle;
  const showInvite = qrShown && Boolean(nowPlaying.now_playing) && !nowPlaying.up_next;
  $("body").toggleClass("scan-idle", showHero);
  showHero ? $("#scan-hero").fadeIn() : $("#scan-hero").fadeOut();
  showInvite ? $("#up-next-empty").fadeIn() : $("#up-next-empty").fadeOut();
  // The corner code would only repeat the big one.
  $("#qr-code").css("visibility", showHero ? "hidden" : "visible");
};

const handleNowPlayingUpdate = (np) => {
  nowPlaying = np;
  if (np.now_playing) {

    // Handle updating now playing HTML
    let nowPlayingHtml = `<span>${escapeHtml(np.now_playing)}</span> `;
    if (np.now_playing_transpose !== 0) {
      nowPlayingHtml += `<span class='is-size-6 has-text-success'><b>Key</b>: ${getSemitonesLabel(np.now_playing_transpose)} </span>`;
    }
    $("#now-playing-song").html(nowPlayingHtml);
    $("#now-playing-singer").html(escapeHtml(np.now_playing_user));
    $("#now-playing").fadeIn();
  } else {
    $("#now-playing").fadeOut();
  }
  if (np.up_next) {
    $("#up-next-song").html(escapeHtml(np.up_next));
    $("#up-next-singer").html(escapeHtml(np.next_user));
    $("#up-next").fadeIn();
  } else {
    $("#up-next").fadeOut();
  }

  updateScanPrompts();

  // Update bg music and video state
  if (np.now_playing || np.up_next) {
    idleTime = 0;
  }
  updateBackgroundMediaState();

  const video = getVideoPlayer();

  // Setup ASS subtitle file if found
  const subtitleUrl = np.now_playing_subtitle_url;
  if (octopusInstance) {
    octopusInstance.dispose();
    octopusInstance = null;
  }
  if (subtitleUrl && video) {
    const options = {
      video: video,
      subUrl: subtitleUrl,
      fonts: [
        withBasePath("/static/fonts/Arial.ttf"),
        withBasePath("/static/fonts/DroidSansFallback.ttf"),
      ],
      debug: true,
      workerUrl: withBasePath("/static/js/subtitles-octopus-worker.js")
    };
    try {
      octopusInstance = new SubtitlesOctopus(options);
      if (uiScale) {
        // Find the canvas created by SubtitlesOctopus (sibling of the video)
        const canvas = video.parentNode.querySelector('canvas');
        if (canvas) {
          canvas.style.transform = `scale(${uiScale})`;
          canvas.style.transformOrigin = 'bottom center';
        }
      }
    } catch (e) { console.error(e); }
  }

  if (np.now_playing_url && np.now_playing_url !== currentVideoUrl) {
    currentVideoUrl = np.now_playing_url;
    const streamUrl = np.now_playing_url;
    clearVideoSource(video);
    $("#video-source").attr("src", streamUrl);

    let playbackAttempted = false;
    const beginPlayback = () => {
      if (playbackAttempted) return;
      playbackAttempted = true;
      // Seek only once playback has actually begun. Checking readiness straight
      // after calling play() always failed -- the promise hadn't resolved yet --
      // so a screen opened mid-song silently started from the beginning and only
      // caught up when the master's next position broadcast arrived.
      video.play().then(() => {
        const target = np.now_playing_position;
        if (!target || Math.abs(video.currentTime - target) <= 2) return;
        // Only seek somewhere the stream has actually reached. A song that has
        // just started is still transcoding, so seeking past the end of what
        // exists leaves the element buffering forever instead of playing.
        const seekable = video.seekable;
        const furthest = seekable.length ? seekable.end(seekable.length - 1) : 0;
        if (target > furthest) {
          console.log(`Not seeking to ${target}: only ${furthest}s available yet`);
          return;
        }
        console.log("Syncing to server position:", target);
        video.currentTime = target;
      }).catch(err => {
        console.error('Play failed:', err);
        // Retry once if it was an autoplay block
        setTimeout(() => video.play(), 1000);
      });
    };

    let usingHlsJs = false;
    if (streamUrl.endsWith('.m3u8')) {
      const useNativeHLS = video.canPlayType('application/vnd.apple.mpegurl') && !isChrome && !isEdge && !isMobileSafari;
      if (useNativeHLS) {
        video.src = streamUrl;
      } else {
        usingHlsJs = true;
        if (hlsInstance) { hlsInstance.destroy(); hlsInstance = null; }
        hlsInstance = new Hls({ startPosition: 0 });
        attachHlsErrorRecovery(hlsInstance);

        // hls.js's documented order: attach the media first, load the source
        // once it's attached, and play once the manifest is parsed. Calling
        // loadSource() before attachMedia() means a manifest that parses
        // quickly -- as it does when another screen has already made the
        // server build that playlist -- reaches us before the element has a
        // source, so play() does nothing and the song stalls in silence.
        hlsInstance.on(Hls.Events.MEDIA_ATTACHED, () => {
          console.log("HLS media attached, loading:", streamUrl);
          hlsInstance.loadSource(streamUrl);
        });
        hlsInstance.on(Hls.Events.MANIFEST_PARSED, () => {
          console.log("HLS manifest parsed, starting playback");
          beginPlayback();
        });
        hlsInstance.attachMedia(video);
      }
    }

    // hls.js drives the element through a MediaSource it attaches itself.
    // Calling load() afterwards resets the element and discards that source,
    // which left the next song unable to start on any screen using hls.js.
    if (!usingHlsJs) {
      video.load();
    }
    if (volume !== np.volume) {
      volume = np.volume;
      video.volume = volume;
    }

    const duration = $("#duration");
    if (np.now_playing_duration) {
      duration.text(`/${formatTime(np.now_playing_duration)}`);
      duration.show();
    } else {
      duration.hide();
    }

    $("#video-container").show();

    // hls.js starts from MANIFEST_PARSED, subscribed above before loading.
    if (!usingHlsJs) {
      beginPlayback();
    }

    setTimeout(() => {
      // Two ways a song never gets going: playback started but stalled, or the
      // playlist never arrived so playback was never attempted at all. The
      // second case needs checking explicitly now that hls.js waits for the
      // manifest -- until then the element is simply paused, which the stall
      // check reads as fine.
      const stalled = !isMediaPlaying(video) && !video.paused;
      if (stalled || !playbackAttempted) {
        // Says which of the two it was, so a failure here doesn't have to be
        // diagnosed by guesswork.
        console.warn("Song failed to start", {
          playbackAttempted,
          stalled,
          paused: video.paused,
          readyState: video.readyState,
          currentTime: video.currentTime,
          networkState: video.networkState,
        });
        endSong("failed to start");
      }
    }, playbackStartTimeout);
  }
}

async function loadNowPlaying() {
  const data = await $.get(withBasePath("/now_playing"));
  handleNowPlayingUpdate(JSON.parse(data));
}

const setupOverlayMenus = () => {
  if (PikaraokeConfig.hideOverlay) {
    $('#bottom-container').hide();
    $('#top-container').hide();
  }
  $("#menu a").fadeOut(); // start hidden
  const triggerInactivity = () => {
    mouseTimer = null;
    document.body.style.cursor = 'none';
    cursorVisible = false;
    $("#menu a").fadeOut();
    if (PikaraokeConfig.showSplashClock) {
      setTimeout(() => {
        if (!cursorVisible) $("#clock").fadeIn();
      }, 1000);
    }
    menuButtonVisible = false;
  };

  document.onmousemove = function () {
    if (mouseTimer) window.clearTimeout(mouseTimer);
    if (!cursorVisible) {
      document.body.style.cursor = 'default';
      cursorVisible = true;
    }
    if (!menuButtonVisible) {
      $("#menu a").fadeIn();
      $("#clock").hide();
      menuButtonVisible = true;
    }
    mouseTimer = window.setTimeout(triggerInactivity, 5000);
  };

  // Set initial state to hidden
  triggerInactivity();
  $('#menu a').click(function () {
    if (showMenu) {
      $('#menu-container').hide();
      $('#menu-container iframe').attr('src', '');
      showMenu = false;
    } else {
      // The menu is the home page in a frame; it asks for a name itself if needed.
      $("#menu-container").show();
      $("#menu-container iframe").attr("src", withBasePath("/"));
      showMenu = true;
    }
  });
  $('#menu-background').click(function () {
    if (showMenu) {
      $(".navbar-burger").click();
    }
  });
}

const setupVideoPlayer = () => {
  $('#video-container').hide();
  const video = getVideoPlayer();
  video.addEventListener("play", () => {
    $("#video-container").show();
    // Deliberately not gated on isMaster. start_song is idempotent, and if any
    // screen is playing then the song is playing -- gating it meant a stale
    // master could leave nobody able to report it, and every song would time
    // out and skip. Ending a song stays master-only.
    setTimeout(() => { socket.emit("start_song") }, 1200);
  });

  // Master reports playback position to server
  setInterval(() => {
    if (isMaster && isMediaPlaying(video)) {
      socket.emit("playback_position", video.currentTime);
    }
  }, 1000);

  video.addEventListener("ended", () => { endSong("complete", true); });
  video.addEventListener("timeupdate", (e) => { $("#current").text(formatTime(video.currentTime)); });
  $("#video source")[0].addEventListener("error", (e) => {
    if (isMediaPlaying(video)) {
      endSong("error while playing");
    }
  });
  window.addEventListener(
    'beforeunload',
    function (event) {
      if (isMediaPlaying(video)) {
        endSong("splash screen closed");
      }
    },
    true
  );
}

const setupBackgroundMusicPlayer = () => {
  $.get(withBasePath("/bg_playlist"), function (data) {
    if (data) bg_playlist = data;
  });
  const bgMusic = getBackgroundMusicPlayer();
  bgMusic.addEventListener("ended", async () => {
    bgMusic.setAttribute('src', getNextBgMusicSong());
    await bgMusic.load();
    await bgMusic.play();
  });
}

const recapPollIntervalMs = 60000;

const updateRecapTeaser = () => {
  $.getJSON(PikaraokeConfig.recapSummaryUrl, function (data) {
    if (!data.active) {
      $("#recap-teaser").hide();
      return;
    }
    let text = `${data.play_count} ${PikaraokeConfig.translations.songsTonight}`;
    if (data.top_singer) {
      text += ` · ${PikaraokeConfig.translations.mvpLabel}: ${data.top_singer}`;
    }
    $("#recap-teaser-text").text(text);
    $("#recap-teaser").show();
  }).fail(() => {});
};

const setupRecapTeaser = () => {
  updateRecapTeaser();
  setInterval(updateRecapTeaser, recapPollIntervalMs);
};

const handleUnsupportedBrowser = () => {
  if (!isSupportedBrowser) {
    let modalContents = document.getElementById("permissions-modal-content");
    let warningMessage = document.createElement("p");
    warningMessage.classList.add("notification", "is-warning");
    warningMessage.innerHTML =
      PikaraokeConfig.translations.unsupportedBrowser;
    modalContents.prepend(warningMessage);
  }
}

const startClock = () => {
  if (clockIntervalId) return;
  const update = () => {
    const el = document.getElementById('clock');
    if (el) el.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: true });
  };
  update();
  clockIntervalId = setInterval(update, 1000);
}

const stopClock = () => {
  if (!clockIntervalId) return;
  clearInterval(clockIntervalId);
  clockIntervalId = null;
}

const toggleBGMedia = (configKey, playFn, disabled) => {
  PikaraokeConfig[configKey] = disabled;
  disabled ? playFn(false) : shouldBackgroundMediaPlay() && playFn(true);
};

const PREFERENCE_EFFECTS = {
  disable_bg_video:    (v) => toggleBGMedia("disableBgVideo", playBGVideo, v),
  disable_bg_music:    (v) => toggleBGMedia("disableBgMusic", playBGMusic, v),
  disable_score:       (v) => { PikaraokeConfig.disableScore = v; },
  show_splash_clock:   (v) => {
    PikaraokeConfig.showSplashClock = v;
    v ? startClock() : (stopClock(), $("#clock").hide());
  },
  hide_overlay:        (v) => {
    PikaraokeConfig.hideOverlay = v;
    $("#bottom-container, #top-container").toggle(!v);
    updateScanPrompts();
  },
  hide_url:            (v) => {
    PikaraokeConfig.hideUrl = v;
    $("#qr-code, #screensaver-qr").toggle(!v);
    updateScanPrompts();
  },
  bg_music_volume:     (v) => {
    PikaraokeConfig.bgMusicVolume = v;
    const player = getBackgroundMusicPlayer();
    if (isMediaPlaying(player)) $(player).animate({ volume: v }, 1000);
  },
  screensaver_timeout: (v) => {
    screensaverTimeoutSeconds = v;
    PikaraokeConfig.screensaverTimeout = v;
  },
};

const parsePreferenceValue = (value) => {
  if (typeof value !== "string") return value;
  if (value === "True") return true;
  if (value === "False") return false;
  const num = Number(value);
  return !isNaN(num) && value.trim() !== "" ? num : value;
};

const applyPreferenceUpdate = (data) => {
  const effect = PREFERENCE_EFFECTS[data.key];
  if (effect) effect(parsePreferenceValue(data.value));
};

const applyPreferencesReset = (defaults) => {
  Object.entries(defaults).forEach(([key, value]) => applyPreferenceUpdate({ key, value }));
};

const setupSocketEvents = () => {
  socket.on('connect', () => {
    console.log('Socket connected');
    socket.emit("register_splash");
  });
  socket.on('splash_role', (role) => {
    isMaster = (role === "master");
    console.log("Splash role assigned:", role, isMaster ? "(Master active)" : "(Slave active - read-only)");
  });
  socket.on('connect_error', (error) => {
    console.error('Connection error:', error);
    flashNotification(PikaraokeConfig.translations.socketConnectionLost, "is-danger");
  });
  socket.on('disconnect', (reason) => {
    console.warn('Socket disconnected:', reason);
    flashNotification(PikaraokeConfig.translations.socketConnectionLost, "is-danger");
  });
  socket.on('pause', () => {
    const video = getVideoPlayer();
    const currVolume = video.volume;
    if (!video.paused) {
      $(video).animate({ volume: 0 }, 1000, () => {
        video.pause();
        video.volume = currVolume;
      });
    }
  });
  socket.on('play', () => {
    const video = getVideoPlayer();
    const currVolume = video.volume;
    if (video.paused) {
      video.play();
      video.volume = 0;
      $(video).animate({ volume: currVolume }, 1000);
    }
  });
  socket.on('skip', (reason) => {
    const video = getVideoPlayer();
    const currVolume = video.volume;
    if (isMediaPlaying(video)) {
      $(video).animate({ volume: 0 }, 1000, () => {
        video.pause();
        video.volume = currVolume;
        hideVideo();
      });
    } else {
      video.pause();
      hideVideo();
    }
  });
  socket.on('volume', (val) => {
    const video = getVideoPlayer();
    if (val === "up") {
      video.volume = Math.min(1, video.volume + 0.1);
    } else if (val === "down") {
      video.volume = Math.max(0, video.volume - 0.1);
    } else {
      video.volume = val;
    }
  });
  socket.on('restart', () => {
    const video = getVideoPlayer();
    video.currentTime = 0;
    if (video.paused) video.play();
  });
  socket.on("notification", (data) => {
    const notification = data.split("::");
    const message = notification[0];
    const categoryClass = notification.length > 1 ? notification[1] : "is-primary";
    flashNotification(message, categoryClass);
    if (isMaster) {
      socket.emit("clear_notification");
    }
  });
  socket.on("now_playing", handleNowPlayingUpdate);
  socket.on("preferences_update", applyPreferenceUpdate);
  socket.on("preferences_reset", applyPreferencesReset);
  socket.on("score_phrases_update", (phrases) => { scoreReviews = phrases; });

  socket.on("seek", (position) => {
    const video = getVideoPlayer();
    if (!video || !isMediaPlaying(video)) return;
    // Clamp to what this screen has actually got. With the whole song
    // transcoded up front that's the full duration; while it's still
    // transcoding it isn't, and seeking past the end of real data is what
    // leaves the element buffering instead of playing.
    const seekable = video.seekable;
    const furthest = seekable.length ? seekable.end(seekable.length - 1) : 0;
    const target = Math.min(position, Math.max(0, furthest - 0.5));
    if (target < position) {
      console.log(`Seek to ${position}s clamped to ${target.toFixed(1)}s (transcoded so far)`);
    } else {
      console.log("Seeking to", target);
    }
    video.currentTime = target;
    // Followers would otherwise fight this with their own drift correction
    // on the master's next position report, a second later.
    driftStrikes = 0;
  });

  socket.on("playback_position", (position) => {
    if (isMaster) return;
    const video = getVideoPlayer();
    if (!isMediaPlaying(video)) return;

    // Acted on the moment it arrives, so the only staleness is one-way network
    // transit -- tens of milliseconds, comfortably inside the tolerance below.
    const drift = Math.abs(video.currentTime - position);

    if (drift <= SYNC_TOLERANCE_SECONDS) {
      driftStrikes = 0;
      return;
    }

    // Two consecutive readings before acting, so a single jittery sample over
    // a flaky link doesn't cause a pointless and visible jump.
    driftStrikes += 1;
    if (driftStrikes < SYNC_STRIKES_BEFORE_SEEK) return;

    driftStrikes = 0;
    console.log(`Slave drifting ${drift.toFixed(2)}s, syncing to:`, position);
    video.currentTime = position;
  });
}

const handleSocketRecovery = () => {
  // A socket may disconnect if the tab is backgrounded for a while
  // Reconnect and configure event listeners when tab becomes visible again
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === 'visible') {
      autoplayConfirmed && loadNowPlaying();
      if (!socket.connected) {
        socket = io({ path: window.pikaraokeConfig.socketioPath });
        setupSocketEvents();
      }
    }
  });
}

const setupUIScaling = () => {
  const urlParams = new URLSearchParams(window.location.search);
  const rawScale = urlParams.get('scale');
  if (!rawScale) return;
  uiScale = parseFloat(rawScale) || 1;

  // The idle QR screen and the screensaver card are sized to the screen
  // already, so they're left out: scaling them on top pushes them off the edges.
  const scaleTargets = [
    { selector: '#logo-container img.logo', origin: null },
    { selector: '#top-container', origin: 'top right' },
    { selector: '#ap-container', origin: 'top left' },
    { selector: '#qr-code', origin: 'bottom left' },
    { selector: '#up-next', origin: 'bottom right' },
    { selector: '#up-next-empty', origin: 'bottom right' },
    { selector: '#your-score-text', origin: null },
    { selector: '#score-number-text', origin: null },
    { selector: '#score-review-text', origin: null },
    { selector: '#splash-notification', origin: 'top left' },
    { selector: '#clock', origin: 'top left' },
  ];

  scaleTargets.forEach(({ selector, origin }) => {
    const el = document.querySelector(selector);
    if (el) {
      el.style.transform = `scale(${uiScale})`;
      if (origin) el.style.transformOrigin = origin;
    }
  });
}

// Document ready procedures

$(function () {
  // Setup various features and listeners
  setupUIScaling();
  if (PikaraokeConfig.showSplashClock) startClock();
  setupScreensaver();
  setupOverlayMenus();
  setupVideoPlayer();
  setupBackgroundMusicPlayer();
  setupRecapTeaser();
  updateScanPrompts();

  // Handle browser compatibility
  handleUnsupportedBrowser();
  testAutoplayCapability();
});


// Setup sockets and recovery outside of document ready to prevent race conditions
setupSocketEvents();
handleSocketRecovery();

// Fallback: if socket connected before listeners were attached, register now
if (socket.connected) {
  console.log('Socket already connected, registering splash...');
  socket.emit("register_splash");
}
