"""Deterministic control/lifecycle fixtures; actual codecs are tested separately."""
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect


ASSETS = Path(__file__).resolve().parents[2] / "assets"
pytestmark = [pytest.mark.browser, pytest.mark.baseline]


@pytest.fixture
def player_page(regression_browser, browser_viewport):
    context = regression_browser.new_context(viewport=browser_viewport, has_touch=True)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_content('''<html lang="en"><meta name="viewport" content="width=device-width">
      <button id="play-button">Open playback</button><input id="outside" aria-label="Search">
      <div class="media-layout"><div id="player-container" class="player-box"><video playsinline></video></div></div>
      <div id="torrent-status" hidden></div><div id="audio-wrapper">
      <select id="audio-select"><option value="1">English</option><option value="2">Spanish</option></select></div>
      <select id="source-select"><option value="0">Fixture source</option></select>
      <div id="subtitle-list"><button class="source-item"><strong>English captions</strong></button></div>
      <div id="subtitle-sync-controls"></div>
    </html>''')
    page.add_style_tag(path=ASSETS / "css/app.css")
    page.add_style_tag(path=ASSETS / "css/ui-extras.css")
    page.add_script_tag(path=ASSETS / "js/shell.js")
    page.add_script_tag(path=ASSETS / "js/local-player.js")
    page.add_script_tag(path=ASSETS / "js/custom-player.js")
    page.add_script_tag(path=ASSETS / "js/playback-history.js")
    page.add_script_tag(content=(ASSETS / "js/media_detail.js").read_text().replace(
        'document.addEventListener("DOMContentLoaded", boot);', ''))
    page.evaluate('''() => {
      window.video = document.querySelector('video'); window.seeks = [];
      window.duration = 100; window.paused = true; window.playCalls = 0;
      Object.defineProperties(video, {
        duration: {get: () => window.duration}, paused: {get: () => window.paused},
        ended: {get: () => false}
      });
      video.play = async () => { window.playCalls++; window.paused = false; video.dispatchEvent(new Event('play')); };
      video.pause = () => { window.paused = true; video.dispatchEvent(new Event('pause')); };
      document.querySelector('#play-button').focus();
      // boot() is intentionally disabled in this fixture. Bind the native
      // fullscreen synchronization that boot() registers in production;
      // Firefox consumes Escape itself instead of delivering it to handleKey.
      document.addEventListener('fullscreenchange', _onFsChange);
      document.addEventListener('webkitfullscreenchange', _onFsChange);
      window.init = () => SVInitCustomPlayer(video, document.querySelector('#player-container'), {
        title: '<img src=x onerror="window.titleInjected=true">', duration: 100,
        onSeek: value => seeks.push(value)
      });
      init();
    }''')
    try:
        yield page
    finally:
        context.close()
        assert not errors, errors


def test_offset_seek_and_accessible_controls(player_page):
    page = player_page
    page.evaluate("duration = 70; video.dataset.playbackOffset = '30'; video.currentTime = 5; video.dispatchEvent(new Event('timeupdate'))")
    expect(page.locator("#sv-seek")).to_have_value("35")
    expect(page.locator("#sv-time-remaining")).to_have_text("-1:05")
    expect(page.locator("#sv-seek")).to_have_attribute("aria-label", "Seek")
    expect(page.locator("#sv-volume")).to_have_attribute("aria-label", "Volume")
    assert not page.evaluate("!!window.titleInjected")
    assert page.locator(".sv-player__title img").count() == 0
    page.locator("#sv-forward").click()
    assert page.evaluate("seeks") == [45]


def test_play_pause_and_mute_icons_follow_media_state(player_page):
    page = player_page
    page.locator("#sv-play").click()
    expect(page.locator("#sv-play")).to_have_attribute("aria-label", "Pause")
    expect(page.locator("#sv-icon-play")).to_be_hidden()
    expect(page.locator("#sv-icon-pause")).to_be_visible()
    page.locator("#sv-play").click()
    expect(page.locator("#sv-icon-play")).to_be_visible()
    expect(page.locator("#sv-icon-pause")).to_be_hidden()
    page.locator("#sv-mute").click()
    expect(page.locator("#sv-icon-vol")).to_be_hidden()
    expect(page.locator("#sv-icon-mute")).to_be_visible()
    page.locator("#sv-mute").click()
    expect(page.locator("#sv-icon-vol")).to_be_visible()
    expect(page.locator("#sv-icon-mute")).to_be_hidden()
    page.evaluate("video.volume = 0")
    page.locator("#sv-mute").click()
    assert page.evaluate("!video.muted && video.volume > 0")


def test_timeline_paints_elapsed_and_remaining_track(player_page):
    page = player_page
    page.evaluate("video.currentTime = 35; video.dispatchEvent(new Event('timeupdate'))")
    seek = page.locator("#sv-seek")
    expect(seek).to_have_value("35")
    expect(seek).to_have_css("background-image", re.compile(r"linear-gradient.*35%"))
    assert seek.bounding_box()["height"] >= 28


def test_fragment_duration_does_not_replace_the_full_movie_duration(player_page):
    player_page.evaluate("duration = 2; video.currentTime = 1; video.dispatchEvent(new Event('durationchange'))")
    expect(player_page.locator('#sv-seek')).to_have_value('1')
    expect(player_page.locator('#sv-time-remaining')).to_have_text('-1:39')


def test_custom_controls_leave_managed_local_playback_recovery_to_its_owner(player_page):
    page = player_page
    page.clock.install()
    page.evaluate("init(); video._playbackRequest = {}; video.play(); video.currentTime = 10; video.dispatchEvent(new Event('timeupdate'))")
    page.clock.fast_forward(5000)
    assert page.evaluate('video.currentTime') == 10
    assert page.evaluate('seeks') == []


def test_playback_speed_menu_updates_video_and_survives_player_reinitialization(player_page):
    page = player_page
    page.get_by_role('button', name='Playback speed', exact=True).click()
    page.get_by_role('button', name='1.5×', exact=True).click()
    assert page.evaluate('video.playbackRate') == 1.5
    assert page.evaluate('video.defaultPlaybackRate') == 1.5
    page.evaluate('init()')
    page.get_by_role('button', name='Playback speed', exact=True).click()
    expect(page.get_by_role('button', name='1.5×', exact=True)).to_have_attribute('aria-pressed', 'true')


def test_picture_in_picture_is_only_exposed_when_supported(player_page):
    page = player_page
    page.evaluate('''() => {
      Object.defineProperty(document, 'pictureInPictureEnabled', {configurable:true, value:true});
      window.pipCalls = 0;
      video.requestPictureInPicture = async () => { window.pipCalls++; };
      init();
    }''')
    page.get_by_role('button', name='Picture in picture', exact=True).click()
    assert page.evaluate('pipCalls') == 1
    page.evaluate('''() => {
      Object.defineProperty(document, 'pictureInPictureEnabled', {configurable:true, value:false});
      init();
    }''')
    expect(page.locator('#sv-pip')).to_be_hidden()


@pytest.mark.parametrize("resume_from", ["playing", "paused", "buffering"])
def test_mouse_inactivity_hides_controls_and_keyboard_restores_them(player_page, resume_from):
    page = player_page
    page.clock.install()
    if resume_from != "paused":
        page.locator("#sv-play").click()
    page.locator("#player-container").dispatch_event("pointermove", {"pointerType": "mouse"})
    if resume_from == "buffering":
        page.evaluate("video.dispatchEvent(new Event('waiting'))")
    if resume_from != "playing":
        page.clock.fast_forward(4000)
        expect(page.locator(".sv-player")).to_have_css("opacity", "1")
        page.evaluate("video.play(); video.dispatchEvent(new Event('playing'))")
    page.clock.fast_forward(4000)
    expect(page.locator(".sv-player")).to_have_css("opacity", "0")
    expect(page.locator("#player-container")).to_have_css("cursor", "none")
    page.keyboard.press("k")
    expect(page.locator(".sv-player")).to_have_css("opacity", "1")
    assert page.evaluate("video.paused")
    page.locator("#sv-play").press("Space")
    page.clock.fast_forward(4000)
    expect(page.locator(".sv-player")).to_have_css("opacity", "1")


def test_focus_remote_native_ranges_and_shortcut_ownership(player_page):
    page = player_page
    play = page.locator("#sv-play")
    play.focus()
    play.press("ArrowRight")
    expect(page.locator("#sv-rewind")).to_be_focused()
    assert page.evaluate("seeks") == []
    page.locator("#sv-rewind").press("Enter")
    assert page.evaluate("seeks") == [0]
    play.focus()
    play.press("Space")
    assert page.evaluate("playCalls") == 1
    play.press("Control+f")
    assert not page.locator("#player-container").evaluate("el => el.classList.contains('player-box--pseudo-fs')")
    page.locator("#outside").focus()
    page.keyboard.press("k")
    assert page.evaluate("playCalls") == 1
    seek = page.locator("#sv-seek")
    seek.focus()
    seek.press("ArrowRight")
    assert len(page.evaluate("seeks")) == 2
    expect(seek).to_be_focused()
    volume = page.locator("#sv-volume")
    volume.focus()
    volume.press("ArrowLeft")
    assert page.evaluate("video.volume") < 1
    volume.press("Tab")
    assert not volume.evaluate("el => el === document.activeElement"), "Tab must leave the slider"


def test_buffer_error_and_focus_remain_visible(player_page):
    page = player_page
    page.clock.install()
    page.locator("#sv-play").focus()
    page.evaluate("video.play(); video.dispatchEvent(new Event('waiting'))")
    expect(page.get_by_role("status")).to_have_text("Buffering…")
    page.clock.fast_forward(4000)
    expect(page.locator(".sv-player")).to_have_css("opacity", "1")
    page.evaluate("video.dispatchEvent(new Event('playing'))")
    expect(page.get_by_role("status")).to_be_hidden()
    page.evaluate("video.dispatchEvent(new Event('error'))")
    expect(page.get_by_role("status")).to_contain_text("unavailable")
    expect(page.locator(".sv-player")).to_have_css("opacity", "1")


def test_remote_menus_restore_focus_and_skip_unrelated_mutations(player_page):
    page = player_page
    button = page.locator("#sv-audio-btn")
    button.focus()
    button.press("Enter")
    expect(button).to_have_attribute("aria-expanded", "true")
    first = page.locator("#sv-audio-menu button").first
    expect(first).to_be_focused()
    first.press("ArrowDown")
    second = page.locator("#sv-audio-menu button").nth(1)
    expect(second).to_be_focused()
    second.press("Enter")
    assert page.locator("#audio-select").input_value() == "2"
    expect(button).to_be_focused()
    button.press("Enter")
    page.evaluate("document.querySelector('#subtitle-list').style.color = 'red'")
    expect(second).to_be_focused()
    page.keyboard.press("Escape")
    expect(button).to_be_focused()
    assert page.locator("video").count() == 1


def test_clicking_sidebar_closes_the_menu_and_restores_control_autohide(player_page):
    page = player_page
    page.clock.install()
    page.evaluate('video._playbackRequest = {}')
    page.locator('#sv-play').click()
    page.locator('#sv-sub-btn').click()
    page.clock.fast_forward(4000)
    expect(page.locator('.sv-player')).to_have_css('opacity', '1')
    page.locator('#outside').click()
    expect(page.locator('#sv-sub-menu')).to_be_hidden()
    page.clock.fast_forward(4000)
    expect(page.locator('.sv-player')).to_have_css('opacity', '0')


def test_reinitialize_and_leave_release_resources(player_page):
    page = player_page
    page.clock.install()
    page.evaluate("for (let i = 0; i < 4; i++) init();")
    page.locator("#sv-play").focus()
    page.keyboard.press("k")
    assert page.evaluate("playCalls") == 1, "Only the active player's listener should respond"
    page.evaluate("window.destroyed = []; state.hls = {destroy: () => destroyed.push('hls')}; state.wtClient = {destroy: () => destroyed.push('torrent')};")
    page.locator("#sv-back").click()
    assert page.evaluate("destroyed") == ["hls", "torrent"]
    assert page.evaluate("paused")
    assert page.locator("video").count() == 0
    expect(page.locator("#play-button")).to_be_focused()
    page.clock.fast_forward(60000)
    assert not page.locator("#player-container").evaluate("el => el.classList.contains('sv-active')")


def test_touch_orientation_fullscreen_and_remote_back(player_page):
    page = player_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#sv-play").tap()
    assert page.evaluate("playCalls") == 1
    # Emulate mobile browsers rejecting native fullscreen; Chromium cannot
    # resize its native fullscreen window through the viewport API.
    page.evaluate("() => { document.querySelector('#player-container').requestFullscreen = () => Promise.reject(new Error('Unsupported')); }")
    page.locator("#sv-fullscreen").tap()
    expect(page.locator("#player-container")).to_have_class(re.compile("player-box--pseudo-fs"))
    page.set_viewport_size({"width": 844, "height": 390})
    page.evaluate("window.dispatchEvent(new Event('orientationchange'))")
    expect(page.locator("#sv-play")).to_be_visible()
    assert page.evaluate("video.currentTime") == 0
    page.locator("#sv-play").focus()
    page.evaluate("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'GoBack', bubbles: true}))")
    assert not page.locator("#player-container").evaluate("el => el.classList.contains('player-box--pseudo-fs')")
    assert page.locator("video").count() == 1
    page.evaluate("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'GoBack', bubbles: true}))")
    assert page.locator("video").count() == 0
    expect(page.locator("#play-button")).to_be_focused()


def test_pagehide_stops_direct_playback(player_page):
    page = player_page
    page.evaluate("video.play(); window.dispatchEvent(new Event('pagehide'))")
    assert page.evaluate("paused")


def test_native_fullscreen_keeps_controls_and_exits_before_player(player_page):
    page = player_page
    page.locator("#sv-fullscreen").click()
    page.wait_for_function("document.fullscreenElement === document.querySelector('#player-container')")
    expect(page.locator("#sv-fullscreen")).to_have_attribute("aria-label", "Exit fullscreen")
    page.locator("#sv-play").focus()
    page.keyboard.press("Escape")
    page.wait_for_function("!document.fullscreenElement")
    expect(page.locator("#sv-fullscreen")).to_have_attribute("aria-label", "Fullscreen")
    assert page.locator("video").count() == 1


def test_fullscreen_exit_restores_focus_and_closed_player_can_reopen(player_page):
    page = player_page
    page.evaluate("() => { document.querySelector('#player-container').requestFullscreen = () => Promise.reject(new Error('Unsupported')); }")
    page.locator("#sv-fullscreen").click()
    page.locator("#pseudo-fs-exit").click()
    expect(page.locator("#sv-fullscreen")).to_be_focused()
    page.evaluate("playCurrentItem = () => { window.reopened = true; }")
    page.locator("#sv-back").click()
    page.locator("#player-container").get_by_role("button", name="Play", exact=True).click()
    assert page.evaluate("!!window.reopened")


def test_shared_search_shortcut_can_open_a_visible_dialog_from_fullscreen(player_page):
    page = player_page
    page.evaluate('''() => {
      document.querySelector('#player-container').requestFullscreen = () => Promise.reject(new Error('Unsupported'));
      const dialog = document.createElement('div');
      dialog.id = 'search-dialog'; dialog.hidden = true;
      dialog.setAttribute('role', 'dialog'); dialog.setAttribute('aria-label', 'Search');
      dialog.innerHTML = '<input aria-label="Search query">'; document.body.appendChild(dialog);
      document.addEventListener('keydown', event => {
        if (event.ctrlKey && event.key.toLowerCase() === 'f') {
          event.preventDefault(); SVShell.open(dialog);
        }
      });
    }''')
    page.locator("#sv-fullscreen").click()
    page.locator("#sv-play").focus()
    page.keyboard.press("Control+f")
    assert not page.locator("#player-container").evaluate("el => el.classList.contains('player-box--pseudo-fs')")
    expect(page.get_by_role("dialog", name="Search")).to_be_visible()
    expect(page.get_by_role("textbox", name="Search query")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.locator("#sv-play")).to_be_focused()
    assert page.locator("video").count() == 1


def test_fatal_hls_errors_offer_bounded_recovery_and_feedback(player_page):
    page = player_page
    page.evaluate('''() => {
      window.Hls = class {
        static isSupported() { return true; }
        static Events = {MANIFEST_PARSED: 'manifest', AUDIO_TRACKS_UPDATED: 'audio', ERROR: 'error'};
        static ErrorTypes = {NETWORK_ERROR: 'network', MEDIA_ERROR: 'media'};
        constructor() { window.hls = this; this.handlers = {}; this.network = 0; this.media = 0; }
        on(event, handler) { this.handlers[event] = handler; }
        loadSource() {} attachMedia() {} destroy() {}
        startLoad() { this.network++; } recoverMediaError() { this.media++; }
      };
      loadSource({type: 'hls', url: '/fixture.m3u8'});
      hls.handlers.error(null, {fatal: true, type: 'network'});
      hls.handlers.error(null, {fatal: true, type: 'media'});
      hls.handlers.error(null, {fatal: true, type: 'media'});
    }''')
    assert page.evaluate("[hls.network, hls.media]") == [1, 1]
    expect(page.get_by_role("status")).to_contain_text("unavailable")


@pytest.mark.parametrize("network_idle", [False, True])
def test_streaming_playback_waits_for_reserve_while_browser_is_fetching(player_page, network_idle):
    page = player_page
    page.clock.install()
    page.evaluate('''async () => {
        video.load = () => {};
        Object.defineProperty(video, 'src', {set() {}});
        window.bufferedAhead = 2;
        window.networkState = 2;
        Object.defineProperty(video, 'networkState', {get: () => networkState});
        Object.defineProperty(video, 'readyState', {get: () => 3});
        window.fetch = async () => ({ok: true, json: async () => ({
            mode: 'stream', offset: 0, duration_seconds: 100, url: 'https://streamvault.test/fixture.mp4'
        })});
        Object.defineProperty(video, 'buffered', {get: () => ({length: 1, start: () => 0, end: () => bufferedAhead})});
        await SVLocalPlayback.open(video, {relative_path: 'fixture.mkv'});
        video.dispatchEvent(new Event('loadedmetadata'));
    }''')
    assert page.evaluate('playCalls') == 0
    page.evaluate('networkState = 1' if network_idle else 'bufferedAhead = 2.5')
    page.clock.fast_forward(200)
    assert page.evaluate('playCalls') == 1


def test_slow_conversion_keeps_its_request_while_the_buffer_grows(player_page):
    page = player_page
    page.clock.install()
    page.evaluate('''async () => {
        video.load = () => {};
        Object.defineProperty(video, 'src', {set() {}});
        window.bufferedAhead = .5;
        window.conversionsOpened = 0;
        window.fetch = async () => {
            conversionsOpened++;
            return {ok: true, json: async () => ({mode: 'stream', offset: 0,
                duration_seconds: 100, url: 'https://streamvault.test/fixture.mp4'})};
        };
        Object.defineProperty(video, 'buffered', {get: () => ({length: 1, start: () => 0, end: () => bufferedAhead})});
        await SVLocalPlayback.open(video, {relative_path: 'Show.S01E02.mkv'});
        video.dispatchEvent(new Event('loadedmetadata'));
    }''')
    for ahead in (0.8, 1.1, 1.8):
        page.clock.run_for(12_000)
        assert page.evaluate('[conversionsOpened, playCalls]') == [1, 0]
        page.evaluate('value => { bufferedAhead = value; video.dispatchEvent(new Event("progress")); }', ahead)
    page.evaluate('bufferedAhead = 3')
    page.clock.run_for(250)
    assert page.evaluate('[conversionsOpened, playCalls]') == [1, 1]


def test_timeline_holds_latest_seek_and_pause_while_server_prepares_it(player_page):
    page = player_page
    page.evaluate('''() => {
      const source = {relative_path: 'fixture.mkv', duration_seconds: 100};
      video.load = () => { video.currentTime = 0; };
      Object.defineProperty(video, 'src', {set() {}});
      window.pendingSeeks = [];
      window.fetch = (url, {signal}) => new Promise(resolve => {
        pendingSeeks.push({resolve, signal});
      });
      SVInitCustomPlayer(video, document.querySelector('#player-container'), {
        duration: 100, onSeek: start => SVLocalPlayback.seek(video, source, {start}),
      });
      video.play();
    }''')
    timeline = page.locator('#sv-seek')
    timeline.fill('80')
    timeline.fill('25')
    expect(timeline).to_have_value('25')
    expect(page.locator('#sv-time-current')).to_have_text('0:25')
    assert page.evaluate('pendingSeeks.length === 2 && pendingSeeks[0].signal.aborted')
    page.get_by_role('button', name='Pause', exact=True).click()
    page.evaluate('''() => pendingSeeks[1].resolve({ok: true, json: async () => ({
      mode: 'stream', offset: 25, duration_seconds: 100, url: '/fixture.mp4'
    })})''')
    page.wait_for_function("video.dataset.playbackOffset === '25'")
    page.evaluate("video.dispatchEvent(new Event('loadedmetadata'))")
    expect(timeline).to_have_value('25')
    assert page.evaluate('video.paused && playCalls === 1')


def test_async_local_seek_errors_and_stale_requests(player_page):
    page = player_page
    page.evaluate('''async () => {
      window.fetch = async () => ({ok: false, json: async () => ({detail: 'Fixture playback unavailable'})});
      video._svCleanup();
      SVInitCustomPlayer(video, document.querySelector('#player-container'), {
        duration: 100, onSeek: target => SVLocalPlayback.open(video, {relative_path: 'fixture.mkv'}, {start: target})
      });
    }''')
    page.locator("#sv-forward").click()
    expect(page.get_by_role("status")).to_have_text("Fixture playback unavailable")


def test_subtitles_select_off_and_shortcuts_stay_inside_player(player_page):
    page = player_page
    page.evaluate('''() => {
      window.showToast = () => {};
      const item = {play_url: 'data:text/vtt,WEBVTT', language: 'English'};
      state.remoteSubtitles = [item];
      const button = document.querySelector('#subtitle-list button');
      button.dataset.subtitleIndex = '0';
      button.onclick = () => activateVideoSubtitle(item, video);
      window.fetch = async () => ({ok: true, text: async () => 'WEBVTT\\n\\n00:00:00.000 --> 00:00:20.000\\nFixture caption\\n'});
    }''')
    page.locator("#sv-sub-btn").click()
    page.locator("#sv-sub-menu button").nth(1).click()
    expect(page.locator("#video-subtitle-overlay")).to_have_text("Fixture caption")
    page.locator("#outside").focus()
    page.keyboard.press("Shift+ArrowRight")
    assert page.evaluate("state.videoSubtitleOffset") == 0
    page.locator("#sv-play").focus()
    page.keyboard.press("Shift+ArrowRight")
    assert page.evaluate("state.videoSubtitleOffset") == .25
    assert page.evaluate("seeks") == []
    page.locator("#sv-sub-menu button").first.click()
    expect(page.locator("#video-subtitle-overlay")).to_be_hidden()
    assert page.evaluate("state._videoSubKeyHandler") is None


def test_subtitle_timing_buttons_work_in_pause_without_seeking_or_losing_focus(player_page):
    page = player_page
    page.evaluate('''() => {
      window.showToast = () => {};
      const item = {play_url: '/timed.vtt', language: 'English'};
      state.remoteSubtitles = [item];
      const button = document.querySelector('#subtitle-list button');
      button.dataset.subtitleIndex = '0';
      button.onclick = () => activateVideoSubtitle(item, video);
      video.currentTime = 9.8;
      window.fetch = async () => ({ok: true, text: async () => 'WEBVTT\\n\\n00:00:10.000 --> 00:00:11.000\\nTimed caption\\n'});
    }''')
    page.evaluate("document.querySelector('#player-container').classList.add('player-box--pseudo-fs')")
    page.locator('#sv-sub-btn').click()
    page.locator('#sv-sub-menu').get_by_role('button', name='English captions', exact=True).click()
    menu = page.locator('#sv-sub-menu')
    timing = menu.get_by_role('group', name='Subtitle synchronization', exact=True)
    expect(timing).to_be_visible()
    earlier = timing.get_by_role('button', name='Show subtitles 0.25 seconds earlier', exact=True)
    earlier.click()
    expect(earlier).to_be_focused()
    expect(timing.locator('[data-subtitle-delay]')).to_have_text('−0.25 s')
    player_box = page.locator('#player-container').bounding_box()
    for button in timing.get_by_role('button').all():
        box = button.bounding_box()
        assert box['width'] >= 44 and box['height'] >= 44
        assert player_box['x'] <= box['x'] < box['x'] + box['width'] <= player_box['x'] + player_box['width']
        assert player_box['y'] <= box['y'] < box['y'] + box['height'] <= player_box['y'] + player_box['height']
    expect(page.locator('#video-subtitle-overlay')).to_have_text('Timed caption')
    assert page.evaluate('video.paused && video.currentTime === 9.8 && seeks.length === 0')
    expect(page.locator('#subtitle-sync-controls [data-subtitle-delay]')).to_have_text('−0.25 s')
    timing.get_by_role('button', name='Reset subtitle timing', exact=True).click()
    expect(page.locator('#video-subtitle-overlay')).to_be_empty()
    expect(timing.locator('[data-subtitle-delay]')).to_have_text('0.00 s')
    page.evaluate("document.querySelector('#player-container').classList.remove('player-box--pseudo-fs')")
    page.locator('#sv-sub-btn').click()
    sidebar = page.locator('#subtitle-sync-controls')
    sidebar.get_by_role('button', name='Show subtitles 0.25 seconds later', exact=True).click()
    expect(sidebar.locator('[data-subtitle-delay]')).to_have_text('+0.25 s')
    assert page.evaluate('state.videoSubtitleOffset') == -.25
    page.locator('#sv-sub-btn').click()
    expect(timing.locator('[data-subtitle-delay]')).to_have_text('+0.25 s')
    menu.get_by_role('button', name='Off', exact=True).click()
    expect(sidebar.get_by_role('group')).to_be_hidden()
    page.locator('#sv-sub-btn').click()
    menu.get_by_role('button', name='English captions', exact=True).click()
    expect(timing.locator('[data-subtitle-delay]')).to_have_text('0.00 s')


def test_fullscreen_menu_keeps_source_quality_and_subtitle_timing_visible(player_page):
    page = player_page
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('''() => {
      const option = document.querySelector('#source-select option');
      option.dataset.name = 'Fixture source'; option.dataset.quality = '1080p';
      const list = document.querySelector('#subtitle-list');
      list.innerHTML = Array.from({length: 16}, (_, i) => `<button class="source-item"><strong>English ${i}</strong><span class="playback-choice__detail">Fixture provider</span><span class="playback-choice__tag">VTT</span></button>`).join('');
      video._svSubtitleSync = {isActive: () => true, getDelay: () => 0, setDelay: () => {}};
      document.querySelector('#player-container').classList.add('player-box--pseudo-fs');
      document.querySelector('#source-select').dispatchEvent(new Event('change'));
    }''')
    page.locator('#sv-source-btn').click()
    expect(page.locator('#sv-source-menu .sv-menu__tag')).to_have_text('1080p')
    page.locator('#sv-sub-btn').click()
    menu = page.locator('#sv-sub-menu')
    expect(menu).to_have_css('animation-name', 'none')
    tracks = menu.locator('.sv-menu__choices')
    expect(tracks.locator('.sv-menu__tag')).to_have_count(16)
    top = menu.locator('.subtitle-sync').bounding_box()['y']
    tracks.evaluate('node => { node.scrollTop = node.scrollHeight; }')
    assert tracks.evaluate('node => node.scrollTop > 0')
    assert abs(menu.locator('.subtitle-sync').bounding_box()['y'] - top) < 1


def test_embed_subtitle_timing_is_adjustable_from_the_sidebar(player_page):
    page = player_page
    page.evaluate('''async () => {
      video._svCleanup();
      document.querySelector('#player-container').innerHTML = '<iframe srcdoc="Fixture embed"></iframe><div id="subtitle-overlay"></div>';
      window.showToast = () => {};
      window.fetch = async () => ({ok: true, text: async () => 'WEBVTT\\n\\n00:00:00.000 --> 00:00:20.000\\nFixture caption\\n'});
      initEmbedSubtitleOverlay();
      await activateEmbedSubtitle({play_url: '/embed.vtt'});
    }''')
    sidebar = page.locator('#subtitle-sync-controls')
    sidebar.get_by_role('button', name='Show subtitles 0.25 seconds later', exact=True).click()
    assert page.evaluate('state.embedSubtitleOffset') == -250
    expect(sidebar.locator('[data-subtitle-delay]')).to_have_text('+0.25 s')
    sidebar.get_by_role('button', name='Reset subtitle timing', exact=True).click()
    assert page.evaluate('state.embedSubtitleOffset') == 0
    page.evaluate('SVStopSubtitles()')
    expect(sidebar.get_by_role('group')).to_be_hidden()


def test_pending_subtitle_does_not_restore_resources_after_close(player_page):
    page = player_page
    page.evaluate('''() => {
      window.showToast = () => {};
      window.fetch = () => new Promise(resolve => { window.resolveSubtitle = resolve; });
      window.pendingSubtitle = activateVideoSubtitle({play_url: '/fixture.vtt', language: 'English'}, video);
      SVDestroyPlayer();
    }''')
    page.evaluate('''async () => {
      resolveSubtitle({ok: true, text: async () => 'WEBVTT\\n\\n00:00:00.000 --> 00:00:20.000\\nFixture caption\\n'});
      await pendingSubtitle;
    }''')
    assert page.locator("#video-subtitle-overlay").count() == 0
    assert page.evaluate("state.videoSubtitles") is None


def test_embed_caption_timing_and_pending_cleanup(player_page):
    page = player_page
    page.evaluate('''async () => {
      video._svCleanup();
      const container = document.querySelector('#player-container');
      container.innerHTML = '<iframe srcdoc="Fixture embed"></iframe><div id="subtitle-overlay"></div>';
      container.tabIndex = 0;
      window.showToast = () => {};
      window.fetch = async () => ({ok: true, text: async () => 'WEBVTT\\n\\n00:00:00.000 --> 00:00:20.000\\nFixture caption\\n'});
      initEmbedSubtitleOverlay();
      await activateEmbedSubtitle({play_url: '/embed.vtt'});
    }''')
    page.locator("#outside").focus()
    page.keyboard.press("ArrowRight")
    assert page.evaluate("state.embedSubtitleOffset") == 0
    page.locator("#player-container").focus()
    page.keyboard.press("ArrowRight")
    assert page.evaluate("state.embedSubtitleOffset") == 500
    page.evaluate('''() => {
      window.fetch = () => new Promise(resolve => {window.resolveSubtitle = resolve;});
      window.pendingSubtitle = activateEmbedSubtitle({play_url: '/late.vtt'});
      SVDestroyPlayer();
    }''')
    page.evaluate('''async () => {
      resolveSubtitle({ok: true, text: async () => 'WEBVTT\\n\\n00:00:00.000 --> 00:00:20.000\\nFixture caption\\n'});
      await pendingSubtitle;
    }''')
    assert page.evaluate("state.embedSubtitles") is None
    assert page.evaluate("state.embedOverlayRaf") is None
    assert page.evaluate("state._embedSubKeyHandler") is None


def test_progress_retries_busy_once_and_prefers_new_position(player_page):
    page = player_page
    page.evaluate("""() => {
        window.samples = [];
        window.fetch = async (_, options) => {
            samples.push(JSON.parse(options.body).progress_seconds);
            return new Response(null, {status: 503, headers: {'Retry-After': '1'}});
        };
        SVPlaybackHistory.send('a', {progress_seconds: 10});
        SVPlaybackHistory.send('b', {progress_seconds: 20});
        setTimeout(() => SVPlaybackHistory.send('b', {progress_seconds: 30}), 100);
    }""")
    page.wait_for_timeout(2400)
    assert page.evaluate('samples') == [10, 20, 10, 30, 30]


def test_rapid_unbuffered_stream_seeks_prepare_only_last_position(player_page):
    page = player_page
    page.clock.install()
    page.evaluate("""async () => {
        video.load = () => { video.currentTime = 0; };
        Object.defineProperty(video, 'src', {set() {}});
        window.starts = [];
        window.source = {duration_seconds: 300, playback_url: '/peer/playback'};
        window.fetch = async url => {
            const start = Number(new URL(url, 'https://node.test').searchParams.get('start'));
            starts.push(start);
            return {ok: true, json: async () => ({mode: 'stream', offset: start,
                duration_seconds: 300, url: '/peer/stream'})};
        };
        await SVLocalPlayback.open(video, source);
        window.jump = () => {
            const start = SVLocalPlayback.currentTime(video) + 10;
            void SVLocalPlayback.seek(video, source, {start});
        };
        jump(); jump(); jump();
    }""")
    assert page.evaluate('SVLocalPlayback.currentTime(video)') == 30
    page.evaluate('SVLocalPlayback.togglePendingPlay(video)')
    page.clock.run_for(300)
    assert page.evaluate('starts') == [0, 30]
    page.evaluate("video.dispatchEvent(new Event('loadedmetadata'))")
    assert page.evaluate('playCalls') == 0
    page.evaluate('jump(); SVLocalPlayback.close(video)')
    page.clock.run_for(300)
    assert page.evaluate('starts') == [0, 30]


def test_playable_partial_reserve_does_not_wait_until_stream_watchdog(player_page):
    page = player_page
    page.clock.install()
    page.evaluate("""async () => {
        video.load = () => {};
        Object.defineProperties(video, {
            src: {set() {}}, networkState: {get: () => 2}, readyState: {get: () => 3},
            buffered: {get: () => ({length: 1, start: () => 0, end: () => 2})}
        });
        window.fetch = async () => ({ok: true, json: async () => ({
            mode: 'stream', offset: 0, duration_seconds: 100, url: '/stream'
        })});
        await SVLocalPlayback.open(video, {relative_path: 'fixture.mkv'});
        video.dispatchEvent(new Event('loadedmetadata'));
    }""")
    page.clock.run_for(6000)
    assert page.evaluate('playCalls') == 0
    page.clock.run_for(2500)
    assert page.evaluate('playCalls') == 1
