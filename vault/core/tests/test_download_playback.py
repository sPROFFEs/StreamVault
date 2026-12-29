import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import downloads


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
    monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(tmp_path / "cache"))
    app = FastAPI()
    app.include_router(downloads.router)
    app.dependency_overrides[downloads.get_current_user] = lambda: SimpleNamespace(is_admin=True)
    with TestClient(app) as test_client:
        yield test_client


def test_local_files_support_byte_ranges(client, tmp_path):
    (tmp_path / "video.mp4").write_bytes(b"0123456789")
    response = client.get("/api/downloads/files/stream?path=video.mp4", headers={"Range": "bytes=3-6"})
    assert response.status_code == 206
    assert response.content == b"3456"
    assert response.headers["content-range"] == "bytes 3-6/10"


def test_downloaded_movie_metadata_matches_original_title_and_nearby_release_year(client, tmp_path, monkeypatch):
    filename = "The.Fixture.2023.1080p.mkv"
    (tmp_path / filename).write_bytes(b"fixture")
    result = {"id": 13, "title": "La película", "original_title": "The Fixture",
              "release_date": "2024-01-02", "poster_path": "/fixture.jpg"}
    from services.tmdb_service import tmdb_service
    monkeypatch.setattr(tmdb_service, "search_movie", Mock(return_value=[result]))
    monkeypatch.setattr(tmdb_service, "get_movie_details", Mock(return_value=result))
    response = client.get("/api/downloads/files/catalog-metadata", params={"path": filename, "lang": "es-ES"})
    assert response.status_code == 200
    assert response.json() == result
    assert client.get("/api/downloads/files/catalog-metadata", params={"path": "../bad.mkv"}).status_code == 403


def test_downloaded_movie_metadata_can_use_an_explicit_imdb_id(client, tmp_path, monkeypatch):
    filename = "Unknown.Release.[imdb-tt1234567].1080p.mkv"
    (tmp_path / filename).write_bytes(b"fixture")
    result = {"id": 13, "title": "The Fixture", "poster_path": "/fixture.jpg"}
    from services.tmdb_service import tmdb_service
    find = Mock(return_value={"movie_results": [result], "tv_results": [{"id": 27}]})
    monkeypatch.setattr(tmdb_service, "_metadata", find)
    monkeypatch.setattr(tmdb_service, "get_movie_details", Mock(return_value=result))
    monkeypatch.setattr(tmdb_service, "search_movie", Mock(side_effect=AssertionError("Already identified")))
    response = client.get("/api/downloads/files/catalog-metadata", params={"path": filename})
    assert response.status_code == 200
    assert response.json() == result
    assert find.call_args.args[0] == "/find/tt1234567"
    assert find.call_args.args[1]["external_source"] == "imdb_id"


def test_legacy_movie_can_recover_tmdb_identity_from_the_original_download_title(client, tmp_path, monkeypatch):
    from services.download_queue import JobStore, TransferJob
    from services.media_index import get_index
    from services.tmdb_service import tmdb_service

    job = TransferJob(tmp_path, "The Original Title", 0)
    folder = Path(job.download_dir)
    folder.mkdir()
    file = folder / "0001.mkv"
    file.write_bytes(b"fixture")
    store = JobStore(tmp_path)
    store.add("torrent", job, None, "legacy-source", None)
    job.local_paths, job.status = [str(file)], "completed"
    store.save(job)
    result = {"id": 13, "title": "The Original Title", "poster_path": "/movie.jpg"}
    monkeypatch.setattr(tmdb_service, "search_movie", Mock(return_value=[result]))
    monkeypatch.setattr(tmdb_service, "get_movie_details", Mock(return_value=result))
    relative = f"{job.id}/{file.name}"
    response = client.get("/api/downloads/files/catalog-metadata", params={"path": relative})
    assert response.json() == result
    assert get_index(tmp_path).describe(relative)["tmdb_id"] == 13
    assert client.get("/api/downloads/library").json()["movies"][0]["poster_path"] == "/movie.jpg"


def test_downloaded_movie_detail_without_a_tmdb_id(regression_client, tmp_path, monkeypatch):
    import auth

    filename = "Unknown film #1.mkv"
    monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
    (tmp_path / filename).write_bytes(b"fixture")
    response = regression_client.get("/media/downloaded", params={"path": filename})
    assert response.status_code == 303
    regression_client.cookies.set("access_token", auth.create_access_token({"sub": "baseline-viewer"}))
    response = regression_client.get("/media/downloaded", params={"path": filename})
    assert response.status_code == 200
    assert "player-container" in response.text
    assert '"relative_path": "Unknown film #1.mkv"' in response.text
    assert regression_client.get("/media/downloaded", params={"path": "../bad.mkv"}).status_code == 403


def test_identified_download_detail_only_uses_matching_existing_copy(regression_client, tmp_path, monkeypatch):
    import auth

    filename = "Same Film [tmdb-27].mkv"
    monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
    file = tmp_path / filename
    file.write_bytes(b"fixture")
    regression_client.cookies.set("access_token", auth.create_access_token({"sub": "baseline-viewer"}))
    params = {"download": filename, "type": "movie"}
    assert '"tmdb_id": 27' in regression_client.get("/media/27", params=params).text
    assert "window.MEDIA_DOWNLOAD = null" in regression_client.get("/media/13", params=params).text
    file.unlink()
    response = regression_client.get("/media/27", params=params)
    assert response.status_code == 200 and "window.MEDIA_DOWNLOAD = null" in response.text


def test_proxy_can_send_local_file_after_authorization_without_python_copy(client, tmp_path, monkeypatch):
    monkeypatch.setattr(downloads.settings, 'MEDIA_ACCEL_REDIRECT', True)
    folder = tmp_path / 'A series'
    folder.mkdir()
    (folder / 'Episode #1?.mp4').write_bytes(b'0123456789')
    response = client.get('/api/downloads/files/stream', params={'path': 'A series/Episode #1?.mp4'},
                          headers={'X-StreamVault-Sendfile': '1'})
    assert response.status_code == 200
    assert response.content == b''
    assert response.headers['x-accel-redirect'] == '/_streamvault_media/downloads/A%20series/Episode%20%231%3F.mp4'
    assert response.headers['cache-control'] == 'private, no-store'
    # Direct access still works without the cooperating proxy.
    assert client.get('/api/downloads/files/stream', params={'path': 'A series/Episode #1?.mp4'}).content == b'0123456789'


def test_head_local_file_does_not_send_media_body(client, tmp_path):
    (tmp_path / 'video.mp4').write_bytes(b'0123456789')
    response = client.head('/api/downloads/files/stream?path=video.mp4')
    assert response.status_code == 200
    assert response.headers['content-length'] == '10'
    assert not response.content


def test_partial_season_cannot_be_streamed_directly(client, tmp_path):
    folder = tmp_path / "season"
    folder.mkdir()
    (folder / "episode.mkv").write_bytes(b"partial")
    (tmp_path / "season.aria2").touch()
    assert client.get("/api/downloads/files/stream?path=season/episode.mkv").status_code == 409


def test_completed_selected_episode_is_listed_matched_and_streamable(client, tmp_path, monkeypatch):
    job = tmp_path / "3c79b5ee-80fe-4bc3-ad87-5ef97e1e301c"
    season = job / "Mr.Robot.S01"
    season.mkdir(parents=True)
    video = season / "Mr.Robot.S01E01.mkv"
    video.write_bytes(b"complete episode")
    (job / "Mr.Robot.S01.aria2").touch()
    monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {
        "audio": [], "subtitles": [], "duration_seconds": 10,
    })

    library = client.get("/api/downloads/library").json()
    assert [item["name"] for item in library["series"]] == [video.name]
    response = client.get("/api/downloads/files/match", params={
        "title": "Mr. Robot", "media_type": "tv", "season": 1, "episode": 1,
    })
    match = response.json()["match"]
    assert match["relative_path"] == video.relative_to(tmp_path).as_posix()
    playback = client.get(match["url"])
    assert playback.status_code == 200
    assert playback.content == b"complete episode"


def test_library_pagination_has_matching_files_and_groups(client, tmp_path):
    for name in ("Movie.mp4", "Show.S01E01.mkv", "Show.S01E02.mkv"):
        (tmp_path / name).write_bytes(b"video")
    for page in range(1, 4):
        result = client.get(f"/api/downloads/files?page={page}&page_size=1").json()
        assert result["files"] == result["movies"] + result["series"]


def test_library_page_keeps_an_entire_series_together():
    movie = {"media_type": "movie", "relative_path": "Movie.mp4"}
    episodes = [
        {
            "media_type": "series",
            "relative_path": f"Show.S01E{episode:02}.mkv",
            "title": "Show",
            "episode_number": episode,
        }
        for episode in range(1, 71)
    ]

    first_page, page, pages = downloads._paginate_library_items([movie, *episodes], 1, 1)

    assert page == 1
    assert pages == 2
    assert first_page == [movie]
    second_page, _, _ = downloads._paginate_library_items([movie, *episodes], 2, 1)
    assert {item["episode_number"] for item in second_page} == set(range(1, 71))


def test_federated_library_keeps_homonymous_series_separate():
    episodes = [
        {"media_type": "series", "relative_path": f"node:{index}", "title": title, "tmdb_id": identifier}
        for index, (title, identifier) in enumerate([("Show", 21), ("Show", 22), ("Localized show", 21)])
    ]
    first, _, pages = downloads._paginate_library_items(episodes, 1, 1)
    second, _, _ = downloads._paginate_library_items(episodes, 2, 1)
    assert pages == 2
    assert first == [episodes[0], episodes[2]]
    assert second == [episodes[1]]


def test_library_search_finds_numeric_episodes_by_show_title():
    episode = {
        "media_type": "series",
        "name": "01.mkv",
        "relative_path": "The Bear/Season 03/01.mkv",
        "title": "The Bear",
    }

    assert downloads._filter_library_items([episode], "the bear") == [episode]


def test_library_alias_preserves_search_and_pagination_without_redirect(client, tmp_path):
    for name in ("Movie.mp4", "Show.S01E01.mkv", "Show.S01E02.mkv"):
        (tmp_path / name).write_bytes(b"video")
    query = "?q=Show&page=2&page_size=1"
    response = client.get("/api/downloads/library" + query, follow_redirects=False)
    assert response.status_code == 200
    assert response.json() == client.get("/api/downloads/files" + query).json()


def test_library_job_filter_returns_only_files_from_that_download(client, tmp_path):
    job = '00000000-0000-4000-8000-000000000001'
    other = '00000000-0000-4000-8000-000000000002'
    for folder in (job, other):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / 'Show.S01E01.mp4').write_bytes(b'video')
    (tmp_path / job / 'Show.S01E02.mp4').write_bytes(b'video')
    response = client.get('/api/downloads/library', params={'job': job})
    assert response.status_code == 200
    result = response.json()
    assert result['total'] == 2
    assert {item['relative_path'] for item in result['series']} == {
        f'{job}/Show.S01E01.mp4', f'{job}/Show.S01E02.mp4',
    }
    assert client.get('/api/downloads/library', params={'job': '../private'}).status_code == 422


def test_library_filters_before_paginating_and_keeps_series_together(client, tmp_path):
    for name in ("Movie.mp4", "Alpha.S01E01.mkv", "Alpha.S01E02.mkv", "Beta.S02E01.mkv"):
        (tmp_path / name).write_bytes(b"video")

    result = client.get("/api/downloads/library", params={
        "media_type": "series", "sort": "title", "page_size": 1, "page": 2,
    }).json()
    assert result["total"] == 3
    assert result["pages"] == 2
    assert [item["title"] for item in result["files"]] == ["Beta"]

    result = client.get("/api/downloads/library", params={
        "media_type": "series", "q": "alpha", "sort": "title", "page_size": 1,
    }).json()
    assert result["pages"] == 1
    assert result["total"] == 2
    assert {item["episode_number"] for item in result["series"]} == {1, 2}


@pytest.mark.parametrize("sort,expected", [
    ("title", ["Alpha", "Beta", "Zeta"]),
    ("recent", ["Beta", "Zeta", "Alpha"]),
    ("size", ["Zeta", "Alpha", "Beta"]),
])
def test_library_sorts_logical_entries_before_pagination(client, tmp_path, sort, expected):
    for name, modified, size in [
        ("Zeta.mkv", 2, 20), ("Alpha.S01E01.mkv", 1, 6),
        ("Alpha.S01E02.mkv", 1, 6), ("Beta.mkv", 3, 10),
    ]:
        path = tmp_path / name
        path.write_bytes(b"x" * size)
        os.utime(path, (modified, modified))
    titles = []
    for page in range(1, 4):
        result = client.get("/api/downloads/library", params={"sort": sort, "page": page, "page_size": 1}).json()
        titles.append(result["files"][0]["title"])
    assert titles == expected


@pytest.mark.parametrize("params", [{"media_type": "invalid"}, {"sort": "invalid"}])
def test_library_rejects_unknown_filters(client, params):
    assert client.get("/api/downloads/library", params=params).status_code == 422


def test_library_alias_deletes_file_without_redirect(client, tmp_path):
    video = tmp_path / "Movie.mp4"
    video.write_bytes(b"video")
    client.app.dependency_overrides[downloads.get_current_admin] = lambda: SimpleNamespace(is_admin=True)
    response = client.delete("/api/downloads/library?path=Movie.mp4", follow_redirects=False)
    assert response.status_code == 200
    assert not video.exists()


def test_playback_uses_direct_compatible_video_without_ffmpeg(client, tmp_path, monkeypatch):
    (tmp_path / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {
        "audio": [{"stream_index": 1, "codec": "aac"}], "video_codec": "h264",
        "subtitles": [], "duration_seconds": 120,
    })
    response = client.get("/api/downloads/files/playback?path=video.mp4&start=30")
    assert response.status_code == 200
    data = response.json()
    assert data["mode"] == "file"
    assert "/files/stream?" in data["url"]
    assert data["offset"] == 0


def test_playback_returns_explicit_offset_for_uncached_remux(client, tmp_path, monkeypatch):
    (tmp_path / "episode.mkv").write_bytes(b"video")
    monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {
        "audio": [{"stream_index": 1, "codec": "ac3"}], "video_codec": "h264",
        "subtitles": [], "duration_seconds": 120,
    })
    monkeypatch.setattr(downloads.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    result = client.get("/api/downloads/files/playback?path=episode.mkv&start=30").json()
    assert result["mode"] == "stream"
    assert result["offset"] == 30
    assert "start=30" in result["url"]
    assert "force_stream=true" in result["url"]


def test_high_bit_depth_h264_is_converted_instead_of_assumed_browser_safe(client, tmp_path, monkeypatch):
    (tmp_path / 'video.mp4').write_bytes(b'video')
    tracks = {'audio': [], 'subtitles': [], 'video_codec': 'h264',
              'video_pixel_format': 'yuv420p10le', 'duration_seconds': 120}
    monkeypatch.setattr(downloads, '_probe_media_tracks', lambda _: tracks)
    monkeypatch.setattr(downloads.shutil, 'which', lambda _: 'ffmpeg')
    result = client.get('/api/downloads/files/playback?path=video.mp4').json()
    assert result['mode'] == 'stream'
    assert 'libx264' in downloads._encoding_args(tracks, '0:a:0?')


def test_match_can_select_exact_release_path(client, tmp_path, monkeypatch):
    (tmp_path / "Movie.720p.mp4").write_bytes(b"first")
    (tmp_path / "Movie.1080p.mp4").write_bytes(b"second")
    monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {
        "audio": [], "subtitles": [], "duration_seconds": 10,
    })
    response = client.get("/api/downloads/files/match?title=Movie&path=Movie.720p.mp4")
    assert response.json()["match"]["relative_path"] == "Movie.720p.mp4"


def test_match_keeps_nested_numeric_episode_classification(client, tmp_path, monkeypatch):
    episode = tmp_path / "7987d205-0d7e-46e8-bf68-2e2fc3c32570" / "Severance" / "Season 02"
    episode.mkdir(parents=True)
    (episode / "01.mkv").write_bytes(b"episode")
    monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {
        "audio": [], "subtitles": [], "duration_seconds": 10,
    })

    response = client.get(
        "/api/downloads/files/match?title=Severance&path=7987d205-0d7e-46e8-bf68-2e2fc3c32570/Severance/Season%2002/01.mkv"
    )

    assert response.status_code == 200
    match = response.json()["match"]
    assert match["title"] == "Severance"
    assert match["media_type"] == "series"
    assert match["season_number"] == 2
    assert match["episode_number"] == 1


def test_media_probe_is_cached_by_file_identity(tmp_path, monkeypatch):
    file = tmp_path / "video.mkv"
    file.write_bytes(b"video")
    from unittest.mock import Mock
    probe = Mock(return_value=SimpleNamespace(stdout='{"streams": [], "format": {"duration": "10"}}'))
    monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(downloads.subprocess, "run", probe)
    downloads._probe_media_tracks(file)
    downloads._probe_media_tracks(file)
    assert probe.call_count == 1
    file.write_bytes(b"changed video")
    downloads._probe_media_tracks(file)
    assert probe.call_count == 2


def test_media_probe_reuses_the_persisted_tracks_after_memory_cache_is_cleared(client, tmp_path, monkeypatch):
    file = tmp_path / "video.mkv"
    file.write_bytes(b"video")
    downloads.get_index(tmp_path).sync_paths([file])
    probe = Mock(return_value=SimpleNamespace(
        stdout='{"streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}], "format": {"duration": "10"}}'
    ))
    monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(downloads.subprocess, "run", probe)
    try:
        assert downloads._probe_media_tracks(file)["video_codec"] == "h264"
        downloads._cached_media_tracks.cache_clear()
        assert downloads._probe_media_tracks(file)["duration_seconds"] == 10
        assert probe.call_count == 1
        file.write_bytes(b"replacement")
        downloads.get_index(tmp_path).sync_paths([file])
        downloads._probe_media_tracks(file)
        assert probe.call_count == 2
    finally:
        downloads._cached_media_tracks.cache_clear()


def test_concurrent_metadata_requests_share_one_probe(tmp_path, monkeypatch):
    import concurrent.futures
    import time
    media = tmp_path / 'parallel.mkv'
    media.write_bytes(b'video')
    def slow_probe(*args, **kwargs):
        time.sleep(.05)
        return SimpleNamespace(stdout='{"streams": [], "format": {"duration": "10"}}')
    probe = Mock(side_effect=slow_probe)
    monkeypatch.setattr(downloads.shutil, 'which', lambda _: 'ffprobe')
    monkeypatch.setattr(downloads.subprocess, 'run', probe)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as workers:
        results = list(workers.map(downloads._probe_media_tracks, [media] * 6))
    assert all(result['duration_seconds'] == 10 for result in results)
    assert probe.call_count == 1


def test_transient_probe_timeout_does_not_poison_metadata_cache(tmp_path, monkeypatch):
    import subprocess
    path = tmp_path / 'temporary-timeout.mkv'
    path.write_bytes(b'video')
    probe = Mock(side_effect=[subprocess.TimeoutExpired('ffprobe', 8),
                            SimpleNamespace(stdout='{"streams": [], "format": {"duration": "10"}}')])
    monkeypatch.setattr(downloads.shutil, 'which', lambda _: 'ffprobe')
    monkeypatch.setattr(downloads.subprocess, 'run', probe)
    assert downloads._probe_media_tracks(path)['duration_seconds'] == 0
    assert downloads._probe_media_tracks(path)['duration_seconds'] == 10
    assert probe.call_count == 2


def test_embedded_subtitles_coalesce_requests_and_limit_concurrent_processes(tmp_path, monkeypatch):
    import httpx
    monkeypatch.setattr(downloads.settings, 'DOWNLOADS_ROOT', str(tmp_path))
    monkeypatch.setattr(downloads.settings, 'MEDIA_STORAGE_PATH', str(tmp_path / 'cache'))
    (tmp_path / 'video.mkv').write_bytes(b'video')
    monkeypatch.setattr(downloads, '_probe_media_tracks', lambda _: {
        'audio': [], 'subtitles': [{'stream_index': number, 'codec': 'subrip'} for number in (1, 2, 3)]})
    monkeypatch.setattr(downloads.shutil, 'which', lambda _: 'ffmpeg')
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        running = maximum = launches = 0
        async def launch(*args, **kwargs):
            nonlocal running, maximum, launches
            running += 1
            launches += 1
            maximum = max(maximum, running)
            if running == 2:
                entered.set()
            Path(args[-1]).write_text('WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n')
            process = SimpleNamespace(returncode=None, communicate=AsyncMock())
            async def wait():
                nonlocal running
                await release.wait()
                running -= 1
                process.returncode = 0
            process.wait = wait
            return process
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
        app = FastAPI()
        app.include_router(downloads.router)
        app.dependency_overrides[downloads.get_current_user] = lambda: SimpleNamespace(is_admin=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            tasks = [asyncio.create_task(client.get('/api/downloads/files/embedded-subtitle',
                     params={'path': 'video.mkv', 'stream': number})) for number in (1, 1, 2, 3)]
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                assert launches == 2
            finally:
                release.set()
            responses = await asyncio.gather(*tasks)
            assert all(response.status_code == 200 for response in responses)
            assert all('Hello' in response.text for response in responses)
            assert launches == 3 and maximum == 2
    asyncio.run(scenario())


def test_federated_first_playback_of_uncached_video_has_numeric_offset(tmp_path, monkeypatch):
    from routers import federation
    (tmp_path / 'episode.mkv').write_bytes(b'video')
    monkeypatch.setattr(downloads.settings, 'DOWNLOADS_ROOT', str(tmp_path))
    monkeypatch.setattr(downloads.settings, 'MEDIA_STORAGE_PATH', str(tmp_path / 'cache'))
    monkeypatch.setattr(downloads, '_probe_media_tracks', lambda _: {
        'audio': [], 'subtitles': [], 'video_codec': 'h264', 'duration_seconds': 120})
    monkeypatch.setattr(downloads.shutil, 'which', lambda _: 'ffmpeg')
    monkeypatch.setattr(federation, '_relative', AsyncMock(return_value='episode.mkv'))
    result = asyncio.run(federation.media_metadata('fixture', prepare_playback=True))
    assert result['playback']['mode'] == 'stream'
    assert result['playback']['offset'] == 0
    assert isinstance(result['playback']['offset'], (int, float))


def test_cached_remux_does_not_change_a_pinned_stream_offset(tmp_path, monkeypatch):
    async def scenario():
        media = tmp_path / "episode.mkv"
        media.write_bytes(b"video")
        monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
        monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(tmp_path / "cache"))
        monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {
            "audio": [{"stream_index": 1, "codec": "aac"}], "video_codec": "h264",
        })
        monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffmpeg")
        cached = downloads._remux_cache_path(media, "0:1")
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"cached full file")
        slots = asyncio.Semaphore(1)
        monkeypatch.setattr(downloads, "_live_remux_slots", slots)
        process = SimpleNamespace(returncode=0, stdout=SimpleNamespace(read=AsyncMock(side_effect=[b"fragment", b""])), wait=AsyncMock(), communicate=AsyncMock())
        launch = AsyncMock(return_value=process)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        response = await downloads.remux_downloaded_media("episode.mkv", audio=1, start=30, force_stream=True)
        assert b"".join([part async for part in response.body_iterator]) == b"fragment"
        args = launch.call_args.args
        assert "-ss" in args
        assert "-threads" in args
        assert not slots.locked()
    asyncio.run(scenario())


def test_disconnect_before_first_body_chunk_releases_remux_slot(tmp_path, monkeypatch):
    async def scenario():
        media = tmp_path / "video.mkv"
        media.write_bytes(b"video")
        monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
        monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {"audio": []})
        monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffmpeg")
        monkeypatch.setattr(downloads, "_ensure_background_remux", lambda *_: None)
        slots = asyncio.Semaphore(1)
        monkeypatch.setattr(downloads, "_live_remux_slots", slots)
        response = await downloads.remux_downloaded_media("video.mkv", start=0)

        async def send(message):
            raise OSError("Client disconnected before response headers")

        async def receive():
            return {"type": "http.disconnect"}

        try:
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        except Exception as exc:
            from starlette.requests import ClientDisconnect
            assert isinstance(exc, (OSError, ClientDisconnect))
        assert not slots.locked()
    asyncio.run(scenario())


def test_disconnect_while_waiting_for_first_body_chunk_closes_stream():
    from services.streaming_response import ClosingStreamingResponse

    async def scenario():
        reading = asyncio.Event()
        cleanup = AsyncMock()

        async def content():
            reading.set()
            await asyncio.Event().wait()
            yield b"body"

        async def receive():
            await reading.wait()
            return {"type": "http.disconnect"}

        response = ClosingStreamingResponse(content(), cleanup=cleanup)
        send = AsyncMock()
        await asyncio.wait_for(
            response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send),
            timeout=1,
        )
        cleanup.assert_awaited_once()
        assert [call.args[0]["type"] for call in send.await_args_list] == ["http.response.start"]

    asyncio.run(scenario())


@pytest.mark.parametrize("process_exit", [0, 1])
def test_live_playback_defers_cache_encoding_until_stream_closes(tmp_path, monkeypatch, process_exit):
    async def scenario():
        media = tmp_path / "video.mkv"
        media.write_bytes(b"video")
        monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
        monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(tmp_path / "cache"))
        monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {"audio": [], "video_codec": "hevc"})
        monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffmpeg")
        monkeypatch.setattr(downloads, "_live_remux_slots", asyncio.Semaphore(1))
        schedule_cache = Mock()
        monkeypatch.setattr(downloads, "_ensure_background_remux", schedule_cache)
        process = SimpleNamespace(returncode=process_exit, stdout=SimpleNamespace(
            read=AsyncMock(side_effect=[b"fragment", b""])), wait=AsyncMock(return_value=process_exit), communicate=AsyncMock())
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
        response = await downloads.remux_downloaded_media("video.mkv", start=0)
        schedule_cache.assert_not_called()
        if process_exit:
            with pytest.raises(RuntimeError, match="conversion failed"):
                [part async for part in response.body_iterator]
        else:
            assert b"".join([part async for part in response.body_iterator]) == b"fragment"
        if process_exit:
            schedule_cache.assert_not_called()
        else:
            schedule_cache.assert_called_once()
    asyncio.run(scenario())


def test_abandoned_video_transcode_does_not_start_a_background_encode(tmp_path, monkeypatch):
    async def scenario():
        (tmp_path / "Show.S01E02.mkv").write_bytes(b"video")
        monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
        monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(tmp_path / "cache"))
        monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {"audio": [], "video_codec": "hevc"})
        monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffmpeg")
        monkeypatch.setattr(downloads, "_live_remux_slots", asyncio.Semaphore(1))
        schedule_cache = Mock()
        monkeypatch.setattr(downloads, "_ensure_background_remux", schedule_cache)
        process = SimpleNamespace(returncode=0, stdout=SimpleNamespace(
            read=AsyncMock(return_value=bytes(4 * 1024**2))), communicate=AsyncMock())
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
        response = await downloads.remux_downloaded_media("Show.S01E02.mkv", start=0)
        await anext(response.body_iterator)
        await response.body_iterator.aclose()
        schedule_cache.assert_not_called()
        assert downloads.playback_activity()["live_conversions"] == 0

    asyncio.run(scenario())


def test_software_playback_limits_work_before_tone_mapping():
    tracks = {"video_codec": "hevc", "video_width": 3840, "video_height": 2160,
              "video_fps": 60, "video_color_transfer": "smpte2084", "audio": []}
    args = downloads._encoding_args(tracks, "0:a:0?", live=True)
    filters = args[args.index("-vf") + 1]
    assert filters.startswith("fps=30,scale=1280:720")
    assert "tonemap=" in filters
    assert args[args.index("-threads:v") + 1] == "2"
    assert "-vf" not in downloads._encoding_args({**tracks, "video_codec": "h264",
        "video_color_transfer": "bt709", "video_pixel_format": "yuv420p"}, "0:a:0?", live=True)


def test_new_playback_stops_existing_background_encoder(tmp_path, monkeypatch):
    async def scenario():
        (tmp_path / "video.mkv").write_bytes(b"video")
        monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
        monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {"audio": []})
        monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffmpeg")
        monkeypatch.setattr(downloads, "_live_remux_slots", asyncio.Semaphore(1))
        monkeypatch.setattr(downloads, "_ensure_background_remux", lambda *_: None)
        stopped = asyncio.Event()

        async def encode():
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        task = asyncio.create_task(encode())
        queued = asyncio.create_task(asyncio.Event().wait())
        monkeypatch.setattr(downloads, "_background_remux_tasks", {"old": task, "queued": queued})
        monkeypatch.setattr(downloads, "_active_background_remux", task)
        await asyncio.sleep(0)
        response = await downloads.remux_downloaded_media("video.mkv", start=0)
        try:
            assert stopped.is_set(), "Background encoding must not compete with playback"
            assert not queued.done(), "Unstarted cache work should keep its place"
        finally:
            await response.aclose()
            task.cancel()
            queued.cancel()
            await asyncio.gather(task, queued, return_exceptions=True)
    asyncio.run(scenario())


def test_queued_background_remux_waits_until_playback_closes(tmp_path, monkeypatch):
    async def scenario():
        media = tmp_path / "video.mkv"
        media.write_bytes(b"video")
        cache = tmp_path / "cache"
        monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
        monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(cache))
        monkeypatch.setattr(downloads, "_probe_media_tracks", lambda _: {"audio": []})
        monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffmpeg")
        monkeypatch.setattr(downloads, "_live_remux_slots", asyncio.Semaphore(1))
        monkeypatch.setattr(downloads, "_background_remux_slots", asyncio.Semaphore(1))
        monkeypatch.setattr(downloads, "_live_remux_finished", None)
        build = AsyncMock()
        monkeypatch.setattr(downloads, "_build_remux_cache", build)

        response = await downloads.remux_downloaded_media("video.mkv", start=0)
        yield_to_queue = asyncio.sleep
        monkeypatch.setattr(downloads.asyncio, "sleep", AsyncMock())
        queued = asyncio.create_task(downloads._run_background_remux(media, "0:a:0?", cache / "video.mp4"))
        try:
            await yield_to_queue(0)
            build.assert_not_called()
            await response.aclose()
            await asyncio.wait_for(queued, timeout=1)
            build.assert_awaited_once()
        finally:
            await response.aclose()
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)

    asyncio.run(scenario())


def test_playback_tracks_do_not_wait_for_library_writer(client, tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    movie = tmp_path / "busy.mkv"
    movie.write_bytes(b"video")
    index = downloads.get_index(tmp_path)
    index.sync_paths([movie])
    probe = Mock(return_value=SimpleNamespace(
        stdout='{"streams":[{"index":0,"codec_type":"video","codec_name":"h264"}],"format":{"duration":"120"}}'))
    monkeypatch.setattr(downloads.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(downloads.subprocess, "run", probe)
    downloads._probe_media_tracks(movie)
    downloads._cached_media_tracks.cache_clear()
    with index.connect() as db:
        db.execute("UPDATE entries SET accessed_at=?", (time.time() - 120,))
    with ThreadPoolExecutor(1) as pool:
        with index.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            result = pool.submit(downloads._probe_media_tracks, movie)
            assert result.result(timeout=1)["duration_seconds"] == 120
    assert probe.call_count == 1


def test_native_playback_resolves_disk_paths_off_event_loop(client, tmp_path, monkeypatch):
    original = downloads.resolve_library_path

    def resolve(*args):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return original(*args)

    monkeypatch.setattr(downloads, 'resolve_library_path', resolve)
    (tmp_path / 'clip.mp4').write_bytes(b'local')
    assert client.get('/api/downloads/files/stream?path=clip.mp4').content == b'local'
    assert asyncio.run(downloads._playable_path('clip.mp4')) == tmp_path / 'clip.mp4'
