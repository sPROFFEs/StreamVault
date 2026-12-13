"""Exercise real media tools when available, using only generated local data."""
import asyncio
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import pytest

from routers import downloads
from services import torrent_service as torrents
from services.media_library import find_matching_media, is_incomplete_media, scan_media_library


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg tools required")
def test_http_worker_verifies_and_publishes_a_real_video(tmp_path, monkeypatch):
    from services import download_service

    media = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:d=1",
                    "-c:v", "mpeg4", str(media)], check=True, timeout=10)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    library = tmp_path / "downloads"
    monkeypatch.setattr(download_service, "DOWNLOADS_DIR", str(library))

    async def transfer():
        service = download_service.DownloadService()
        job_id = service.start_download(f"http://127.0.0.1:{server.server_port}/clip.mp4", "Clip")
        await asyncio.wait_for(service._bg_tasks[job_id], 25)
        result = service.get_job(job_id)
        assert result["state"] == "completed", result["error"]
        assert len(scan_media_library(library)["files"]) == 1
        from pathlib import Path
        assert Path(result["local_path"]).read_bytes() == media.read_bytes()

    try:
        asyncio.run(transfer())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg tools required")
@pytest.mark.parametrize('video_args', [
    ['-c:v', 'mpeg4'],
    ['-c:v', 'libx264', '-pix_fmt', 'yuv420p10le', '-profile:v', 'high10'],
], ids=['unsupported-codec', 'h264-10bit'])
def test_real_video_conversion_and_seekable_cache(tmp_path, monkeypatch, video_args):
    source = tmp_path / "sample.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "4", *video_args, "-threads", "1", "-c:a", "ac3", str(source),
    ], check=True, capture_output=True, timeout=15)
    monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(tmp_path / "cache"))
    cached = downloads._remux_cache_path(source, "0:1")
    asyncio.run(downloads._build_remux_cache(source, "0:1", cached))
    assert cached.is_file()
    tracks = downloads._probe_media_tracks(cached)
    assert tracks["video_codec"] == "h264"
    assert tracks['video_pixel_format'] == 'yuv420p'
    assert tracks["audio"][0]["codec"] == "aac"
    assert 3.9 < tracks["duration_seconds"] < 4.2
    content = cached.read_bytes()
    assert content.index(b"moov") < content.index(b"mdat")
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(cached), "-f", "null", "-"],
                   check=True, capture_output=True, timeout=15)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg tools required")
@pytest.mark.parametrize("audio_codec, hardware_fallback, fps", [("ac3", False, 10), ("aac", False, 50), ("ac3", True, 10)])
def test_live_conversion_produces_decodable_fragments(tmp_path, monkeypatch, audio_codec, hardware_fallback, fps):
    source = tmp_path / 'sample.mkv'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=size=2048x1152:rate={fps}',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '4',
        '-c:v', 'mpeg4', '-threads', '1', '-c:a', audio_codec, str(source),
    ], check=True, capture_output=True, timeout=30)
    monkeypatch.setattr(downloads.settings, 'DOWNLOADS_ROOT', str(tmp_path))
    monkeypatch.setattr(downloads.settings, 'MEDIA_STORAGE_PATH', str(tmp_path / 'cache'))
    monkeypatch.setattr(downloads.settings, 'VIDEO_SOFTWARE_MAX_HEIGHT', 720)
    monkeypatch.setattr(downloads, '_ensure_background_remux', lambda *_: None)
    if hardware_fallback:
        from services.system_monitor import _playback
        failures = _playback["hardware_fallbacks"]
        monkeypatch.setattr(downloads.settings, "VIDEO_ENCODER", "vaapi")
        monkeypatch.setattr(downloads.settings, "VIDEO_RENDER_DEVICE", str(tmp_path / "missing-render-device"))
    async def stream():
        response = await downloads.remux_downloaded_media('sample.mkv', start=1.5, force_stream=True)
        return b''.join([chunk async for chunk in response.body_iterator])
    output = tmp_path / 'fragments.mp4'
    output.write_bytes(asyncio.run(stream()))
    tracks = downloads._probe_media_tracks(output)
    assert (tracks['video_width'], tracks['video_height']) == (1280, 720)
    assert tracks['video_fps'] == pytest.approx(min(30, fps), abs=.15)
    assert 2.4 <= tracks['duration_seconds'] <= 2.7
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-'],
                   check=True, capture_output=True, timeout=15)
    if hardware_fallback:
        assert _playback["hardware_fallbacks"] == failures + 1


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg tools required")
def test_hevc_capable_client_can_play_mkv_without_reencoding_video(tmp_path, monkeypatch):
    source = tmp_path / "movie.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24",
        "-t", "3", "-an", "-c:v", "libx265", "-pix_fmt", "yuv420p10le",
        "-x265-params", "pools=1:frame-threads=1:log-level=error", str(source),
    ], check=True, capture_output=True, timeout=20)
    monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
    monkeypatch.setattr(downloads.settings, "MEDIA_STORAGE_PATH", str(tmp_path / "cache"))
    monkeypatch.setattr(downloads, "_ensure_background_remux", lambda *args, **kwargs: None)

    async def stream():
        match = (await downloads.match_downloaded_media("", path=source.name))["match"]
        assert 'hvc1.2.4.' in match["hevc"]["contentType"]
        default = await downloads.prepare_local_playback(source.name, start=0)
        assert "hevc=true" not in default["url"]
        descriptor = await downloads.prepare_local_playback(source.name, start=0, hevc=True)
        assert descriptor["video_codec"] == "hevc"
        assert "hevc=true" in descriptor["url"]
        response = await downloads.remux_downloaded_media(source.name, start=0, force_stream=True, hevc=True)
        return b"".join([chunk async for chunk in response.body_iterator])

    output = tmp_path / "copied.mp4"
    output.write_bytes(asyncio.run(stream()))
    tracks = downloads._probe_media_tracks(output)
    assert (tracks["video_codec"], tracks["video_pixel_format"], tracks["video_tag"]) == ("hevc", "yuv420p10le", "hvc1")
    assert 2.9 <= tracks["duration_seconds"] <= 3.2
    normal = downloads._remux_cache_path(source, "0:a:0?")
    assert downloads._remux_cache_path(source, "0:a:0?", hevc=True) != normal


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg tools required')
@pytest.mark.parametrize('transfer', ['smpte2084', 'arib-std-b67'])
def test_live_hdr_conversion_outputs_sdr_for_incompatible_clients(tmp_path, monkeypatch, transfer):
    source = tmp_path / 'sample.mkv'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=24',
        '-t', '1', '-an', '-c:v', 'libx265', '-pix_fmt', 'yuv420p10le',
        '-x265-params', f'pools=1:frame-threads=1:log-level=error:colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc',
        str(source),
    ], check=True, capture_output=True, timeout=15)
    monkeypatch.setattr(downloads.settings, 'DOWNLOADS_ROOT', str(tmp_path))
    monkeypatch.setattr(downloads.settings, 'MEDIA_STORAGE_PATH', str(tmp_path / 'cache'))
    monkeypatch.setattr(downloads, '_ensure_background_remux', lambda *_: None)
    assert downloads._probe_media_tracks(source)['video_color_transfer'] == transfer

    async def stream():
        response = await downloads.remux_downloaded_media(source.name, start=0, force_stream=True)
        return b''.join([chunk async for chunk in response.body_iterator])

    output = tmp_path / 'sdr.mp4'
    output.write_bytes(asyncio.run(stream()))
    result = subprocess.run([
        'ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
        'stream=codec_name,pix_fmt,color_space,color_transfer,color_primaries', '-of', 'json', str(output),
    ], check=True, capture_output=True, timeout=10)
    assert json.loads(result.stdout)['streams'] == [{
        'codec_name': 'h264', 'pix_fmt': 'yuv420p', 'color_space': 'bt709',
        'color_transfer': 'bt709', 'color_primaries': 'bt709',
    }]
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-'],
                   check=True, capture_output=True, timeout=10)


def _bencode(value):
    if isinstance(value, int):
        return f"i{value}e".encode()
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, list):
        return b"l" + b"".join(_bencode(item) for item in value) + b"e"
    return b"d" + b"".join(_bencode(key) + _bencode(value[key]) for key in sorted(value)) + b"e"


@pytest.mark.skipif(not shutil.which("aria2c"), reason="aria2 required")
@pytest.mark.parametrize("file_idx", [0, 1, None])
def test_real_magnet_selects_episode_or_whole_season(tmp_path, monkeypatch, file_idx):
    seed_dir = tmp_path / "seed"
    season = seed_dir / "Show.S01"
    season.mkdir(parents=True)
    payloads = [os.urandom(180_000), os.urandom(220_000)]
    names = ["Show.S01E01.mkv", "Show.S01E02.mkv"]
    for name, data in zip(names, payloads):
        (season / name).write_bytes(data)
    combined = b"".join(payloads)
    info = {
        b"name": b"Show.S01", b"piece length": 16384,
        b"pieces": b"".join(hashlib.sha1(combined[i:i + 16384]).digest() for i in range(0, len(combined), 16384)),
        b"files": [{b"length": len(data), b"path": [name.encode()]} for name, data in zip(names, payloads)],
    }
    info_hash = hashlib.sha1(_bencode(info)).hexdigest()
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        seed_port = port_socket.getsockname()[1]

    class Tracker(BaseHTTPRequestHandler):
        def do_GET(self):
            data = _bencode({b"interval": 1, b"peers": socket.inet_aton("127.0.0.1") + struct.pack("!H", seed_port)})
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Tracker)
    tracker = f"http://127.0.0.1:{server.server_port}/announce"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    metadata = tmp_path / "sample.torrent"
    metadata.write_bytes(_bencode({b"announce": tracker.encode(), b"info": info}))
    seeder = subprocess.Popen([
        "aria2c", "--no-conf=true", f"--dir={seed_dir}", f"--listen-port={seed_port}",
        "--seed-time=60", "--bt-seed-unverified=true", "--enable-dht=false",
        "--enable-dht6=false", "--enable-peer-exchange=false", "--bt-enable-lpd=false", str(metadata),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    original_command = torrents.build_aria2_command

    def local_command(*args):
        command = original_command(*args)
        command.insert(-1, "--enable-dht=false")
        command.insert(-1, "--enable-peer-exchange=false")
        return command

    monkeypatch.setattr(torrents, "build_aria2_command", local_command)
    monkeypatch.setattr(torrents, "DOWNLOADS_DIR", str(tmp_path / "downloads"))

    async def transfer():
        from services.download_limits import TransferSlots
        monkeypatch.setattr(torrents, "download_slots", TransferSlots(1))
        service = torrents.TorrentService()
        job_id = service.start_torrent_download(
            "Show", f"magnet:?xt=urn:btih:{info_hash}&tr={quote(tracker, safe='')}", info_hash, file_idx,
        )
        job = service._jobs[job_id]
        await asyncio.wait_for(service._bg_tasks[job_id], timeout=45)
        assert job.status == "completed", job.error_msg
        expected = range(2) if file_idx is None else [file_idx]
        assert len(job.local_paths) == len(expected)
        for index in expected:
            path = next(path for path in job.local_paths if path.endswith(names[index]))
            from pathlib import Path
            assert Path(path).read_bytes() == payloads[index]
        assert not (tmp_path / "downloads" / job.id / ".streamvault-incomplete").exists()
        library_root = tmp_path / "downloads"
        library = scan_media_library(library_root)
        assert {item["name"] for item in library["series"]} == {names[index] for index in expected}
        for index in expected:
            match = find_matching_media(library_root, "Show", "tv", season=1, episode=index + 1)
            assert match is not None
            assert not is_incomplete_media(library_root / match["relative_path"], library_root)

    try:
        asyncio.run(transfer())
    finally:
        seeder.terminate()
        try:
            seeder.wait(timeout=5)
        except subprocess.TimeoutExpired:
            seeder.kill()
            seeder.wait()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
