"""
Downloads router — gestiona descargas yt-dlp y torrent, con SSE para progreso en tiempo real.

Endpoints:
  POST /api/downloads/start              → yt-dlp (YouTube, URLs HTTP)
  POST /api/downloads/start-torrent      → aria2c (magnet links / torrents)
  GET  /api/downloads/jobs               → lista todos los trabajos
  GET  /api/downloads/jobs/{id}          → estado de un trabajo
  DELETE /api/downloads/jobs/{id}        → cancela un torrent activo
  GET  /api/downloads/progress/{id}      → SSE: progreso en tiempo real
  GET  /api/downloads/notifications      → SSE: notificaciones globales (descarga completa)
  GET  /api/downloads/files              → lista archivos en disco
  DELETE /api/downloads/files            → elimina un archivo del disco
"""

import asyncio
from contextlib import AsyncExitStack, ExitStack
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from uuid import uuid4
from urllib.parse import quote
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse, Response
from pydantic import BaseModel, Field

from services.download_service import DownloadService
from services.video_encoding import HDR_TRANSFERS, SDR_COLOR_ARGS, hardware_h264, sdr_tonemap_filter
from services.torrent_service import torrent_service
from services.download_client import downloader_client
from services.download_identity import DownloadIdentity
from services.download_limits import stop_process
from services.download_queue import TERMINAL, completed_movie_download_title
from services.streaming_response import ClosingStreamingResponse
from services.storage_policy import get_global_download_quota_gb, get_path_size_bytes, invalidate_path_size
from services.storage_policy import ensure_download_space
from services.storage_maintenance import PlaybackFileResponse, protect_cache, reserve_cache_space, touch_cache
from services.storage_reservations import reserve_space_async
from services.media_index import get_index
from services.media_identity import choose_tmdb_candidate, library_series_key, normalized_title, release_year
from services.tmdb_service import tmdb_service
from services.subtitle_sync import SAMPLE_SECONDS, analyse_silences, estimate_delay, subtitle_intervals
from services.media_response import media_file_response
from services.media_work import active_playback_conversion, idle_cache_work
from services.subtitle_content import subtitle_bytes_to_vtt as _subtitle_bytes_to_vtt, download_subtitle, MAX_SUBTITLE_BYTES, SubtitleTooLarge
from services.media_library import (
    VIDEO_EXTENSIONS,
    find_matching_media,
    resolve_library_path,
    scan_media_library,
    sync_library_paths,
    sync_completed_job,
    is_incomplete_media,
    classify_video,
    _sidecar_subtitles,
)
from config import settings
from routers.admin import get_current_admin
from routers.preferences import get_current_user

router = APIRouter(
    prefix="/api/downloads",
    tags=["Downloads"],
    dependencies=[Depends(get_current_user)],
)
download_service = DownloadService()
logger = logging.getLogger(__name__)


def get_download_authorized(user=Depends(get_current_user)):
    """Only admins or users with can_download may start downloads."""
    if not (user.is_admin or getattr(user, "can_download", False)):
        raise HTTPException(403, "Download permission required.")
    return user


# Cola de notificaciones globales: lista de asyncio.Queue, una por cliente SSE conectado
_notification_queues: list[asyncio.Queue] = []
_embed_downloads_in_progress: set[str] = set()
_downloader_listener_task: Optional[asyncio.Task] = None


async def _listen_downloader_events():
    """Single persistent background listener to downloader notifications stream."""
    import httpx
    while True:
        try:
            if not downloader_client.is_remote:
                await asyncio.sleep(5)
                continue
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream("GET", f"{downloader_client.url}/api/downloads/notifications") as stream:
                    async for line in stream.aiter_lines():
                        if line.startswith("data: "):
                            raw = line[6:].strip()
                            try:
                                event = json.loads(raw)
                                if event.get("type") == "download_complete":
                                    await asyncio.to_thread(sync_completed_job, settings.DOWNLOADS_ROOT, event.get("job_id"))
                                elif event.get("type") == "library_updated":
                                    invalidate_path_size(settings.DOWNLOADS_ROOT)
                                await _broadcast_notification(event)
                            except Exception:
                                pass
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("[listener] Downloader stream reconnecting: %s", exc)
            await asyncio.sleep(3)


def _ensure_downloader_listener():
    global _downloader_listener_task
    if downloader_client.is_remote and (_downloader_listener_task is None or _downloader_listener_task.done()):
        try:
            loop = asyncio.get_running_loop()
            _downloader_listener_task = loop.create_task(_listen_downloader_events())
        except RuntimeError:
            pass


async def _broadcast_notification(event: dict):
    """Envía un evento a todos los clientes SSE de notificaciones conectados."""
    dead = []
    for q in _notification_queues:
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        if q in _notification_queues:
            _notification_queues.remove(q)


async def _on_torrent_done(job_dict: dict):
    invalidate_path_size(settings.DOWNLOADS_ROOT)
    await _broadcast_notification({
        "type": "download_complete",
        "title": job_dict.get("title", "Descarga"),
        "job_id": job_dict["id"],
        "local_path": job_dict.get("local_path"),
    })
    # #4: Notify library views to refresh — file list changed.
    await _broadcast_notification({"type": "library_updated"})
    # #10: Auto-fetch subtitles for the downloaded file.
    local_path = job_dict.get("local_path")
    title = job_dict.get("title", "")
    if local_path and title:
        asyncio.create_task(_auto_fetch_subtitles(local_path, title))


async def _auto_fetch_subtitles(local_path: str, title: str):
    """Search OpenSubtitles/Subdl/Wyzie for the downloaded title and save
    the best subtitle as a sidecar .vtt next to the video file."""
    from services.subtitles_service import SubtitlesService
    from services.media_library import classify_video
    try:
        info = classify_video(os.path.basename(local_path))
        media_type = "tv" if info.get("media_type") == "series" else "movie"
        sub_service = SubtitlesService()
        result = await sub_service.search(
            title=title,
            media_type=media_type,
            season=info.get("season_number"),
            episode=info.get("episode_number"),
            language="en",
        )
        items = result.get("items", [])
        if not items:
            logger.info(f"[auto-subs] No subtitles found for '{title}'")
            return
        # Prefer OpenSubtitles (highest quality), then any provider with a URL.
        best = next((i for i in items if i.get("provider") == "OpenSubtitles"), None)
        if best:
            content = await _download_opensubtitles_subtitle(best.get("file_id"))
        else:
            best = items[0]
            content = await _download_remote_subtitle(best.get("stream_url"))
        if not content:
            logger.info(f"[auto-subs] No download URL for subtitle of '{title}'")
            return
        text = await asyncio.to_thread(_subtitle_bytes_to_vtt, content)
        base_path = os.path.splitext(local_path)[0]
        sub_path = f"{base_path}.en.vtt"
        with open(sub_path, "w", encoding="utf-8") as f:
            f.write(text)
        logger.info(f"[auto-subs] Saved subtitle for '{title}' → {sub_path}")
    except Exception as exc:
        logger.warning(f"[auto-subs] Failed for '{title}': {exc}")


async def _download_opensubtitles_subtitle(file_id: int) -> bytes | None:
    """Download an OpenSubtitles file via the /download endpoint and return
    raw bytes (may be zip/gzip)."""
    import httpx
    from config import settings
    # Use per-request env key; per-user keys are not available in this
    # background task context.
    key = settings.OPENSUBTITLES_API_KEY
    if not key or not file_id:
        return None
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            auth_resp = await client.post(
                "https://api.opensubtitles.com/api/v1/download",
                headers={"Api-Key": key, "User-Agent": settings.OPENSUBTITLES_USER_AGENT},
                json={"file_id": file_id},
            )
            if not auth_resp.is_success:
                logger.warning(f"[auto-subs] OpenSubtitles download auth failed: {auth_resp.status_code}")
                return None
            dl_url = auth_resp.json().get("link")
            if not dl_url:
                return None
            content, _ = await download_subtitle(client, dl_url)
            return content
    except Exception as exc:
        logger.warning(f"[auto-subs] OpenSubtitles download error: {exc}")
    return None


async def _download_remote_subtitle(url: str) -> bytes | None:
    """Download a subtitle from a direct URL (Subdl/Wyzie)."""
    import httpx
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            content, _ = await download_subtitle(client, url)
            return content
    except Exception as exc:
        logger.warning(f"[auto-subs] Remote subtitle download error: {exc}")
    return None


torrent_service.on_completion(_on_torrent_done)
if not downloader_client.is_remote:
    downloader_client.local_download_service.on_completion(_on_torrent_done)


# ------------------------------------------------------------------ #
# Schemas                                                             #
# ------------------------------------------------------------------ #

class YtDlpRequest(BaseModel):
    url: str
    title: str
    quality: Optional[str] = "best"
    type: Optional[str] = "video"
    priority: int = Field(0, ge=-1, le=1)
    media: DownloadIdentity | None = None


class TorrentRequest(BaseModel):
    title: str
    magnet: str
    info_hash: Optional[str] = None
    file_idx: Optional[int] = Field(None, ge=0)
    size_bytes: Optional[int] = Field(None, ge=0)
    priority: int = Field(0, ge=-1, le=1)
    media: DownloadIdentity | None = None


# ------------------------------------------------------------------ #
# Endpoints                                                           #
# ------------------------------------------------------------------ #

class EmbedDownloadRequest(BaseModel):
    embed_url: str
    title: str
    quality: str = "best"
    referer: Optional[str] = None
    priority: int = Field(0, ge=-1, le=1)
    media: DownloadIdentity | None = None


@router.post("/start-from-embed")
async def start_embed_download(req: EmbedDownloadRequest, user=Depends(get_download_authorized)):
    """Extrae el stream m3u8 del embed y lo pone en cola de descargas con yt-dlp."""
    await _check_download_quota()
    from services.m3u8_sniffer_service import sniffer

    try:
        sniffed = await sniffer.sniff(req.embed_url, referer=req.referer, timeout_s=30)
    except Exception as e:
        logger.warning("Embed metadata failed (%s)", type(e).__name__)
        raise HTTPException(502, "Error extrayendo stream del reproductor embed") from e

    if not sniffed.get("ok") or not sniffed.get("url"):
        reason = sniffed.get("reason", "no media URL captured")
        raise HTTPException(422, f"No se pudo capturar el enlace de vídeo del servidor embed: {reason}")

    media_url = sniffed["url"]
    headers = sniffed.get("headers") or {}
    try:
        return await downloader_client.start_yt_dlp(
            url=media_url,
            title=req.title,
            quality=req.quality,
            extra_headers=headers if headers else None,
            priority=req.priority,
            media=req.media,
        )
    except Exception as e:
        raise HTTPException(500, f"Error iniciando descarga: {e}")


@router.post("/start")
async def start_yt_dlp_download(req: YtDlpRequest, user=Depends(get_download_authorized),
                                 request_key: str | None = Header(None, alias="Idempotency-Key", max_length=128)):
    """Inicia descarga con yt-dlp (YouTube, URLs HTTP directas)."""
    try:
        if not request_key:
            await _check_download_quota()
        return await downloader_client.start_yt_dlp(req.url, req.title, req.quality, priority=req.priority,
                                                    request_key=request_key, media=req.media)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Error iniciando descarga: {e}")


@router.post("/start-torrent")
async def start_torrent_download(req: TorrentRequest, user=Depends(get_download_authorized),
                                  request_key: str | None = Header(None, alias="Idempotency-Key", max_length=128)):
    """Inicia descarga de torrent con aria2c (magnet link)."""
    if not request_key:
        await _check_download_quota(req.size_bytes or 0)

    try:
        return await downloader_client.start_torrent(
            title=req.title,
            magnet=req.magnet,
            info_hash=req.info_hash,
            file_idx=req.file_idx,
            size_bytes=req.size_bytes,
            priority=req.priority,
            request_key=request_key,
            media=req.media,
        )
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        raise HTTPException(500, f"Error iniciando descarga torrent: {e}")


async def _check_download_quota(expected_bytes: int = 0):
    used_bytes = await asyncio.to_thread(get_path_size_bytes, settings.DOWNLOADS_ROOT)
    quota_bytes = get_global_download_quota_gb() * (1024 ** 3)
    if used_bytes + expected_bytes >= quota_bytes:
        raise HTTPException(400, "Cuota de descarga superada. Libera espacio primero.")
    try:
        await asyncio.to_thread(ensure_download_space, settings.DOWNLOADS_ROOT, expected_bytes)
    except ValueError as exc:
        raise HTTPException(507, str(exc)) from exc


@router.get("/jobs")
async def list_jobs():
    """Lista todas las descargas activas y recientes (yt-dlp + torrent)."""
    return await downloader_client.get_jobs()


@router.get("/jobs/{job_id}")
async def get_job_status(job_id: str):
    """Estado de un trabajo concreto."""
    job = await downloader_client.get_job(job_id)
    if not job:
        raise HTTPException(404, "Trabajo no encontrado")
    return job


@router.delete("/jobs/{job_id}")
@router.post("/cancel/{job_id}")
async def cancel_job(job_id: str):
    """Solicita la cancelación de una transferencia."""
    if await downloader_client.cancel_job(job_id):
        return {"success": True}
    raise HTTPException(404, "Trabajo no encontrado o ya finalizado")


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: str, user=Depends(get_download_authorized)):
    if await downloader_client.resume_job(job_id):
        return {"success": True, "job_id": job_id}
    raise HTTPException(409, "No se puede reanudar esta descarga")


@router.post("/stop-all")
async def stop_all_jobs():
    """Cancela todos los trabajos activos."""
    return await downloader_client.stop_all()


@router.post("/clear-history")
async def clear_download_history():
    """Limpia el historial de descargas finalizadas."""
    return await downloader_client.clear_history()


@router.get("/progress/{job_id}")
async def stream_progress(job_id: str, request: Request):
    """
    SSE: emite el estado del trabajo cada 2 segundos hasta que termine.
    Úsalo con EventSource('/api/downloads/progress/{id}').
    """
    async def generator():
        for _ in range(600):  # máx 20 min
            if await request.is_disconnected():
                break
            job = await downloader_client.get_job(job_id)
            if not job:
                yield f"data: {json.dumps({'status': 'not_found'})}\n\n"
                break
            yield f"data: {json.dumps(job)}\n\n"
            if job.get("status") in TERMINAL:
                break
            await asyncio.sleep(2)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/notifications")
async def global_notifications(request: Request):
    """
    SSE: stream de notificaciones globales.
    Recibe eventos cuando una descarga termina.
    Úsalo con EventSource('/api/downloads/notifications') al cargar la app.
    """
    _ensure_downloader_listener()
    q: asyncio.Queue = asyncio.Queue(maxsize=20)
    _notification_queues.append(q)

    async def generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=20)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"   # Evita que el proxy cierre la conexión
        finally:
            if q in _notification_queues:
                _notification_queues.remove(q)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _filter_library_items(items: list[dict], query: str) -> list[dict]:
    """Return matching media files, including episodes with numeric filenames."""
    normalized_query = query.strip().casefold()
    if not normalized_query:
        return items
    title_key = normalized_title(normalized_query)
    return [
        item for item in items
        if normalized_query in (item.get("name") or "").casefold()
        or normalized_query in (item.get("title") or "").casefold()
        or title_key and any(title_key in normalized_title(item.get(field))
                             for field in ("title", "original_title", "localized_title"))
    ]


def _paginate_library_items(
    items: list[dict], page: int, page_size: int, sort: str = "recent",
) -> tuple[list[dict], int, int]:
    """Paginate movies and complete series as library entries."""
    grouped_items: dict[tuple[str, str], list[dict]] = {}
    entry_order: list[tuple[str, str]] = []
    for item in items:
        if item["media_type"] == "series":
            key = ("series", library_series_key(item))
        else:
            key = ("movie", item["relative_path"])
        if key not in grouped_items:
            grouped_items[key] = []
            entry_order.append(key)
        grouped_items[key].append(item)

    # Sort whole shows, not individual episodes: size is the show's total
    # and recent uses its newest episode. Python's stable sort keeps ties
    # in scan order and never mutates the cached library snapshot.
    if sort == "title":
        entry_order.sort(key=lambda key: grouped_items[key][0].get("title", "").casefold())
    elif sort == "size":
        entry_order.sort(key=lambda key: sum(item.get("size_bytes", 0) for item in grouped_items[key]), reverse=True)
    else:
        entry_order.sort(key=lambda key: max(item.get("modified_at", 0) for item in grouped_items[key]), reverse=True)

    from math import ceil
    pages = max(1, ceil(len(entry_order) / page_size))
    safe_page = min(pages, page)
    start = (safe_page - 1) * page_size
    paginated = [
        item
        for key in entry_order[start:start + page_size]
        for item in grouped_items[key]
    ]
    return paginated, safe_page, pages


# /library also works behind older nginx configs that redirect /files to /files/.
@router.get("/library")
@router.get("/files")
async def list_downloaded_files(
    q: str = Query("", description="Search query"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    media_type: str = Query("all", pattern="^(all|movie|series)$"),
    sort: str = Query("recent", pattern="^(recent|title|size)$"),
    origin: str = Query("local", pattern=r"^(local|all|federated|peer:[1-9][0-9]*)$", max_length=32),
    job: Optional[str] = Query(None, pattern=r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$"),
):
    """List downloaded movies and series, with server-side search and pagination (#3, #4)."""
    downloads_dir = settings.DOWNLOADS_ROOT
    quota_bytes = get_global_download_quota_gb() * (1024 ** 3)

    # Pagination is by logical library entry, not individual file. A season
    # must remain together; otherwise its episodes disappear onto arbitrary
    # pages before the UI gets a chance to group them.
    nodes = None
    if origin == "local" or job:
        def local_page():
            return get_index(downloads_dir).page(q, media_type, sort, page, page_size, job_id=job)
        (paginated, safe_page, pages, total), used_bytes = await asyncio.gather(
            asyncio.to_thread(local_page), asyncio.to_thread(get_path_size_bytes, downloads_dir, max_age=60)
        )
    else:
        items = (await asyncio.to_thread(scan_media_library, downloads_dir))["files"] if origin == "all" else []
        from services import federation_service
        remote_items = await asyncio.to_thread(federation_service.library_items)
        nodes = list({item["peer_id"]: {"id": item["peer_id"], "name": item["peer_name"]}
                      for item in remote_items}.values())
        if origin.startswith("peer:"):
            remote_items = [item for item in remote_items if item["peer_id"] == int(origin[5:])]
        matching_items = _filter_library_items([*items, *remote_items], q)
        if media_type != "all":
            matching_items = [item for item in matching_items if item["media_type"] == media_type]
        total = len(matching_items)
        paginated, safe_page, pages = _paginate_library_items(matching_items, page, page_size, sort)
        used_bytes = await asyncio.to_thread(get_path_size_bytes, downloads_dir, max_age=60)

    movies = [item for item in paginated if item["media_type"] == "movie"]
    series = [{**item, "series_key": library_series_key(item)} for item in paginated if item["media_type"] == "series"]
    return {
        "movies": movies,
        "series": series,
        "files": movies + series,
        "page": safe_page,
        "pages": pages,
        "page_size": page_size,
        "total": total,
        "used_bytes": used_bytes,
        "quota_bytes": quota_bytes,
        "nodes": nodes,
    }


@router.api_route("/files/stream", methods=["GET", "HEAD"])
def stream_downloaded_file(path: str, request: Request = None):
    # FastAPI dispatches synchronous routes to the thread pool. Keep path
    # resolution, marker checks and nginx mapping off the ASGI event loop.
    return media_file_response(_resolve_playable_path(path), request)


def _probe_media_tracks(media_path) -> dict:
    media_path = Path(media_path)
    stat = media_path.stat()
    resolved = media_path.resolve()
    identity = (str(resolved), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    with _media_probe_lock(identity):
        index = None
        try:
            relative = resolved.relative_to(Path(settings.DOWNLOADS_ROOT).resolve()).as_posix()
            index = get_index(settings.DOWNLOADS_ROOT)
            persisted = index.get_tracks(relative, *identity[1:], _MEDIA_PROBE_VERSION)
            if persisted is not None:
                return persisted
        except (OSError, sqlite3.Error, ValueError):
            index = None
        try:
            tracks = _cached_media_tracks(*identity)
        except MediaProbeUnavailable:
            return {"audio": [], "subtitles": [], "duration_seconds": 0}
        if index is not None and tracks.get("video_codec"):
            try:
                index.save_tracks(relative, *identity[1:], _MEDIA_PROBE_VERSION, tracks)
            except (OSError, sqlite3.Error):
                pass
        return tracks


class MediaProbeUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=256)
def _media_probe_lock(identity):
    return threading.Lock()


_media_probe_slots = threading.BoundedSemaphore(4)
_MEDIA_PROBE_VERSION = 3


@lru_cache(maxsize=256)
def _cached_media_tracks(media_path: str, size: int, mtime_ns: int, ctime_ns: int) -> dict:
    if not shutil.which("ffprobe"):
        return {"audio": [], "subtitles": [], "duration_seconds": 0}
    try:
        with _media_probe_slots:
            result = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-show_entries", (
                        "format=duration:stream=index,codec_type,codec_name,pix_fmt,width,height,"
                        "profile,level,bit_rate,avg_frame_rate,codec_tag_string,"
                        "color_transfer,color_primaries,color_space:stream_tags=language,title"
                    ),
                    "-of", "json", str(media_path),
                ],
                check=True, capture_output=True, text=True, timeout=8,
            )
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        # lru_cache must not retain a timeout/error as the permanent metadata
        # for an unchanged file. A later request can retry after server load drops.
        raise MediaProbeUnavailable('Video probe temporarily unavailable') from exc
    try:
        duration = float(payload.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if not math.isfinite(duration) or duration < 0:
        duration = 0
    streams = payload.get("streams", [])
    tracks = {"audio": [], "subtitles": [], "duration_seconds": duration, "video_codec": ""}
    for stream in streams:
        if stream.get("index") is None:
            continue
        item = {
            "stream_index": stream["index"],
            "codec": stream.get("codec_name") or stream.get("codec_type") or "unknown",
            "language": (stream.get("tags") or {}).get("language") or "und",
            "title": (stream.get("tags") or {}).get("title"),
        }
        if stream.get("codec_type") == "audio":
            tracks["audio"].append(item)
        elif stream.get("codec_type") == "subtitle":
            tracks["subtitles"].append(item)
        elif stream.get("codec_type") == "video" and not tracks["video_codec"]:
            tracks["video_codec"] = item["codec"]
            tracks["video_pixel_format"] = stream.get("pix_fmt", "")
            tracks["video_width"] = stream.get("width", 0)
            tracks["video_height"] = stream.get("height", 0)
            try:
                tracks["video_fps"] = float(Fraction(stream.get("avg_frame_rate") or "0"))
            except (TypeError, ValueError, ZeroDivisionError, OverflowError):
                tracks["video_fps"] = 0
            tracks["video_tag"] = stream.get("codec_tag_string", "")
            for field in ('color_transfer', 'color_primaries', 'color_space'):
                tracks[f'video_{field}'] = stream.get(field)
            if item["codec"] == "hevc":
                tracks["hevc"] = _hevc_configuration(stream, size, duration)
    return tracks


def _hevc_configuration(stream: dict, size: int, duration: float) -> dict | None:
    """Only offer common HEVC profiles with enough metadata to check the decoder."""
    profiles = {("Main", "yuv420p"): "1.6", ("Main 10", "yuv420p10le"): "2.4"}
    profile = profiles.get((stream.get("profile"), stream.get("pix_fmt")))
    if not profile or stream.get("codec_tag_string") in {"dvh1", "dvhe"}:
        return None
    try:
        level = int(stream["level"])
        width, height = int(stream["width"]), int(stream["height"])
        framerate = float(Fraction(stream["avg_frame_rate"]))
        bitrate = int(stream.get("bit_rate") or size * 8 / duration)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if not (30 <= level <= 186 and width > 0 and height > 0 and 0 < framerate <= 240 and bitrate > 0):
        return None
    result = {
        "contentType": f'video/mp4; codecs="hvc1.{profile}.L{level}.B0"',
        "width": width, "height": height, "framerate": framerate, "bitrate": bitrate,
    }
    transfer = {"smpte2084": "pq", "arib-std-b67": "hlg"}.get(stream.get("color_transfer"))
    if transfer:
        result["transferFunction"] = transfer
    return result


TEXT_SUBTITLE_CODECS = {"ass", "mov_text", "ssa", "srt", "subrip", "text", "webvtt"}
SUBTITLE_EXTRACTION_TIMEOUT = 180
_subtitle_extract_tasks: dict[tuple, asyncio.Task] = {}
_subtitle_extract_slots: dict[object, asyncio.Semaphore] = {}


def subtitle_cache_path(media_path: Path, stream: int) -> Path:
    """Return a stable cache path that changes whenever the source file changes."""
    stat = media_path.stat()
    fingerprint = f"{media_path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{stream}"
    cache_dir = Path(settings.MEDIA_STORAGE_PATH) / "subtitles"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{sha256(fingerprint.encode()).hexdigest()}.vtt"


@router.get("/files/match")
async def match_downloaded_media(
    title: str,
    media_type: str = "movie",
    season: Optional[int] = None,
    episode: Optional[int] = None,
    year: Optional[int] = None,
    path: Optional[str] = None,
    original_title: Optional[str] = None,
    tmdb_id: Optional[int] = None,
):
    if path is not None:
        media_path = await _playable_path(path)
        def indexed_entry():
            return get_index(settings.DOWNLOADS_ROOT).get_file(path)
        entry = await asyncio.to_thread(indexed_entry)
        match = {
            "relative_path": path, "name": media_path.name,
            # Preserve season/show context for numeric episode files nested in
            # TorrentService's per-job download directory.
            **(entry or classify_video(media_path.name, relative_path=path)),
            "subtitles": await asyncio.to_thread(_sidecar_subtitles, media_path, Path(settings.DOWNLOADS_ROOT)),
        }
    else:
        match = await asyncio.to_thread(
            find_matching_media,
            settings.DOWNLOADS_ROOT, title, media_type, season=season, episode=episode, year=year,
            original_title=original_title, tmdb_id=tmdb_id,
        )
    if not match:
        return {"match": None}
    relative = match["relative_path"]
    if path is None:
        media_path = await asyncio.to_thread(resolve_library_path, settings.DOWNLOADS_ROOT, relative)
    tracks = await asyncio.to_thread(_probe_media_tracks, media_path)
    encoded = quote(relative)
    match["audio_tracks"] = tracks["audio"]
    match["duration_seconds"] = tracks["duration_seconds"]
    if tracks.get("hevc"):
        match["hevc"] = tracks["hevc"]
    match["subtitles"].extend({
        "language": track["language"],
        "label": track["title"] or track["language"].upper(),
        "codec": track["codec"],
        "url": f"/api/downloads/files/embedded-subtitle?path={encoded}&stream={track['stream_index']}",
    } for track in tracks["subtitles"] if track["codec"] in TEXT_SUBTITLE_CODECS)
    match["remux_available"] = bool(shutil.which("ffmpeg"))
    match["url"] = f"/api/downloads/files/stream?path={encoded}"
    match["remux_url"] = f"/api/downloads/files/remux?path={encoded}"
    return {"match": match}


async def _playable_path(path: str) -> Path:
    return await asyncio.to_thread(_resolve_playable_path, path)


def _resolve_playable_path(path: str) -> Path:
    try:
        media_path = resolve_library_path(settings.DOWNLOADS_ROOT, path)
    except ValueError as exc:
        raise HTTPException(403, str(exc))
    if not media_path.is_file():
        raise HTTPException(404, "File not found")
    if is_incomplete_media(media_path, settings.DOWNLOADS_ROOT):
        raise HTTPException(409, "Download is not complete yet")
    return media_path


async def downloaded_movie_entry(path: str) -> dict:
    peer_media = re.fullmatch(r"federation:([1-9][0-9]{0,17}):([a-f0-9]{64})", path)
    if peer_media:
        from services import federation_service

        items = await asyncio.to_thread(federation_service.library_items, peer_id=int(peer_media[1]),
                                        remote_id=peer_media[2])
        entry = items[0] if items else None
    else:
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise HTTPException(403, "Invalid download path")
        await _playable_path(path)
        try:
            entry = await asyncio.to_thread(lambda: get_index(settings.DOWNLOADS_ROOT).describe(path))
        except (FileNotFoundError, ValueError):
            entry = None
    if not entry or entry["media_type"] != "movie" or entry.get("file_status", "ready") != "ready":
        raise HTTPException(404, "Downloaded movie not found")
    return entry


@router.get("/files/catalog-metadata")
async def downloaded_movie_metadata(path: str = Query(min_length=1, max_length=2048),
                                    lang: str = Query("en-US", max_length=16)):
    entry = await downloaded_movie_entry(path)

    def identify():
        if entry.get("tmdb_id"):
            return tmdb_service.get_movie_details(entry["tmdb_id"], lang) or {
                "id": entry["tmdb_id"], "title": entry["title"], "original_title": entry.get("original_title"),
                "release_date": str(entry.get("year") or ""), "poster_path": entry.get("poster_path"),
            }
        match = tmdb_service.find_movie_by_imdb(entry.get("imdb_id"), lang)
        if match:
            return tmdb_service.get_movie_details(match["id"], lang) or match
        year = entry.get("year")
        try:
            original_request = None if entry.get("origin") == "federation" else completed_movie_download_title(
                settings.DOWNLOADS_ROOT, entry["relative_path"])
        except (OSError, sqlite3.Error):
            original_request = None
        if original_request and entry.get("identification_status") != "manual":
            match = _lookup_download_movie(original_request, year, lang, exact=True)
            if match:
                try:
                    media = DownloadIdentity(
                        tmdb_id=match["id"], media_type="movie", title=match.get("title") or original_request,
                        original_title=match.get("original_title"), poster_path=match.get("poster_path"),
                        imdb_id=match.get("imdb_id"), year=release_year(match.get("release_date")) or year,
                    )
                    get_index(settings.DOWNLOADS_ROOT).record_download_media(
                        [entry["relative_path"]], media, expected=(entry["size_bytes"], entry["modified_at"]),
                    )
                except (OSError, sqlite3.Error, ValueError):
                    logger.debug("Could not retain legacy download metadata")
                return match
        if entry.get("identification_status") == "review":
            return {}
        return _lookup_download_movie(entry["title"], year, lang) or {}

    return await asyncio.to_thread(identify)


def _lookup_download_movie(title, year, language, *, exact=False):
    title_key = normalized_title(title)
    if not title_key:
        return None

    def candidates(lang):
        items = tmdb_service.search_movie(title, language=lang)
        if exact:
            items = [item for item in items if any(normalized_title(item.get(field)) == title_key
                                                  for field in ("title", "original_title"))]
        return items

    results = candidates(language)
    match = choose_tmdb_candidate(results, title, year)
    if not match:
        alternate = "en-US" if language.lower().startswith("es") else "es-ES"
        match = choose_tmdb_candidate([*results, *candidates(alternate)], title, year)
    return (tmdb_service.get_movie_details(match["id"], language) or match) if match else None


def _remux_cache_path(media_path: Path, audio_map: str, *, hevc: bool = False, hdr: bool = False) -> Path:
    stat = media_path.stat()
    fingerprint = f"v3|{media_path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{audio_map}"
    if hevc:
        fingerprint += "|hevc"
    elif hdr:
        fingerprint += "|hdr-to-sdr"
    return Path(settings.MEDIA_STORAGE_PATH) / "remux" / f"{sha256(fingerprint.encode()).hexdigest()}.mp4"


def _audio_map(tracks: dict, audio: Optional[int]) -> str:
    if audio is None:
        return f"0:{tracks['audio'][0]['stream_index']}" if tracks["audio"] else "0:a:0?"
    if not any(track["stream_index"] == audio for track in tracks["audio"]):
        raise HTTPException(422, "Audio track not found")
    return f"0:{audio}"


SubtitleTime = Annotated[float, Field(ge=0, le=86400, allow_inf_nan=False)]
_subtitle_sync_slot = asyncio.Semaphore(1)


class SubtitleSyncRequest(BaseModel):
    path: str = Field(min_length=1, max_length=2048)
    audio: int | None = Field(default=None, ge=0)
    start: SubtitleTime
    cues: list[tuple[SubtitleTime, SubtitleTime]] = Field(min_length=1, max_length=320)


@router.post("/files/subtitle-sync")
async def sync_downloaded_subtitle(request: Request, payload: SubtitleSyncRequest):
    media_path = await _playable_path(payload.path)
    if media_path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise HTTPException(404, "Video not found")
    if _subtitle_sync_slot.locked():
        raise HTTPException(503, "Subtitle synchronization is busy")
    async with _subtitle_sync_slot:
        try:
            tracks = await asyncio.to_thread(_probe_media_tracks, media_path)
            duration = min(SAMPLE_SECONDS, tracks["duration_seconds"] - payload.start)
            if not tracks["audio"] or duration < 45 or len(subtitle_intervals(payload.cues, payload.start, duration)) < 6:
                return {"delay": None}
            audio_map = _audio_map(tracks, payload.audio)
            analysis = asyncio.create_task(analyse_silences(media_path, audio_map, payload.start, duration))
            try:
                while not analysis.done():
                    done, _ = await asyncio.wait((analysis,), timeout=.25)
                    if not done and await request.is_disconnected():
                        return {"delay": None}
                silence = analysis.result()
            finally:
                if not analysis.done():
                    analysis.cancel()
                await asyncio.gather(analysis, return_exceptions=True)
            delay = await asyncio.to_thread(estimate_delay, payload.cues, silence, payload.start, duration)
            return {"delay": delay}
        except (OSError, TimeoutError):
            return {"delay": None}


@router.get("/files/playback")
async def prepare_local_playback(path: str, audio: Optional[int] = None,
                                 start: float = Query(0, ge=0, le=86400), hevc: bool = False):
    """Choose an explicit playback mode so clients never guess from duration."""
    return await asyncio.to_thread(_playback_descriptor, path, audio, start, hevc)


def _playback_descriptor(path, audio, start, hevc):
    media_path = _resolve_playable_path(path)
    tracks = _probe_media_tracks(media_path)
    hevc = hevc and bool(tracks.get("hevc"))
    audio_map = _audio_map(tracks, audio)
    primary_audio = tracks["audio"][0] if tracks["audio"] else None
    default_audio = audio is None or (primary_audio and audio == primary_audio["stream_index"])
    native_mp4 = media_path.suffix.lower() in {".mp4", ".m4v", ".mov"} and (
        _browser_h264(tracks) or hevc and tracks.get("video_tag") == "hvc1"
    )
    native_webm = media_path.suffix.lower() == ".webm" and tracks.get("video_codec") in {"vp8", "vp9", "av1"}
    audio_ok = not primary_audio or primary_audio["codec"] in ({"opus", "vorbis"} if native_webm else {"aac", "mp3"})
    url = f"/api/downloads/files/stream?path={quote(path)}"
    mode, offset = "file", 0
    if not (default_audio and audio_ok and (native_mp4 or native_webm)):
        if not shutil.which("ffmpeg"):
            raise HTTPException(503, "FFmpeg is required for this file")
        cached = _remux_cache_path(media_path, audio_map, hevc=hevc, hdr=tracks.get('video_color_transfer') in HDR_TRANSFERS)
        url = f"/api/downloads/files/remux?path={quote(path)}"
        if audio is not None:
            url += f"&audio={audio}"
        if hevc:
            url += "&hevc=true"
        if not touch_cache(cached):
            mode, offset = "stream", start
            # Pin the mode even if the cache finishes before the video GET.
            url += f"&start={start}&force_stream=true"
    descriptor = {"url": url, "mode": mode, "offset": offset, "duration_seconds": tracks["duration_seconds"]}
    if hevc:
        descriptor["video_codec"] = "hevc"
    return descriptor


@router.get("/files/subtitle")
async def serve_downloaded_subtitle(path: str):
    try:
        subtitle_path = resolve_library_path(settings.DOWNLOADS_ROOT, path)
    except ValueError as exc:
        raise HTTPException(403, str(exc))
    if not subtitle_path.is_file() or subtitle_path.suffix.lower() not in {".srt", ".vtt"}:
        raise HTTPException(404, "Subtitle not found")
    def convert():
        with subtitle_path.open('rb') as source:
            return _subtitle_bytes_to_vtt(source.read(MAX_SUBTITLE_BYTES + 1))
    try:
        content = await asyncio.to_thread(convert)
    except SubtitleTooLarge as exc:
        raise HTTPException(413, str(exc)) from exc
    return PlainTextResponse(content, media_type="text/vtt")


@router.get("/files/preview")
async def preview_downloaded_file(path: str):
    """Serve a non-video file for inline preview (images, text, subtitles)."""
    IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
    TEXT_EXTS = {".txt", ".srt", ".vtt", ".nfo", ".json", ".ass", ".ssa", ".sub"}
    try:
        file_path = resolve_library_path(settings.DOWNLOADS_ROOT, path)
    except ValueError as exc:
        raise HTTPException(403, str(exc))
    if not file_path.is_file():
        raise HTTPException(404, "File not found")
    suffix = file_path.suffix.lower()
    if suffix in IMAGE_EXTS:
        return FileResponse(file_path)
    if suffix in TEXT_EXTS:
        def read_preview():
            with file_path.open(encoding='utf-8', errors='replace') as source:
                return source.read(200000)
        content = await asyncio.to_thread(read_preview)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")
    raise HTTPException(404, "Preview not available for this file type")


@router.get("/files/embedded-subtitle")
async def serve_embedded_subtitle(path: str, stream: int = Query(..., ge=0)):
    """Convert a text subtitle stream in a local file to browser-native WebVTT."""
    try:
        media_path = resolve_library_path(settings.DOWNLOADS_ROOT, path)
    except ValueError as exc:
        raise HTTPException(403, str(exc))
    if not media_path.is_file() or not shutil.which("ffmpeg"):
        raise HTTPException(404, "Subtitle unavailable")

    cached = subtitle_cache_path(media_path, stream)
    if touch_cache(cached):
        return PlaybackFileResponse(cached, media_type="text/vtt", headers={'Cache-Control': 'private, no-store'})
    tracks = await asyncio.to_thread(_probe_media_tracks, media_path)
    if not any(item['stream_index'] == stream and item['codec'] in TEXT_SUBTITLE_CODECS for item in tracks.get('subtitles', [])):
        raise HTTPException(404, 'Text subtitle track unavailable')
    loop = asyncio.get_running_loop()
    key = (loop, str(cached))
    task = _subtitle_extract_tasks.get(key)
    if task is None:
        if sum(owner is loop for owner, _ in _subtitle_extract_tasks) >= 16:
            raise HTTPException(503, 'Subtitle extraction is busy', headers={'Retry-After': '3'})
        slots = _subtitle_extract_slots.setdefault(loop, asyncio.Semaphore(2))
        async def convert():
            async with slots:
                await _extract_embedded_subtitle(media_path, stream, cached)
        task = asyncio.create_task(convert())
        _subtitle_extract_tasks[key] = task
        def done(completed):
            _subtitle_extract_tasks.pop(key, None)
            if not any(owner is loop for owner, _ in _subtitle_extract_tasks):
                _subtitle_extract_slots.pop(loop, None)
            if not completed.cancelled():
                completed.exception()  # Also reap failures after a waiting client disconnects.
        task.add_done_callback(done)
    await asyncio.shield(task)
    return PlaybackFileResponse(cached, media_type='text/vtt', headers={'Cache-Control': 'private, no-store'})


async def _extract_embedded_subtitle(media_path, stream, cached):
    temporary = cached.with_name(f"{cached.name}.{uuid4().hex}.tmp")
    process = None
    async with AsyncExitStack() as resources:
        resources.enter_context(protect_cache(cached, temporary))
        try:
            required = 2 * MAX_SUBTITLE_BYTES
            if not await asyncio.to_thread(reserve_cache_space, required, "subtitles"):
                raise HTTPException(507, 'Insufficient disk space for subtitles')
            await resources.enter_async_context(reserve_space_async(settings.MEDIA_STORAGE_PATH, "subtitles", required))
            priority = ['nice', '-n', '10'] if shutil.which('nice') else []
            process = await asyncio.create_subprocess_exec(
                *priority, 'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-i', str(media_path),
                '-map', f'0:{stream}', '-c:s', 'webvtt', '-f', 'webvtt',
                '-fs', str(MAX_SUBTITLE_BYTES + 1), '-y', str(temporary),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(process.wait(), timeout=SUBTITLE_EXTRACTION_TIMEOUT)
            if process.returncode or not temporary.is_file() or not temporary.stat().st_size:
                raise HTTPException(422, 'Subtitle conversion failed')
            if temporary.stat().st_size > MAX_SUBTITLE_BYTES:
                raise HTTPException(413, 'Subtitle file is too large')
            os.replace(temporary, cached)
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, 'Subtitle extraction timed out') from exc
        except ValueError as exc:
            raise HTTPException(507, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(422, 'Subtitle conversion failed') from exc
        finally:
            await stop_process(process)
            temporary.unlink(missing_ok=True)
            from services.storage_policy import invalidate_path_size
            invalidate_path_size(settings.MEDIA_STORAGE_PATH)


def live_remux_headers():
    response = Response(media_type="video/mp4", headers={"Cache-Control": "private, no-store", "Accept-Ranges": "none"})
    del response.headers["content-length"]  # A live conversion has unknown length.
    return response


@router.api_route("/files/remux", methods=["GET", "HEAD"])
async def remux_downloaded_media(
    path: str,
    audio: Optional[int] = None,
    start: float = Query(0, ge=0, le=86400),
    force_stream: bool = False,
    request: Request = None,
    hevc: bool = False,
):
    """Remux local video while converting unsupported audio to browser-safe AAC.

    Two-mode strategy:
      1. If a cached faststart MP4 already exists → serve it via FileResponse
         so the browser can seek freely via HTTP Range requests.
      2. Otherwise stream fragmented MP4, postponing cache construction until
         playback closes. Never run two encoders for the same viewing session.

    This avoids the Cloudflare 524 timeout that a blocking pre-remux would
    cause on large files.
    """
    from services.system_monitor import playback_event

    requested_at = time.monotonic()
    media_path = await _playable_path(path)
    if not shutil.which("ffmpeg"):
        raise HTTPException(503, "Local remux is unavailable")

    tracks = await asyncio.to_thread(_probe_media_tracks, media_path)
    audio_map = _audio_map(tracks, audio)
    hevc = hevc and bool(tracks.get("hevc"))
    cached = _remux_cache_path(media_path, audio_map, hevc=hevc, hdr=tracks.get('video_color_transfer') in HDR_TRANSFERS)

    # Mode 1: cached file exists → serve it (full seeking via Range requests).
    try:
        if not force_stream and not cached.parent.is_symlink() and not cached.is_symlink() and cached.is_file():
            with protect_cache(cached):
                if cached.stat().st_size > 0:
                    file_response = PlaybackFileResponse(cached, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})
                    file_response.headers["Accept-Ranges"] = "bytes"
                    file_response.headers["X-Accel-Buffering"] = "no"
                    return file_response
    except OSError:
        # A read-only/full cache or an eviction before lease acquisition
        # should not prevent streaming from the original.
        logger.debug("Playback cache unavailable")
    if request is not None and request.method == 'HEAD':
        return live_remux_headers()

    # A transcoder can seek accurately using the input index alone. Stream
    # copy still needs the output cut so earlier packets are not shown at start.
    fast_seek = max(0, start - 15) if hevc or _browser_h264(tracks) else start
    accurate_seek = start - fast_seek
    input_seek_args = ["-ss", f"{fast_seek:.3f}"] if fast_seek > 0 else []
    # An AAC track can still be copied during video transcode. Drop its
    # preroll too, or the muxer will shift the video to align with old audio.
    output_seek_args = ["-ss", f"{accurate_seek:.3f}"] if start > 0 else []
    try:
        await asyncio.wait_for(_live_remux_slots.acquire(), timeout=2)
    except asyncio.TimeoutError:
        raise HTTPException(503, "Playback is busy. Try again shortly.", headers={"Retry-After": "3"})

    global _active_live_remuxes, _live_remux_finished
    if not _active_live_remuxes:
        _live_remux_finished = asyncio.Event()
    _active_live_remuxes += 1
    resources = ExitStack()
    playback_event("conversion_starts")
    process = None
    bytes_sent = 0
    completed = False
    conversion_failed = False

    async def cleanup():
        global _active_live_remuxes
        try:
            await stop_process(process)
        finally:
            resources.close()
            _active_live_remuxes -= 1
            if not _active_live_remuxes:
                _live_remux_finished.set()
            _live_remux_slots.release()
        # A skipped or stalled software transcode must not immediately launch
        # another full encode. Only cheap stream copies can warm a partial view.
        copied_video = hevc or _browser_h264(tracks)
        if (process is not None and not conversion_failed and not cached.is_file()
                and (completed or copied_video and bytes_sent >= 4 * 1024**2)):
            _ensure_background_remux(media_path, audio_map, cached, hevc)

    # A cache build started after a previous viewing must yield to this one.
    try:
        resources.enter_context(active_playback_conversion())
        task = _active_background_remux
        if task is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
    except BaseException:
        await cleanup()
        raise

    async def output():
        nonlocal process, bytes_sent, completed, conversion_failed
        async def launch(input_options, encoding):
            return await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-filter_threads", "1", "-threads", "2",
                *input_options, *input_seek_args, "-i", str(media_path), *output_seek_args,
                "-map", "0:v:0", "-map", audio_map,
                *encoding,
                "-avoid_negative_ts", "make_zero",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-flush_packets", "1",
                "-frag_duration", "1000000", "-f", "mp4", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )

        backend, device = settings.VIDEO_ENCODER, settings.VIDEO_RENDER_DEVICE
        config = None
        if not (hevc or _browser_h264(tracks)) and time.monotonic() >= _hardware_cooldown.get((backend, device), 0):
            config = hardware_h264(backend, device, downscale=_needs_live_downscale(tracks),
                                   tonemap=sdr_tonemap_filter(tracks))
        chunk = b""
        if config:
            try:
                initialization, video_options = config
                process = await launch(initialization, video_options + _audio_encoding_args(tracks, audio_map))
                chunk = await asyncio.wait_for(_read_first_hardware_fragment(process), timeout=6)
            except (OSError, TimeoutError):
                pass
            if not chunk:
                await stop_process(process)
                process = None
                _hardware_cooldown[(backend, device)] = time.monotonic() + 60
                playback_event("hardware_fallbacks")
                logger.warning("Playback encoder %s unavailable; using software", backend)
        if process is None:
            process = await launch([], _encoding_args(tracks, audio_map, live=True, hevc=hevc))
        try:
            while True:
                if not chunk:
                    chunk = await asyncio.wait_for(process.stdout.read(64 * 1024), timeout=45)
                if not chunk:
                    break
                if not bytes_sent:
                    playback_event("conversion_first_byte_ms", (time.monotonic() - requested_at) * 1000)
                bytes_sent += len(chunk)
                yield chunk
                chunk = b""
        except TimeoutError:
            conversion_failed = True
            playback_event("conversion_errors")
            logger.warning("Live playback conversion stopped producing output")
            raise
        await process.wait()
        if process.returncode or not bytes_sent:
            conversion_failed = True
            playback_event("conversion_errors")
            logger.warning("Live playback conversion failed (exit %s)", process.returncode)
            # Terminate the HTTP body as an error, rather than marking a
            # truncated conversion as a complete device download.
            raise RuntimeError("Video conversion failed before completion")
        completed = True

    return ClosingStreamingResponse(
        output(),
        cleanup=cleanup,
        media_type="video/mp4",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store", "Accept-Ranges": "none"},
    )


# Track in-flight background remux tasks so we don't start duplicates.
_background_remux_tasks: dict[str, asyncio.Task] = {}
_background_remux_slots = asyncio.Semaphore(1)
_live_remux_slots = asyncio.Semaphore(settings.MAX_LIVE_REMUXES)
_active_live_remuxes = 0
_live_remux_finished: asyncio.Event | None = None
_active_background_remux: asyncio.Task | None = None
_hardware_cooldown: dict[tuple[str, str], float] = {}


async def _read_first_hardware_fragment(process):
    # Keep the MP4 header private until an encoder has started a fragment.
    # Once bytes are sent, another encoder cannot restart that HTTP body.
    data = bytearray()
    offset = 0
    while len(data) < 256 * 1024:
        chunk = await process.stdout.read(64 * 1024)
        if not chunk:
            return b""
        data.extend(chunk)
        while len(data) >= offset + 8:
            size = int.from_bytes(data[offset:offset + 4], "big")
            if size < 8:
                return b""
            if data[offset + 4:offset + 8] == b"moof":
                return bytes(data)
            offset += size
    return b""


def playback_activity():
    return {"live_conversions": _active_live_remuxes, "background_conversions": len(_background_remux_tasks)}


def _encoding_args(tracks: dict, audio_map: str, *, live: bool = False, hevc: bool = False) -> list[str]:
    copy_video = hevc or _browser_h264(tracks)
    video = ["-c:v", "copy"] if copy_video else [
        "-c:v", "libx264", "-preset", "superfast" if live else "veryfast",
        "-crf", "23", "-pix_fmt", "yuv420p", "-threads:v", "2",
    ]
    if hevc:
        video += ["-tag:v", "hvc1"]
    if not copy_video:
        filters = []
        if live:
            video += ["-tune", "zerolatency", "-maxrate", "4M", "-bufsize", "4M"]
            if tracks.get("video_fps", 0) > 30:
                filters.append("fps=30")
            height = settings.VIDEO_SOFTWARE_MAX_HEIGHT
            width = (height * 16 // 9) & ~1
            if tracks.get("video_width", 0) > width or tracks.get("video_height", 0) > height:
                filters.append(f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2")
        if tonemap := sdr_tonemap_filter(tracks):
            filters.append(tonemap + ',format=yuv420p')
            video.extend(SDR_COLOR_ARGS)
        if filters:
            video += ['-vf', ','.join(filters)]
    return video + _audio_encoding_args(tracks, audio_map)


def _needs_live_downscale(tracks):
    return tracks.get("video_width", 0) > 1920 or tracks.get("video_height", 0) > 1080


def _audio_encoding_args(tracks, audio_map):
    selected = next((track for track in tracks["audio"] if f"0:{track['stream_index']}" == audio_map), None)
    return ["-c:a", "copy"] if selected and selected["codec"] == "aac" else [
        "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-threads:a", "1",
    ]


def _browser_h264(tracks: dict) -> bool:
    return (tracks.get('video_codec') == 'h264'
            and tracks.get('video_pixel_format', '') in {'', 'yuv420p', 'yuvj420p'}
            and tracks.get('video_color_transfer') not in HDR_TRANSFERS)


def _ensure_background_remux(media_path: Path, audio_map: str, cached: Path, hevc: bool = False) -> None:
    """Start a background pre-remux to a seekable faststart MP4 if not already running."""
    if not settings.AUTO_CACHE_ON_WATCH or settings.STORAGE_PROFILE == "minimal" or _active_live_remuxes:
        return  # Foreground playback owns the CPU and disk budget.
    key = str(cached)
    existing = _background_remux_tasks.get(key)
    if existing is not None and not existing.done():
        return  # Already in progress.
    if len(_background_remux_tasks) >= 4:
        return  # Bound the pending queue as well as the active encoder.

    task = asyncio.create_task(_run_background_remux(media_path, audio_map, cached, hevc))
    _background_remux_tasks[key] = task
    # Clean up the reference when done.
    task.add_done_callback(lambda t: _background_remux_tasks.pop(key, None))


async def _run_background_remux(media_path: Path, audio_map: str, cached: Path, hevc: bool = False) -> None:
    global _active_background_remux
    async with _background_remux_slots:
        # Fast seeks and reconnections close the preceding HTTP stream.
        # Give the next request time to arrive before starting a full encode.
        while True:
            idle = _live_remux_finished
            if idle is not None:
                await idle.wait()
            await asyncio.sleep(5)
            if idle is _live_remux_finished:
                break
        _active_background_remux = asyncio.current_task()
        try:
            with idle_cache_work() as available:
                if available:
                    await _build_remux_cache(media_path, audio_map, cached, hevc)
        finally:
            _active_background_remux = None


async def _build_remux_cache(media_path: Path, audio_map: str, cached: Path, hevc: bool = False) -> None:
    """Pre-remux the full file to a seekable faststart MP4. Runs in the background."""
    temporary = cached.with_name(f"{cached.stem}.{uuid4().hex}.mp4")
    process = None
    waiter = None
    resources = AsyncExitStack()
    try:
        resources.enter_context(protect_cache(cached, temporary))
        cached.parent.mkdir(parents=True, exist_ok=True)
        # A faststart copy temporarily needs another file's worth of space.
        required = media_path.stat().st_size * 2
        if not await asyncio.to_thread(reserve_cache_space, required, "remux"):
            logger.info("Skipping remux cache: insufficient cache space")
            return
        reservation = await resources.enter_async_context(
            reserve_space_async(settings.MEDIA_STORAGE_PATH, "remux", required)
        )
        tracks = await asyncio.to_thread(_probe_media_tracks, media_path)
        priority = ["nice", "-n", "10"] if shutil.which("nice") else []
        process = await asyncio.create_subprocess_exec(
                *priority, "ffmpeg", "-nostdin", "-y", "-v", "error", "-filter_threads", "1", "-threads", "2",
                "-i", str(media_path),
                "-map", "0:v:0", "-map", audio_map,
                *_encoding_args(tracks, audio_map, hevc=hevc),
                "-movflags", "+faststart",
                str(temporary),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
        )
        waiter = asyncio.create_task(process.wait())
        deadline = asyncio.get_running_loop().time() + 6 * 3600
        while True:
            try:
                await asyncio.wait_for(asyncio.shield(waiter), timeout=5)
                break
            except asyncio.TimeoutError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError('Background video conversion timed out')
                # Encoded H.264 can grow beyond the source estimate. Stop a
                # writer before it consumes space needed by the server itself.
                written = temporary.stat().st_size if temporary.exists() else 0
                # Keep room for FFmpeg's final faststart pass and extend the
                # lease if a conversion is larger than its source estimate.
                await asyncio.to_thread(reservation.resize, max(required - written, written))
        if process.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
            logger.warning("Background remux failed (exit %s)", process.returncode)
            return
        os.replace(temporary, cached)
        logger.info("Background remux complete")
    except Exception as exc:
        logger.warning("Background remux failed (%s)", type(exc).__name__)
    finally:
        try:
            await stop_process(process)
            if waiter:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            temporary.unlink(missing_ok=True)
            from services.storage_policy import invalidate_path_size
            invalidate_path_size(settings.MEDIA_STORAGE_PATH)
        finally:
            await resources.aclose()


async def close_playback_tasks():
    global _downloader_listener_task
    tasks = list(_background_remux_tasks.values()) + list(_subtitle_extract_tasks.values())
    if _downloader_listener_task and not _downloader_listener_task.done():
        tasks.append(_downloader_listener_task)
        _downloader_listener_task = None
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@router.delete("/library")
@router.delete("/files")
async def delete_downloaded_file(
    path: str,
    admin=Depends(get_current_admin),
):
    """Delete a local media file. Admin only."""
    del admin
    try:
        media_path = resolve_library_path(settings.DOWNLOADS_ROOT, path)
    except ValueError as exc:
        raise HTTPException(403, str(exc))
    if not media_path.is_file():
        raise HTTPException(404, "Archivo no encontrado")
    try:
        media_path.unlink()
        await asyncio.to_thread(sync_library_paths, settings.DOWNLOADS_ROOT, [path])
        return {"success": True}
    except OSError as e:
        raise HTTPException(500, f"Error eliminando archivo: {e}")
