"""Route interactions exercised against real templates and offline API responses."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect
from starlette.requests import Request
from shared_templates import templates

pytestmark = pytest.mark.browser
ASSETS = Path(__file__).resolve().parents[2] / 'assets'


@pytest.fixture
def discovery_page(regression_browser, browser_viewport):
    page = regression_browser.new_page(viewport=browser_viewport)
    calls, errors = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    movie = {'id': 7, 'title': 'Example', 'media_type': 'movie', 'poster_path': None}
    payloads = {
        '/api/preferences': {}, '/api/library/favorites': {'items': []},
        '/api/library/history': {'items': []}, '/api/library/progress': {},
        '/api/tmdb/genres/movie': [{'id': 18, 'name': 'Drama'}],
        '/api/tmdb/genres/tv': [], '/api/tmdb/discover/movie': [movie],
        '/api/tmdb/discover/tv': [], '/api/tmdb/search/movie': [],
        '/api/tmdb/movie/7': movie, '/api/tmdb/tv/7': {**movie, 'seasons': [{'season_number': 1}]},
        '/api/tmdb/tv/7/season/1': {'episodes': [{'episode_number': 1, 'name': 'Pilot'}]},
        '/api/downloads/library': {'movies': [], 'series': []},
        '/api/streams/7': {'streams': []}, '/api/local/browse': {'items': []},
    }
    def respond(route):
        url = urlsplit(route.request.url)
        calls.append((url.path, url.query))
        if url.path.startswith('/assets/'):
            asset = ASSETS / url.path.removeprefix('/assets/')
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if url.path in {'/browse', '/portal', '/catalog', '/media/7', '/media/downloaded'}:
            name = {'/browse': 'browse.html', '/portal': 'portal.html', '/catalog': 'catalog.html'}.get(url.path, 'media_detail.html')
            user = SimpleNamespace(is_admin=True, can_download=True)
            request = Request({'type': 'http', 'headers': [(b'cookie', b'lang=en')], 'state': {'user': user}, 'query_string': url.query.encode()})
            params = parse_qs(url.query)
            download = payloads.get('downloaded_movie') if url.path == '/media/downloaded' or 'download' in params else None
            html = templates.get_template(name).render(request=request, tmdb_id='' if url.path == '/media/downloaded' else 7,
                media_type=parse_qs(url.query).get('type', ['movie'])[0], downloaded_movie=download)
            return route.fulfill(content_type='text/html', body=html)
        payload = payloads.get((url.path, parse_qs(url.query).get("page", ["1"])[0]), payloads.get(url.path, {}))
        status, data = payload if isinstance(payload, tuple) else (200, payload)
        return route.fulfill(status=status, json=data)
    page.route('**/*', respond)
    yield SimpleNamespace(page=page, calls=calls, payloads=payloads, movie=movie)
    page.close()
    assert not errors, errors


def test_favorites_search_filter_empty_and_retry(discovery_page):
    ui = discovery_page
    ui.payloads['/api/library/favorites'] = {'items': [
        {'tmdb_id': 7, 'title': 'Example', 'media_type': 'movie', 'rating': 5},
        {'tmdb_id': 9, 'title': 'Other', 'media_type': 'movie', 'rating': 9}]}
    page = ui.page
    page.goto('https://streamvault.test/browse?view=favorites')
    expect(page.locator('#browse-grid .poster-card')).to_have_count(2)
    page.locator('#browse-search').fill('Example')
    expect(page.locator('#browse-grid .poster-card')).to_have_count(1)
    expect(page.locator('#view-filter')).to_have_value('favorites')
    page.locator('#sort-filter').select_option('vote_average.desc')
    expect(page.locator('#browse-grid')).to_contain_text('Example')
    page.locator('#browse-search').fill('Nothing')
    expect(page.locator('#browse-empty')).to_be_visible()
    page.locator('#reset-filters').click()
    expect(page.locator('#browse-grid .poster-card')).to_have_count(2)
    assert sum(path == '/api/library/favorites' for path, _ in ui.calls) == 1
    ui.payloads['/api/library/favorites'] = (503, {'detail': 'offline'})
    page.locator('#refresh-button').click()
    expect(page.locator('#browse-error')).to_be_visible()
    expect(page.locator('#browse-empty')).not_to_be_visible()
    ui.payloads['/api/library/favorites'] = {'items': []}
    page.locator('#retry-catalog').click()
    expect(page.locator('#browse-error')).not_to_be_visible()
    expect(page.locator('#browse-empty')).to_be_visible()
    expect(page.locator('#browse-search')).to_be_focused()


def test_home_requests_preferences_once(discovery_page):
    ui = discovery_page
    ui.payloads['/api/tmdb/trending/movie'] = [ui.movie]
    ui.page.goto('https://streamvault.test/portal')
    expect(ui.page.locator('#hero h1')).to_have_text('Example')
    assert ui.page.locator('script[src*="appearance.js"]').count() == 1
    assert sum(path == '/api/preferences' for path, _ in ui.calls) == 1


def test_home_shows_continue_while_trending_is_pending(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/library/history'] = {'items': [{**ui.movie, 'tmdb_id': 7, 'progress_seconds': 600, 'duration_seconds': 3000}]}
    page.add_init_script('''
      const realFetch = window.fetch.bind(window);
      window.fetch = (url, options) => String(url).startsWith('/api/tmdb/trending/')
        ? new Promise(() => {}) : realFetch(url, options);
    ''')
    page.goto('https://streamvault.test/portal')
    expect(page.locator('#continue-row a')).to_contain_text('Example')
    expect(page.locator('.home-skeleton')).to_be_visible()


def test_favorite_card_actions_are_keyboard_accessible(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/library/favorites'] = {'items': [{**ui.movie, 'tmdb_id': 7}]}
    page.goto('https://streamvault.test/browse?view=favorites')
    more = page.get_by_role('button', name='More options · Example')
    more.focus()
    page.keyboard.press('Enter')
    dialog = page.get_by_role('dialog', name='Example')
    expect(dialog).to_be_visible()
    page.keyboard.press('Escape')
    expect(dialog).to_be_hidden()
    expect(more).to_be_focused()
    more.press('Enter')
    dialog.get_by_role('button', name='Remove from my list').click()
    expect(page.locator('#browse-empty')).to_be_visible()
    assert any(path == '/api/library/favorites/movie/7' for path, _ in ui.calls)


def test_next_episode_crosses_seasons_and_preserves_url(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/tmdb/tv/7'] = {**ui.movie, 'seasons': [{'season_number': 1}, {'season_number': 2}]}
    ui.payloads['/api/tmdb/tv/7/season/2'] = {'episodes': [{'episode_number': 1, 'name': 'New season'}]}
    ui.payloads['/api/stream/resolve/7'] = [{'type': 'embed', 'source': 'Server', 'url': '/embed'}]
    page.goto('https://streamvault.test/media/7?type=tv')
    expect(page.locator('#episode-select option:checked')).to_contain_text('Pilot')
    page.evaluate('''() => {
      const clip = document.createElement('video');
      document.querySelector('#player-container').replaceChildren(clip);
      clip.tabIndex = 0;
      clip.focus();
      clip.parentElement.requestFullscreen = null;
      enterPseudoFullscreen();
      attachProgressTracking(clip, 120);
      clip.dispatchEvent(new Event('ended'));
    }''')
    next_episode = page.locator('#player-container [data-next-episode]')
    expect(next_episode).to_be_focused()
    expect(page.locator('#pseudo-fs-exit')).to_be_visible()
    next_episode.press('Enter')
    expect(page.locator('#episode-select option:checked')).to_contain_text('New season')
    expect(page.locator('#player-container iframe')).to_have_attribute('src', '/embed')
    expect(page.locator('#player-container.player-box--pseudo-fs #pseudo-fs-exit')).to_be_visible()
    assert page.evaluate("document.getElementById('player-container').contains(document.activeElement)")
    page.locator('#pseudo-fs-exit').click()
    expect(page.locator('.player-box--pseudo-fs')).to_have_count(0)
    assert parse_qs(urlsplit(page.url).query) == {'type': ['tv'], 's': ['2'], 'e': ['1']}
    expect(page.locator('#next-episode-button')).to_be_hidden()
    page.reload()
    expect(page.locator('#episode-select option:checked')).to_contain_text('New season')


@pytest.mark.parametrize('season, label', [(2, 'S2 · E5'), (0, 'Special · E5')])
def test_continue_watching_opens_the_saved_episode_and_position(discovery_page, season, label):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/library/history'] = {'items': [{
        'tmdb_id': 7, 'media_type': 'tv', 'title': 'Example', 'season_number': season,
        'episode_number': 5, 'progress_seconds': 1020, 'duration_seconds': 2400,
    }]}
    ui.payloads['/api/tmdb/tv/7'] = {**ui.movie, 'seasons': [{'season_number': 1}, {'season_number': season}]}
    ui.payloads[f'/api/tmdb/tv/7/season/{season}'] = {'episodes': [{'episode_number': 5, 'name': 'Saved episode'}]}
    ui.payloads['/api/library/history/progress/tv/7'] = {'item': {'progress_seconds': 1020, 'duration_seconds': 2400}}
    page.goto('https://streamvault.test/portal')
    card = page.locator('#continue-row a')
    expect(card).to_have_attribute('href', f'/media/7?type=tv&s={season}&e=5')
    expect(card).to_contain_text(label)
    card.click()
    expect(page.locator('#episode-select')).to_have_value('5')
    expect(page.locator('#play-button')).to_contain_text('Continue · 17:00')
    assert any(path.endswith('/progress/tv/7') and parse_qs(query) == {'season_number': [str(season)], 'episode_number': ['5']}
               for path, query in ui.calls)


def test_detail_defers_decoder_and_reuses_preferences(discovery_page):
    ui = discovery_page
    page = ui.page
    page.goto('https://streamvault.test/media/7?type=movie')
    expect(page.locator('#detail-title')).to_have_text('Example')
    page.wait_for_function("document.querySelector('#source-select').options.length > 0")
    assert sum(path == '/api/preferences' for path, _ in ui.calls) == 1
    assert not any('hls.min.js' in path or 'webtorrent.min.js' in path for path, _ in ui.calls)
    loaded = []
    def decoder(route):
        loaded.append(route.request.url)
        route.fulfill(content_type='application/javascript', body='''
          window.hlsLoads = 0;
          window.Hls = class {
            static isSupported() {return true;}
            static Events = {}; static ErrorTypes = {};
            on() {} attachMedia() {} destroy() {}
            loadSource() {window.hlsLoads++;}
          };
        ''')
    page.route('**/hls.min.js', decoder)
    for _ in range(2):
        page.evaluate("loadSource({type: 'direct', url: '/fixture.m3u8'})")
    assert len(loaded) == 1
    assert page.evaluate('hlsLoads') == 2


def test_closed_player_ignores_a_late_decoder(discovery_page):
    page = discovery_page.page
    page.goto('https://streamvault.test/media/7?type=movie')
    expect(page.locator('#detail-title')).to_have_text('Example')
    pending = []
    page.route('**/hls.min.js', lambda route: pending.append(route))
    page.evaluate("window.opening = loadSource({type: 'direct', url: '/fixture.m3u8'}); undefined")
    page.wait_for_function("!!document.querySelector('script[data-playback-library=Hls]')")
    page.evaluate('destroyPlayer()')
    assert len(pending) == 1
    pending[0].fulfill(content_type='application/javascript', body='window.Hls = class {constructor() {window.unexpectedDecoder = true;} static isSupported() {return true;}}')
    page.evaluate('opening')
    assert page.evaluate('!window.unexpectedDecoder && !document.querySelector("video")')


def test_native_hls_does_not_fetch_a_decoder(discovery_page):
    ui = discovery_page
    ui.page.goto('https://streamvault.test/media/7?type=movie')
    expect(ui.page.locator('#detail-title')).to_have_text('Example')
    ui.page.evaluate("HTMLMediaElement.prototype.canPlayType = () => 'probably'; HTMLMediaElement.prototype.play = async () => {}")
    ui.page.evaluate("loadSource({type: 'direct', url: '/fixture.m3u8'})")
    expect(ui.page.locator('video')).to_have_attribute('src', '/fixture.m3u8')
    assert not any('hls.min.js' in path for path, _ in ui.calls)


def test_decoder_failure_is_retryable(discovery_page):
    ui = discovery_page
    ui.page.goto('https://streamvault.test/media/7?type=movie')
    expect(ui.page.locator('#detail-title')).to_have_text('Example')
    ui.page.evaluate("HTMLMediaElement.prototype.canPlayType = () => ''")
    ui.page.route('**/hls.min.js', lambda route: route.fulfill(status=503))
    ui.page.evaluate("loadSource({type: 'direct', url: '/fixture.m3u8'})")
    assert ui.page.locator('video').count() == 0
    ui.page.route('**/hls.min.js', lambda route: route.fulfill(content_type='application/javascript', body='''
        window.Hls = class {static isSupported() {return true;} static Events = {};
          on() {} attachMedia() {} destroy() {} loadSource() {window.retriedDecoder = true;}};
    '''))
    ui.page.evaluate("loadSource({type: 'direct', url: '/fixture.m3u8'})")
    assert ui.page.evaluate('retriedDecoder')


@pytest.mark.parametrize('kind, endpoint', [('torrent', 'start-torrent'), ('embed', 'start-from-embed'), ('direct', 'start')])
def test_download_from_detail_sends_movie_identity(discovery_page, kind, endpoint):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/tmdb/movie/7'] = {**ui.movie, 'poster_path': '/example.jpg', 'release_date': '2023-01-02'}
    page.goto('https://streamvault.test/media/7?type=movie')
    expect(page.locator('#detail-title')).to_have_text('Example')
    with page.expect_request(f'**/api/downloads/{endpoint}') as request:
        page.evaluate("kind => queueDownload({type: kind, url: 'https://video.test/file'})", kind)
    assert request.value.post_data_json['media'] == {
        'tmdb_id': 7, 'media_type': 'movie', 'title': 'Example', 'poster_path': '/example.jpg', 'year': 2023}


@pytest.mark.parametrize('recovered', [False, True])
def test_playback_falls_back_when_next_source_arrives_after_a_failure(discovery_page, recovered):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/downloads/files/match'] = {'match': {
        'url': '/fixtures/file.mp4', 'relative_path': 'file.mp4', 'duration_seconds': 100}}
    pending = []
    page.route('**/api/stream/resolve/7?*', lambda route: pending.append(route))
    with page.expect_request('**/api/stream/resolve/7?*'):
        page.goto('https://streamvault.test/media/7?type=movie')
    page.evaluate("""() => {
        SVLocalPlayback.open = async () => { throw new Error('Video could not open'); };
    }""")
    page.locator('#play-button').click()
    expect(page.locator('#media-video')).to_have_count(1)
    if recovered:
        page.locator('#media-video').dispatch_event('playing')
    pending[0].fulfill(json=[{'type': 'embed', 'source': 'Alternate server', 'url': '/embed-fallback'}])
    if recovered:
        expect(page.locator('#source-select')).to_contain_text('Alternate server')
        expect(page.locator('#player-container iframe')).to_have_count(0)
        expect(page.locator('#media-video')).to_have_count(1)
    else:
        expect(page.locator('#player-container iframe')).to_have_attribute('src', '/embed-fallback')


def test_stalled_local_episode_stays_on_its_source(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/downloads/files/match'] = {'match': {
        'url': '/fixtures/file.mp4', 'relative_path': 'Show.S01E01.mkv', 'duration_seconds': 100}}
    ui.payloads['/api/stream/resolve/7'] = [{'type': 'embed', 'source': 'Alternate server', 'url': '/embed-fallback'}]
    page.goto('https://streamvault.test/media/7?type=tv')
    expect(page.locator('#source-list')).to_contain_text('Alternate server')
    page.evaluate("""() => {
      SVLocalPlayback.open = async () => {
        throw Object.assign(new Error('Video stopped buffering'), {code: 'PLAYBACK_STALLED'});
      };
    }""")
    page.locator('#play-button').click()
    expect(page.locator('#media-video')).to_have_count(1)
    expect(page.locator('#player-container iframe')).to_have_count(0)
    expect(page.locator('#detail-status')).to_have_text('Video stopped buffering')


@pytest.mark.parametrize('missing', ['Notification', 'EventSource', 'notification-permission'])
def test_detail_loads_without_optional_webview_notification_apis(discovery_page, missing):
    ui, page = discovery_page, discovery_page.page
    if missing == 'notification-permission':
        page.add_init_script("Notification.requestPermission = () => { throw new Error('Unavailable in WebView'); };")
    else:
        page.add_init_script(f'delete window.{missing};')
    ui.payloads['/api/stream/resolve/7'] = [{'source': 'Local fixture', 'type': 'direct', 'url': '/fixture.mp4'}]
    page.goto('https://streamvault.test/media/7?type=movie')
    expect(page.locator('#detail-title')).to_have_text('Example')
    expect(page.locator('#source-select')).to_contain_text('Local fixture')
    expect(page.locator('#detail-error')).to_be_hidden()


def test_large_catalog_return_focus_and_dpad(discovery_page):
    ui = discovery_page
    ui.payloads['/api/tmdb/discover/movie'] = [
        {**ui.movie, 'id': i, 'title': ('LongTitle' * 35) if i == 7 else f'Movie {i}'} for i in range(1, 241)]
    ui.payloads[('/api/tmdb/discover/movie', '2')] = [{**ui.movie, 'id': i, 'title': f'Movie {i}'} for i in range(241, 261)]
    page = ui.page
    page.goto('https://streamvault.test/browse?type=movie&genre=18')
    expect(page.locator('#browse-grid .poster-card')).to_have_count(240)
    expect(page.locator('.media-card__placeholder').first).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.locator('#type-filter').bounding_box()['height'] >= 44
    cards = page.locator('#browse-grid .poster-card')
    cards.first.focus()
    page.keyboard.press('ArrowRight')
    expect(cards.nth(1)).to_be_focused()
    page.locator('#load-more-button').click()
    expect(page.locator('#browse-grid .poster-card')).to_have_count(260)
    expect(page.locator('#browse-grid')).to_have_attribute('aria-busy', 'false')
    target = page.locator('#browse-grid a[data-id="7"]')
    target.focus()
    saved_scroll = page.evaluate('scrollY')
    target.press('Enter')
    expect(page.locator('#detail-title')).to_have_text('Example')
    expect(page.locator('#detail-back')).to_have_attribute('href', '/browse?type=movie&genre=18')
    page.locator('#detail-back').click()
    expect(page.locator('#browse-grid a[data-id="7"]')).to_be_focused()
    assert sum(path == '/api/tmdb/discover/movie' for path, _ in ui.calls) == 2
    assert abs(page.evaluate('scrollY') - saved_scroll) <= 1
    page.locator('#browse-grid a[data-id="7"]').press('Enter')
    page.go_back()
    expect(page.locator('#browse-grid a[data-id="7"]')).to_be_focused()
    assert sum(path == '/api/tmdb/discover/movie' for path, _ in ui.calls) == 2
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_detail_error_retry_and_metadata_request_count(discovery_page):
    ui = discovery_page
    page = ui.page
    ui.payloads['/api/tmdb/tv/7'] = (503, {})
    page.goto('https://streamvault.test/media/7?type=tv')
    expect(page.locator('#detail-error')).to_be_visible()
    ui.payloads['/api/tmdb/tv/7'] = {**ui.movie, 'title': 'LongTitle' * 35, 'seasons': [{'season_number': 1}]}
    page.locator('#retry-detail').click()
    expect(page.locator('#detail-title')).to_have_text('LongTitle' * 35)
    expect(page.locator('#season-select')).to_have_value('1')
    expect(page.locator('#favorite-button')).to_be_focused()
    assert sum(path == '/api/tmdb/tv/7' for path, _ in ui.calls) == 2
    expect(page.locator('#detail-poster')).to_contain_text('No artwork')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize(
    'seasons, query, labels, episode',
    [
        pytest.param([0, 1], '', ['Season 1'], 'E1 · Pilot', id='regular-series'),
        pytest.param([0, 1], '&s=0&e=2', ['Specials', 'Season 1'], 'E2 · Special clip', id='direct-link'),
        pytest.param([0], '', ['Specials'], 'E1 · Bonus', id='specials-only'),
    ],
)
def test_series_specials_in_season_selector(discovery_page, seasons, query, labels, episode):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/tmdb/tv/7'] = {
        **ui.movie, 'seasons': [{'season_number': number} for number in seasons],
    }
    ui.payloads['/api/tmdb/tv/7/season/0'] = {'episodes': [
        {'episode_number': 1, 'name': 'Bonus'}, {'episode_number': 2, 'name': 'Special clip'},
    ]}
    page.goto(f'https://streamvault.test/media/7?type=tv{query}')
    expect(page.locator('#episode-select option:checked')).to_have_text(episode)
    expect(page.locator('#season-select option')).to_have_text(labels)


def test_long_playback_labels_stay_inside_their_fields(discovery_page):
    ui, page = discovery_page, discovery_page.page
    episode_name = "LetYouDown_" * 30
    source_name = "Torrentio_CompleteSeason_1080p_" * 20
    ui.payloads['/api/tmdb/tv/7/season/1'] = {'episodes': [{'episode_number': 1, 'name': episode_name}]}
    ui.payloads['/api/stream/resolve/7'] = [{'source': source_name, 'type': 'direct', 'url': '/fixture.mp4'}]
    page.goto('https://streamvault.test/media/7?type=tv')
    expect(page.locator('#episode-select')).to_contain_text(episode_name)
    expect(page.locator('#source-list button')).to_contain_text(source_name)
    for selector in ['#season-select', '#episode-select']:
        assert page.locator(selector).evaluate('''select => {
            const box = select.getBoundingClientRect();
            const field = select.closest('.field').getBoundingClientRect();
            const panel = select.closest('.media-info-col').getBoundingClientRect();
            return box.width > 0 && box.left >= field.left - 1 && box.right <= field.right + 1
                && box.left >= panel.left && box.right <= panel.right;
        }'''), f'{selector} overflows its field'
    assert page.locator('#source-list button strong').evaluate('label => label.scrollWidth > label.clientWidth')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_playback_panel_shows_compact_scrollable_sources_and_subtitles(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/stream/resolve/7'] = [
        {'source': f'Server {index}', 'type': 'embed', 'url': f'/embed/{index}', 'quality': '1080p'}
        for index in range(1, 9)
    ]
    ui.payloads['/api/subtitles/search'] = {'items': [
        {'language': 'English', 'provider': 'Example', 'server': f'Track {index}', 'type': 'srt', 'play_url': f'/subtitle/{index}.vtt'}
        for index in range(1, 9)
    ]}
    page.route('**/subtitle/*.vtt', lambda route: route.fulfill(
        content_type='text/vtt', body='WEBVTT\n\n00:00:00.000 --> 00:01:00.000\nCaption\n'))
    page.goto('https://streamvault.test/media/7?type=tv')
    expect(page.locator('#favorite-button')).to_have_text('Add to my list')
    expect(page.locator('#download-button')).to_have_text('Download to server')
    expect(page.locator('#device-download-button')).to_have_text('Save offline')
    assert page.locator('#season-select').bounding_box()['y'] == page.locator('#episode-select').bounding_box()['y']

    for selector in ['#source-list', '#subtitle-list']:
        rows = page.locator(f'{selector} button')
        expect(rows).to_have_count(8)
        assert page.locator(selector).evaluate('''list => {
            const rows = [...list.querySelectorAll('button')];
            const bottom = list.getBoundingClientRect().bottom;
            return rows.filter(row => row.getBoundingClientRect().bottom <= bottom).length >= 4
                && list.scrollHeight > list.clientHeight && list.scrollWidth === list.clientWidth
                && rows.every(row => row.offsetHeight >= 44);
        }''')

    first = page.locator('#source-list button').nth(0)
    second = page.locator('#source-list button').nth(1)
    expect(first).to_have_attribute('aria-pressed', 'true')
    first.focus()
    page.keyboard.press('ArrowDown')
    expect(second).to_be_focused()
    page.keyboard.press('Enter')
    expect(second).to_have_attribute('aria-pressed', 'true')
    expect(first).to_have_attribute('aria-pressed', 'false')
    expect(page.locator('#player-container iframe')).to_have_attribute('src', '/embed/2')

    subtitle = page.locator('#subtitle-list button').last
    subtitle.click()
    expect(subtitle).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#subtitle-sync-controls [data-subtitle-later]')).to_be_visible()
    assert page.locator('#toast-container .toast').count() == 0


def test_local_library_combines_search_and_type_and_restores_modal_focus(discovery_page):
    ui = discovery_page
    ui.payloads['/api/local/browse'] = {'items': [
        {'id': 1, 'title': '<Example>', 'type': 'movie'},
        {'id': 2, 'title': 'Other', 'type': 'series'}]}
    page = ui.page
    page.goto('https://streamvault.test/catalog')
    page.locator('#catalog-search').fill('Example')
    expect(page.locator('#media-grid .catalog-card')).to_have_count(1)
    page.locator('#btn-tv').click()
    expect(page.locator('#no-results')).to_contain_text('No matches')
    page.locator('#btn-all').click()
    expect(page.locator('#media-grid .catalog-card')).to_have_count(1)
    card = page.locator('#media-grid .catalog-card')
    expect(card).to_contain_text('<Example>')
    card.click()
    expect(page.get_by_role('dialog')).to_be_visible()
    page.keyboard.press('Escape')
    expect(card).to_be_focused()


@pytest.mark.parametrize("media_type,expected", [("movie", "movie"), ("series", "tv")])
def test_local_library_play_opens_shared_detail_and_keeps_back_history(discovery_page, media_type, expected):
    ui = discovery_page
    ui.payloads['/api/local/browse'] = {'items': [
        {'id': 1, 'tmdb_id': 7, 'title': 'Example', 'type': media_type}]}
    page = ui.page
    page.goto('https://streamvault.test/catalog')
    page.locator('#media-grid .catalog-card').click()
    expect(page.get_by_role('dialog')).to_be_visible()
    page.get_by_role('button', name='Play', exact=True).click()
    expect(page).to_have_url(f'https://streamvault.test/media/7?type={expected}')
    page.go_back()
    expect(page).to_have_url('https://streamvault.test/catalog')
    expect(page.get_by_role('dialog')).to_be_hidden()


def test_local_library_loads_complete_shared_navigation_styles(discovery_page, browser_viewport):
    page = discovery_page.page
    page.goto('https://streamvault.test/catalog')
    navigation = page.locator('.mobile-tabbar')
    if browser_viewport['width'] > 640:
        expect(navigation).to_be_hidden()
    else:
        expect(navigation).to_have_css('position', 'fixed')
        assert navigation.locator('svg').first.bounding_box()['width'] <= 24


def test_home_feedback_preferences_and_return_focus(discovery_page):
    ui = discovery_page
    page = ui.page
    page.add_init_script('window.SVPrefs = {home_visibility: {continue: false, similar: false, top_rated: false}};')
    ui.payloads['/api/preferences'] = {'home_visibility': {'continue': False, 'similar': False, 'top_rated': False}}
    ui.payloads['/api/tmdb/trending/movie'] = (503, {})
    ui.payloads['/api/tmdb/trending/tv'] = (503, {})
    page.goto('https://streamvault.test/portal')
    expect(page.locator('#home-feedback')).to_contain_text('Could not load')
    ui.payloads['/api/tmdb/trending/movie'] = [{**ui.movie, 'title': 'LongTitle' * 35}]
    page.locator('#retry-home').click()
    expect(page.locator('#trending-movies-row .poster-card')).to_have_count(1)
    assert page.evaluate("document.querySelector('.hero-title').getBoundingClientRect().top >= document.querySelector('#hero').getBoundingClientRect().top")
    assert page.evaluate("document.querySelector('.hero-actions').getBoundingClientRect().bottom <= document.querySelector('#hero').getBoundingClientRect().bottom")
    assert not any(path == '/api/library/history' or 'vote_average.desc' in query for path, query in ui.calls)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    target = page.locator('#trending-movies-row .poster-card')
    target.focus()
    target.press('Enter')
    expect(page.locator('#detail-back')).to_have_attribute('href', '/portal')
    page.locator('#detail-back').click()
    expect(page.locator('#trending-movies-row .poster-card')).to_be_focused()


def test_search_empty_error_and_expired_response(discovery_page):
    ui = discovery_page
    page = ui.page
    pending = []
    def search(route):
        query = parse_qs(urlsplit(route.request.url).query)['q'][0]
        if query == 'slow':
            pending.append(route)
        elif query == 'offline':
            route.fulfill(status=503, json={})
        else:
            route.fulfill(json=[] if query == 'missing' else [{**ui.movie, 'title': query}])
    page.route('**/api/tmdb/search/movie?*', search)
    page.goto('https://streamvault.test/browse')
    expect(page.locator('#browse-grid .poster-card')).to_have_count(1)
    page.locator('#browse-search').fill('missing')
    expect(page.locator('#browse-empty')).to_be_visible()
    page.locator('#browse-search').fill('offline')
    expect(page.locator('#browse-error')).to_be_visible()
    expect(page.locator('#browse-empty')).not_to_be_visible()
    with page.expect_request('**/api/tmdb/search/movie?*q=slow*'):
        page.locator('#browse-search').fill('slow')
    page.locator('#browse-search').fill('current')
    page.locator('#browse-search').press('Tab')
    expect(page.locator('#browse-grid')).to_contain_text('current')
    pending[0].fulfill(json=[{**ui.movie, 'title': 'Expired response'}])
    expect(page.locator('#browse-grid')).not_to_contain_text('Expired response')
    assert 'q=current' in page.url
    assert not any(path == '/api/library/favorites' for path, _ in ui.calls)


def test_global_search_discards_expired_results(discovery_page):
    page = discovery_page.page
    page.add_init_script("""
        const fetchNow = window.fetch.bind(window);
        window.fetch = async (url, options) => {
            if (!String(url).startsWith('/api/tmdb/search')) return fetchNow(url, options);
            if (String(url).includes('Previous')) await new Promise(resolve => {
                (window.oldSearch ||= []).push(resolve);
            });
            const previous = String(url).includes('Previous');
            const movie = String(url).includes('/movie?');
            return new Response(JSON.stringify(movie ? [{id: previous ? 9 : 7,
                title: previous ? 'Previous' : 'Current'}] : []), {status: 200});
        };
    """)
    page.goto('https://streamvault.test/portal')
    page.locator('#search-trigger:visible, #mobile-search-trigger:visible').first.click()
    search = page.locator('#sv-search-modal input')
    results = page.locator('#sv-search-results')
    search.fill('Previous')
    page.wait_for_function('window.oldSearch?.length === 2')
    search.fill('Current')
    expect(results).to_contain_text('Current')
    page.evaluate('window.oldSearch.forEach(resolve => resolve())')
    expect(results).to_contain_text('Current')
    search.press('Enter')
    expect(page).to_have_url('https://streamvault.test/media/7?type=movie')


def test_downloaded_filter_hydrates_cards_without_waiting_for_metadata(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/downloads/library'] = {'movies': [
        {'title': 'Example', 'tmdb_id': 7, 'relative_path': 'Example.mp4'},
        {'title': 'Unmatched', 'relative_path': 'Unmatched.mp4'}], 'series': []}
    pending = []
    page.route('**/api/tmdb/movie/7?*', lambda route: pending.append(route))
    page.route('**/api/tmdb/search/movie?*', lambda route: route.fulfill(json=[ui.movie]))
    page.goto('https://streamvault.test/browse?view=downloads')
    card = page.locator('#browse-grid .poster-card').filter(has_text='Example')
    expect(card).to_have_attribute('href', '/media/7?type=movie&download=Example.mp4')
    card.focus()
    page.wait_for_function("document.activeElement?.dataset.id === '7'")
    assert len(pending) == 1
    pending[0].fulfill(json={**ui.movie, 'vote_average': 8.5})
    expect(card).to_contain_text('8.5')
    expect(card).to_be_focused()
    expect(page.locator('#browse-grid .poster-card').filter(has_text='Unmatched')).to_have_attribute(
        'href', '/media/downloaded?path=Unmatched.mp4')


def test_unidentified_download_opens_exact_file_and_can_sync_subtitles(discovery_page):
    ui, page = discovery_page, discovery_page.page
    item = {'title': 'Unidentified', 'relative_path': 'Film #1.mkv', 'media_type': 'movie'}
    subtitle = {'url': '/fixtures/captions.vtt', 'language': 'en', 'label': 'English'}
    replacement = {'url': '/fixtures/other.vtt', 'language': 'es', 'label': 'Spanish'}
    ui.payloads['downloaded_movie'] = item
    ui.payloads['/api/downloads/library'] = {'movies': [item]}
    ui.payloads['/api/downloads/files/match'] = {'match': {**item, 'url': '/fixtures/video.mp4',
        'duration_seconds': 100, 'audio_tracks': [{'stream_index': 2, 'codec': 'aac'}],
        'subtitles': [subtitle, replacement]}}
    ui.payloads['/api/downloads/files/catalog-metadata'] = {}
    page.route('**/fixtures/captions.vtt', lambda route: route.fulfill(content_type='text/vtt',
        body='WEBVTT\n\n00:00:02.000 --> 00:00:03.000\nCaption\n'))
    page.route('**/api/downloads/files/subtitle-sync', lambda route: route.fulfill(json={'delay': 1.5}))
    page.goto('https://streamvault.test/browse?view=downloads')
    page.locator('#browse-grid .poster-card').click()
    expect(page.locator('#detail-title')).to_have_text('Unidentified')
    page.evaluate("""() => { SVLocalPlayback.open = async (video, source) => {
        window.openedFile = source.relative_path;
    }; }""")
    page.locator('#play-button').click()
    expect(page.locator('#media-video')).to_have_count(1)
    assert page.evaluate('window.openedFile') == item['relative_path']
    match_query = next(query for path, query in ui.calls if path == '/api/downloads/files/match')
    assert parse_qs(match_query)['path'] == [item['relative_path']]
    assert not any(path.startswith('/api/stream/resolve/') for path, _ in ui.calls)
    page.locator('#subtitle-list [data-subtitle-index]').first.click()
    sync = page.locator('#subtitle-sync-controls')
    with page.expect_request('**/api/downloads/files/subtitle-sync') as request:
        sync.get_by_role('button', name='Auto-sync').click()
    assert request.value.post_data_json['audio'] == 2
    expect(sync.locator('[data-subtitle-delay]')).to_have_text('+1.50 s')
    sync.locator('[data-subtitle-later]').click()
    expect(sync.locator('[data-subtitle-delay]')).to_have_text('+1.75 s')
    page.evaluate("""() => {
        const previousFetch = window.fetch;
        window.fetch = (url, options) => url === '/api/downloads/files/subtitle-sync'
            ? new Promise(resolve => { window.completeSync = () => resolve(Response.json({delay: -2})); })
            : previousFetch(url, options);
    }""")
    sync.get_by_role('button', name='Auto-sync').click()
    page.wait_for_function('typeof window.completeSync === "function"')
    sync.locator('[data-subtitle-later]').click()
    page.evaluate('window.completeSync()')
    expect(sync.locator('[data-subtitle-delay]')).to_have_text('+2.00 s')
    page.evaluate("""() => {
        delete window.completeSync;
        const previousFetch = window.fetch;
        window.fetch = (url, options) => url === '/fixtures/other.vtt'
            ? new Promise(resolve => { window.completeNewSubtitle = () => resolve(new Response(
                'WEBVTT\\n\\n00:00:02.000 --> 00:00:03.000\\nCaption\\n')); })
            : previousFetch(url, options);
    }""")
    sync.get_by_role('button', name='Auto-sync').click()
    page.wait_for_function('typeof window.completeSync === "function"')
    page.locator('#subtitle-list [data-subtitle-index]').nth(1).click()
    page.wait_for_function('typeof window.completeNewSubtitle === "function"')
    page.evaluate('window.completeSync()')
    expect(sync.locator('[data-subtitle-delay]')).to_have_text('+2.00 s')
    page.evaluate('window.completeNewSubtitle()')
    expect(sync.locator('[data-subtitle-delay]')).to_have_text('0.00 s')


def test_identified_download_still_plays_exact_copy_when_tmdb_is_unavailable(discovery_page):
    ui, page = discovery_page, discovery_page.page
    item = {'title': 'Exact copy', 'relative_path': 'folder/Copy #2.mkv', 'media_type': 'movie', 'tmdb_id': 7}
    ui.payloads['downloaded_movie'] = item
    ui.payloads['/api/downloads/library'] = {'movies': [item]}
    ui.payloads['/api/tmdb/movie/7'] = (503, {})
    ui.payloads['/api/downloads/files/catalog-metadata'] = (503, {})
    ui.payloads['/api/downloads/files/match'] = {'match': {**item, 'url': '/fixtures/exact.mp4'}}
    ui.payloads['/api/stream/resolve/7'] = [{'type': 'embed', 'source': 'Alternate', 'url': '/embed-fallback'}]
    page.goto('https://streamvault.test/browse?view=downloads')
    page.locator('#browse-grid .poster-card').click()
    expect(page.locator('#detail-title')).to_have_text('Exact copy')
    expect(page.locator('#source-select')).to_contain_text('Alternate')
    page.evaluate("""() => { SVLocalPlayback.open = async (video, source) => {
        window.openedFile = source.relative_path;
    }; }""")
    page.locator('#play-button').click()
    assert page.evaluate('window.openedFile') == item['relative_path']
    match_query = next(query for path, query in ui.calls if path == '/api/downloads/files/match')
    assert parse_qs(match_query)['path'] == [item['relative_path']]


def test_downloaded_filter_includes_federated_movies_and_series_on_later_pages(discovery_page):
    ui, page = discovery_page, discovery_page.page
    calls = []
    local_movie = {'title': 'Local movie', 'tmdb_id': 7, 'relative_path': 'Local.mp4'}
    local_episode = {'title': 'Same show', 'tmdb_id': 8, 'relative_path': 'Local.S01E01.mkv'}
    remote_movie = {'title': 'Remote movie', 'tmdb_id': 9, 'origin': 'federation',
                    'relative_path': 'federation:1:movie'}
    remote_episodes = [{'title': 'Same show', 'tmdb_id': 10, 'origin': 'federation',
                        'relative_path': f'federation:1:episode{copy}',
                        'season_number': 1, 'episode_number': episode} for copy, episode in enumerate((1, 2, 2))]

    def library(route):
        params = parse_qs(urlsplit(route.request.url).query)
        calls.append(params)
        number = int(params.get('page', ['1'])[0])
        if params.get('q') == ['Same']:
            return route.fulfill(json={'movies': [], 'series': remote_episodes, 'pages': 1})
        route.fulfill(json={'page': number, 'pages': 2,
                            'movies': [local_movie] if number == 1 else [remote_movie],
                            'series': [local_episode] if number == 1 else remote_episodes})

    page.route('**/api/downloads/library*', library)
    page.goto('https://streamvault.test/browse?view=downloads')
    cards = page.locator('#browse-grid .poster-card')
    more = page.locator('#load-more-button')
    expect(cards).to_have_count(1)
    expect(cards).to_have_attribute('href', '/media/7?type=movie&download=Local.mp4')
    assert [params['page'] for params in calls] == [['1']]
    more.click()
    expect(cards).to_have_count(2)
    expect(cards.filter(has_text='Remote movie')).to_have_attribute(
        'href', '/media/9?type=movie&download=federation%3A1%3Amovie')
    page.locator('#type-filter').select_option('tv')
    expect(cards).to_have_count(1)
    expect(cards).to_have_attribute('href', '/media/8?type=tv')
    more.click()
    expect(cards).to_have_count(2)
    expect(page.locator('#browse-grid a[href="/media/10?type=tv"]')).to_contain_text('2 episodes')
    page.locator('#browse-search').fill('Same')
    expect(cards).to_have_count(1)
    assert calls[-1]['q'] == ['Same']
    page.locator('#sort-filter').select_option('title')
    expect(cards).to_have_count(1)
    assert calls[-1]['sort'] == ['title']
    assert all(params['origin'] == ['all'] for params in calls)
    assert [params['media_type'][0] for params in calls] == ['movie', 'movie', 'series', 'series', 'series', 'series']

    page.unroute('**/api/downloads/library*', library)
    ui.payloads['/api/downloads/library'] = {'movies': [local_movie], 'series': [local_episode]}
    page.locator('#refresh-button').click()
    expect(cards).to_have_attribute('href', '/media/8?type=tv')


def test_downloaded_filter_retries_failed_pages_without_discarding_existing_cards(discovery_page):
    page = discovery_page.page
    calls = []
    second_page_available = False

    def library(route):
        params = parse_qs(urlsplit(route.request.url).query)
        number = int(params.get('page', ['1'])[0])
        calls.append(number)
        if number == 2 and not second_page_available:
            return route.fulfill(status=503, json={})
        route.fulfill(json={'page': number, 'pages': 2, 'series': [], 'movies': [{
            'title': f'Movie {number}', 'tmdb_id': number,
            'relative_path': f'federation:1:movie{number}'}]})

    page.route('**/api/downloads/library*', library)
    page.goto('https://streamvault.test/browse?view=downloads')
    cards = page.locator('#browse-grid .poster-card')
    expect(cards).to_have_count(1)
    page.locator('#load-more-button').click()
    expect(page.locator('#browse-error')).to_be_visible()
    expect(cards).to_have_count(1)
    second_page_available = True
    page.locator('#retry-catalog').click()
    expect(cards).to_have_count(2)
    expect(page.locator('#browse-error')).not_to_be_visible()
    assert calls == [1, 2, 2]


def test_favorite_failure_and_removal_keep_returned_list_consistent(discovery_page):
    ui = discovery_page
    ui.payloads['/api/library/favorites'] = {'items': [{'tmdb_id': 7, 'title': 'Example', 'media_type': 'movie'}]}
    page = ui.page
    page.goto('https://streamvault.test/browse?view=favorites')
    page.locator('#browse-grid .poster-card').click()
    button = page.locator('#favorite-button')
    expect(button).to_have_attribute('aria-pressed', 'true')
    ui.payloads['/api/library/favorites/movie/7'] = (503, {})
    button.click()
    expect(page.locator('#detail-status')).to_contain_text('Could not update favorites')
    expect(button).to_have_attribute('aria-pressed', 'true')
    ui.payloads['/api/library/favorites/movie/7'] = {}
    button.click()
    expect(button).to_have_attribute('aria-pressed', 'false')
    page.locator('#detail-back').click()
    expect(page.locator('#browse-empty')).to_be_visible()
    expect(page.locator('#browse-search')).to_be_focused()


def test_local_library_error_retry(discovery_page):
    ui = discovery_page
    ui.payloads['/api/local/browse'] = (503, {})
    page = ui.page
    page.goto('https://streamvault.test/catalog')
    expect(page.locator('#catalog-error')).to_be_visible()
    expect(page.locator('#no-results')).not_to_be_visible()
    ui.payloads['/api/local/browse'] = {'items': []}
    page.locator('#catalog-error button').click()
    expect(page.locator('#catalog-error')).not_to_be_visible()
    expect(page.locator('#no-results')).to_contain_text('Your library is empty')
    expect(page.locator('#catalog-search')).to_be_focused()


def test_home_features_first_ready_category_without_replacing_focus(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/tmdb/trending/tv'] = [{'id': 42, 'name': 'Ready series'}]
    ui.payloads['/api/tmdb/trending/movie'] = [ui.movie]
    page.add_init_script("""
        const nativeFetch = window.fetch.bind(window);
        window.fetch = (url, options) => String(url).endsWith('/trending/movie')
            ? new Promise(resolve => {
                window.releaseMovies = () => resolve(nativeFetch(url, options));
            }) : nativeFetch(url, options);
    """)
    page.goto('https://streamvault.test/portal')
    expect(page.locator('#hero h1')).to_have_text('Ready series', timeout=2500)
    action = page.locator('#hero .hero-actions a').first
    action.focus()
    page.evaluate('window.releaseMovies(); undefined')
    expect(page.locator('#trending-movies-row .poster-card')).to_have_count(1)
    expect(action).to_be_focused()
    expect(action).to_have_attribute('href', '/media/42?type=tv')


def test_home_defers_offscreen_genre_requests_until_nearby(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/tmdb/trending/movie'] = [ui.movie]
    page.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
        const style = document.createElement('style');
        style.textContent = '#genre-rows { margin-top: 250vh; min-height: 1px; }';
        document.head.append(style);
    });""")
    page.goto('https://streamvault.test/portal')
    expect(page.locator('#hero h1')).to_have_text('Example')
    assert not any('with_genres=' in query for _, query in ui.calls)
    page.locator('#genre-rows').scroll_into_view_if_needed()
    expect(page.locator('#genre-action-row .poster-card')).to_have_count(1)
    assert sum('with_genres=' in query for _, query in ui.calls) == 4
    expect(page.locator('#hero .btn-secondary')).to_have_attribute('href', '/browse')


def test_home_prioritizes_primary_rows_before_requesting_genres(discovery_page):
    ui, page = discovery_page, discovery_page.page
    page.add_init_script("""
        const nativeFetch = window.fetch.bind(window);
        window.fetch = (url, options) => {
            if (String(url).includes('/trending/') || String(url).includes('vote_average.desc'))
                return new Promise(() => {});
            return nativeFetch(url, options);
        };
    """)
    page.goto('https://streamvault.test/portal')
    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    assert not any('with_genres=' in query for _, query in ui.calls)
    expect(page.locator('#genre-action-row .poster-card')).to_have_count(1)


def test_home_late_row_does_not_consume_outgoing_navigation(discovery_page):
    ui, page = discovery_page, discovery_page.page
    ui.payloads['/api/tmdb/trending/movie'] = [ui.movie]
    ui.payloads['/api/tmdb/trending/tv'] = [{'id': 42, 'name': 'Late series'}]
    page.add_init_script("""
        const nativeFetch = window.fetch.bind(window);
        window.fetch = (url, options) => String(url).endsWith('/trending/tv')
            ? new Promise(resolve => {
                window.releaseSeries = () => resolve(nativeFetch(url, options));
            }) : nativeFetch(url, options);
    """)
    page.goto('https://streamvault.test/portal')
    card = page.locator('#trending-movies-row .poster-card')
    card.evaluate("link => link.addEventListener('click', event => event.preventDefault(), {once: true})")
    card.click()
    page.evaluate('window.releaseSeries(); undefined')
    expect(page.locator('#trending-tv-row .poster-card')).to_have_count(1)
    assert page.evaluate("JSON.parse(sessionStorage.getItem('sv_portal_return'))?.row") == 'trending-movies-row'
