import asyncio
import logging
from tempfile import mkdtemp
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Depends, Form, HTTPException, Query
from fastapi.responses import RedirectResponse, JSONResponse, FileResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
import database, auth
import psutil
import shutil
import subprocess
import os
from pathlib import Path
from typing import Annotated, Literal
from pydantic import BaseModel, Field, model_validator
import httpx
from config import settings
from services.updater_service import UpdateError, UpdateManager
from services.cloudflared_service import CloudflaredManager
from services.storage_policy import get_global_download_quota_gb, get_path_size_bytes, set_global_download_quota_gb
from services.admin_download_library import (
    cleanup_download_library,
    scan_download_cleanup,
    scan_download_library,
)
from services.media_library import resolve_library_path, sync_library_paths, INCOMPLETE_MARKER
from services.media_index import get_index
from services import storage_maintenance
from services.storage_policy import disk_free_bytes
from services.storage_reservations import reservation_totals
from services.download_queue import ACTIVE
from services.user_library_service import UserLibraryService

logger = logging.getLogger(__name__)

cloudflared_manager = CloudflaredManager(
    settings.DATA_ROOT,
    settings.SECRET_KEY,
    external=settings.CLOUDFLARED_EXTERNAL,
    tunnel_url=settings.CLOUDFLARED_URL,
)

updater = UpdateManager(settings.UPDATE_WORKSPACE, settings.DATA_ROOT, settings.UPDATE_REMOTE, settings.UPDATE_BRANCH,
                       mode=settings.UPDATE_MODE, provider=settings.UPDATE_PROVIDER, api_url=settings.UPDATE_API_URL,
                       repository=settings.UPDATE_REPOSITORY, check_interval_hours=settings.UPDATE_CHECK_INTERVAL_HOURS)

router = APIRouter(prefix="/admin")
from shared_templates import templates

def get_db():
    db = database.SessionLocal()
    try: yield db
    finally: db.close()

# DEPENDENCIA DE SEGURIDAD
def get_current_admin(request: Request, db: Session = Depends(get_db)):
    user = auth.get_current_user(request, db)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Access denied.")
    return user

class TunnelConfigPayload(BaseModel):
    enabled: bool | None = None
    mode: str | None = Field(None, pattern="^(quick|managed)$")
    origin: str | None = None
    token: str | None = None


class TunnelProvisionPayload(BaseModel):
    account_id: str = Field(min_length=1, max_length=32)
    zone_id: str = Field(min_length=1, max_length=32)
    api_token: str = Field(min_length=1)
    tunnel_name: str = Field(default="streamvault", min_length=1, max_length=100)
    hostname: str = Field(min_length=3, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")
    origin: str = "http://nginx:80"


class CleanupPayload(BaseModel):
    # None means all currently detected safe candidates. Supplying paths lets
    # the UI preserve an administrator's explicit deselections.
    paths: list[str] | None = Field(default=None, max_length=500)
    dry_run: bool = False


async def _active_downloader_job_ids() -> set[str] | None:
    """Return active torrent IDs, or None when the downloader cannot be queried."""
    try:
        if settings.DOWNLOADER_URL:
            async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
                response = await client.get(f"{settings.DOWNLOADER_URL.rstrip('/')}/api/downloads/jobs")
                response.raise_for_status()
                jobs = response.json()
        else:
            from services.torrent_service import torrent_service
            from routers.downloads import download_service
            jobs = {"torrent": torrent_service.get_all_jobs(), "yt_dlp": download_service.get_all_jobs()}
        return {
            str(job["id"])
            for kind in ("torrent", "yt_dlp")
            for job in jobs.get(kind, [])
            if job.get("status") in ACTIVE
        }
    except Exception:
        # If status is unavailable, the filesystem scanner stays conservative.
        return None


@router.get("/api/tunnel/status")
async def tunnel_status(admin: database.User = Depends(get_current_admin)):
    del admin
    return await cloudflared_manager.async_status()


@router.put("/api/tunnel/config")
async def tunnel_config(
    payload: TunnelConfigPayload,
    admin: database.User = Depends(get_current_admin),
):
    del admin
    patch = payload.model_dump(exclude_unset=True)
    enabled = patch.pop("enabled", None)
    try:
        if patch:
            await cloudflared_manager.async_save_config(patch)
        if enabled is True:
            return await cloudflared_manager.start()
        if enabled is False:
            return await cloudflared_manager.stop()
        return await cloudflared_manager.async_status()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/tunnel/create")
async def tunnel_create(
    payload: TunnelProvisionPayload,
    admin: database.User = Depends(get_current_admin),
):
    del admin
    try:
        return await cloudflared_manager.provision(**payload.model_dump())
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/tunnel/start")
async def tunnel_start(admin: database.User = Depends(get_current_admin)):
    del admin
    try:
        return await cloudflared_manager.start()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/tunnel/stop")
async def tunnel_stop(admin: database.User = Depends(get_current_admin)):
    del admin
    return await cloudflared_manager.stop()

# VISTA PANEL
@router.get("/")
def admin_panel(request: Request, db: Session = Depends(get_db)):
    try:
        admin = get_current_admin(request, db)
    except:
        return RedirectResponse("/portal")

    # Calculamos el total de disco para el atributo 'max' del HTML
    disk = shutil.disk_usage(settings.DATA_ROOT)
    download_usage_bytes = get_path_size_bytes(settings.DOWNLOADS_ROOT)
    download_quota_gb = get_global_download_quota_gb()
    download_quota_bytes = download_quota_gb * (1024**3)
    download_usage_percent = round(min(100.0, (download_usage_bytes / download_quota_bytes) * 100), 1) if download_quota_bytes else 0.0
    stats = {
        "disk_total": int(disk.total / (1024**3)),
        "download_quota_gb": download_quota_gb,
        "download_usage_gb": round(download_usage_bytes / (1024**3), 2),
        "download_usage_percent": download_usage_percent,
    }


    # System Stats for Dashboard
    disk_total_gb = round(disk.total / (1024**3), 2)
    disk_used_gb = round(disk.used / (1024**3), 2)
    disk_percent = round((disk.used / disk.total) * 100, 1) if disk.total > 0 else 0
    

    sys_stats = {
        "cpu_usage": psutil.cpu_percent(interval=0.1),
        "ram_percent": psutil.virtual_memory().percent,
        "disk_total": disk_total_gb,
        "disk_used": disk_used_gb,
        "disk_percent": disk_percent
    }

    users = db.query(database.User).order_by(database.User.is_admin.desc(), database.User.username.collate("NOCASE")).all()
    
    return templates.TemplateResponse(request, "admin.html", {
        "request": request, 
        "username": admin.username,
        "users": users,
        "stats": stats,
        "sys_stats": sys_stats,
    })

def _users_result(request, english, spanish, *, destination=None, error=False):
    params = {"tab": "users", "error" if error else "msg": spanish if request.cookies.get("lang") == "es" else english}
    if destination is not None:
        params["account"] = destination
    return RedirectResponse("/admin/?" + urlencode(params), status_code=303)


def _password_allowed(password):
    return len(password.encode("utf-8")) <= 72 and auth.is_password_strong(password)


def _lock_account_changes(db, admin):
    db.execute(text("BEGIN IMMEDIATE"))
    current = db.get(database.User, admin.id, populate_existing=True)
    if not current or not current.is_active or not current.is_admin:
        raise HTTPException(403, "Access denied.")


@router.post("/users/create")
def create_user(
    request: Request,
    username: str = Form(...), 
    password: str = Form(...), 
    is_admin: bool = Form(False),
    can_download: bool = Form(False),
    db: Session = Depends(get_db),
    admin: database.User = Depends(get_current_admin)
):
    if not auth.is_valid_username(username):
        return _users_result(request, "Invalid username", "Nombre de usuario no válido", error=True)
    if not _password_allowed(password):
        return _users_result(request, "Check the password requirements", "Comprueba los requisitos de la contraseña", error=True)
    _lock_account_changes(db, admin)
    key = UserLibraryService.directory_name(username).casefold()
    if any(UserLibraryService.directory_name(name).casefold() == key for name, in db.query(database.User.username)):
        return _users_result(request, "This username or an equivalent name already exists", "Ya existe este nombre de usuario o uno equivalente", error=True)
    try:
        account = auth.create_user_in_db(db, username, password, is_admin=is_admin, can_download=can_download)
    except IntegrityError:
        db.rollback()
        return _users_result(request, "Username already exists", "Ya existe este usuario", error=True)
    return _users_result(request, "Account created", "Cuenta creada", destination=account.id)

@router.post("/users/delete")
def delete_user(
    request: Request,
    user_id: int = Form(...),
    confirm_delete: bool = Form(False),
    db: Session = Depends(get_db),
    admin: database.User = Depends(get_current_admin)
):
    if not confirm_delete:
        return _users_result(request, "Confirm deletion before continuing", "Confirma la eliminación antes de continuar", destination=user_id, error=True)
    _lock_account_changes(db, admin)
    account = db.get(database.User, user_id)
    if not account or account.id == admin.id:
        return _users_result(request, "This account cannot be deleted", "No puedes eliminar esta cuenta", error=True)
    username = account.username
    names = {UserLibraryService.directory_name(username)}
    if auth.is_valid_username(username):
        names.add(username)
    moved = []
    quarantine = None
    try:
        db.delete(account)
        db.flush()
        shared_names = {value.casefold() for name, in db.query(database.User.username) if name
                        for value in (name, UserLibraryService.directory_name(name))}
        root = Path(settings.users_data_path)
        personal = [root / name for name in sorted(names) if name.casefold() not in shared_names]
        for path in personal:
            if path.is_symlink() or path.exists() and not path.is_dir():
                raise ValueError("Unexpected account data path")
            if path.is_dir():
                if quarantine is None:
                    quarantine = Path(mkdtemp(prefix=".deleted-", dir=root))
                target = quarantine / path.name
                path.rename(target)
                moved.append((path, target))
        db.commit()
    except Exception as exc:
        for path, target in reversed(moved):
            try:
                target.rename(path)
            except OSError:
                logger.error("Account deletion could not restore personal data")
        db.rollback()
        if quarantine is not None:
            try:
                quarantine.rmdir()
            except OSError:
                pass
        logger.warning("Account deletion failed (%s)", type(exc).__name__)
        return _users_result(request, "Could not delete the account", "No se pudo eliminar la cuenta", destination=user_id, error=True)
    if quarantine is not None:
        try:
            shutil.rmtree(quarantine)
        except OSError:
            logger.warning("Deleted account has personal data pending cleanup")
            return _users_result(request, "Account removed. Some personal files could not be cleared.",
                                 "Cuenta eliminada. Quedaron archivos personales por limpiar.")
    return _users_result(request, "Account deleted", "Cuenta eliminada")
        
@router.post("/users/reset-password")
def reset_user_password(
    request: Request,
    user_id: int = Form(...),
    new_password: str = Form(...),
    confirm_password: str | None = Form(None),
    db: Session = Depends(get_db),
    admin: database.User = Depends(get_current_admin)
):
    if user_id == admin.id:
        return _users_result(request, "Use Account Settings to change your own password", "Usa Ajustes de cuenta para cambiar tu contraseña", error=True)
    if confirm_password is not None and confirm_password != new_password:
        return _users_result(request, "Passwords do not match", "Las contraseñas no coinciden", destination=user_id, error=True)
    if not _password_allowed(new_password):
        return _users_result(request, "Check the password requirements", "Comprueba los requisitos de la contraseña", destination=user_id, error=True)
    password_hash = auth.get_password_hash(new_password)
    _lock_account_changes(db, admin)
    account = db.get(database.User, user_id)
    if not account:
        return _users_result(request, "Account not found", "No se encontró la cuenta", error=True)
    account.hashed_password = password_hash
    db.commit()
    return _users_result(request, "Password updated. The user must sign in again.",
                         "Contraseña actualizada. El usuario debe volver a iniciar sesión.", destination=user_id)


@router.post("/users/update-state")
def update_user_state(
    request: Request,
    user_id: int = Form(...),
    is_admin: bool = Form(False),
    is_active: bool = Form(False),
    can_download: bool = Form(False),
    db: Session = Depends(get_db),
    admin: database.User = Depends(get_current_admin)
):
    _lock_account_changes(db, admin)
    user_to_edit = db.get(database.User, user_id)
    if not user_to_edit or user_to_edit.id == admin.id:
        return _users_result(request, "This account's access cannot be changed", "No puedes cambiar el acceso de esta cuenta", error=True)

    user_to_edit.is_admin = is_admin
    user_to_edit.is_active = is_active
    user_to_edit.can_download = is_admin or can_download
    db.commit()
    return _users_result(request, "Account access updated", "Acceso de la cuenta actualizado", destination=user_id)

@router.post("/system/flush-ram")
async def flush_ram(db: Session = Depends(get_db), admin: database.User = Depends(get_current_admin)):
    """Limpia el cache de la RAM (Requiere privilegios de root en el host)"""
    try:
        # Sincroniza y limpia caches
        subprocess.run(["sync"], check=True)
        # Nota: En Docker, esto solo funciona si el contenedor tiene privilegios o mapeo de /proc
        # Si falla, es normal por restricciones de seguridad de Docker.
        os.system("echo 3 > /proc/sys/vm/drop_caches")
        return RedirectResponse("/admin/system?msg=RAM cache flushed successfully", status_code=303)
    except Exception as e:
        return RedirectResponse(f"/admin/system?error=Could not flush RAM: {str(e)}", status_code=303)

@router.post("/system/update-download-quota")
async def update_download_quota(storage_limit: int = Form(...), admin: database.User = Depends(get_current_admin)):
    # Blindaje de lógica: No permitas que el sistema acepte basura
    if storage_limit < 1:
        return RedirectResponse("/admin?error=Quota value not allowed", status_code=303)

    # Limitar al máximo físico del disco para evitar overselling accidental
    disk = shutil.disk_usage("/saas-data")
    max_disk_gb = int(disk.total / (1024**3))
    
    if storage_limit > max_disk_gb:
        return RedirectResponse(f"/admin?error=Quota exceeds physical disk ({max_disk_gb}GB)", status_code=303)

    set_global_download_quota_gb(storage_limit)
    return RedirectResponse(f"/admin?msg=Global download quota updated to {storage_limit}GB", status_code=303)

@router.get("/system")
async def system_monitor(request: Request, db: Session = Depends(get_db)):
    get_current_admin(request, db)
    return RedirectResponse(url="/admin/?tab=system", status_code=303)


@router.get("/api/system/monitor")
def system_metrics(admin: database.User = Depends(get_current_admin)):
    from services.system_monitor import snapshot
    return snapshot()

@router.post("/system/purge-storage")
async def purge_storage(admin: database.User = Depends(get_current_admin)):
    """Keep legacy links, but let the administrator review owned candidates."""
    return RedirectResponse('/admin/?tab=files&clean=1', status_code=303)


@router.get("/api/downloads/list")
def list_downloads_api(
    request: Request,
    admin: database.User = Depends(get_current_admin),
):
    """JSON endpoint for AJAX refresh of the admin media inventory.
    Returns the same data as the server-rendered page, preserving
    search filters and pagination from the query string."""
    del admin
    try:
        download_page = int(request.query_params.get("download_page", "1"))
    except ValueError:
        download_page = 1
    try:
        return scan_download_library(
            root=settings.DOWNLOADS_ROOT,
            directory=request.query_params.get("download_path", ""),
            query=request.query_params.get("download_q", ""),
            kind=request.query_params.get("download_kind", "all"),
            page=download_page,
            sort=request.query_params.get("download_sort", "name"),
            descending=request.query_params.get("download_order", "asc") == "desc",
        )
    except ValueError as exc:
        raise HTTPException(403, "Invalid folder path") from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "Folder not found") from exc
    except OSError as exc:
        raise HTTPException(403, "Folder is not accessible") from exc


@router.get("/api/downloads/cleanup")
async def preview_download_cleanup(admin: database.User = Depends(get_current_admin)):
    """Preview stale downloader artifacts and empty folders for the file manager."""
    del admin
    active_job_ids = await _active_downloader_job_ids()
    return await asyncio.to_thread(_storage_cleanup_preview, active_job_ids)


class IdentificationEdit(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    original_title: str | None = Field(default=None, max_length=255)
    localized_title: str | None = Field(default=None, max_length=255)
    media_type: Literal["movie", "series"]
    year: int | None = Field(default=None, ge=1888, le=2200)
    season_number: int | None = Field(default=None, ge=0, le=999)
    episode_numbers: list[Annotated[int, Field(ge=0, le=9999)]] = Field(default_factory=list, max_length=1000)
    tmdb_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    imdb_id: str | None = Field(default=None, pattern=r"^tt\d{7,12}$")

    @model_validator(mode="after")
    def validate_media_identity(self):
        self.title = self.title.strip()
        if not self.title:
            raise ValueError("Title is required")
        if self.media_type == "series" and (self.season_number is None or not self.episode_numbers):
            raise ValueError("Series require a season and at least one episode")
        if self.media_type == "movie":
            self.season_number, self.episode_numbers = None, []
        return self


@router.get("/api/downloads/identification")
def get_identification(relative_path: str, admin=Depends(get_current_admin)):
    try:
        return get_index(settings.DOWNLOADS_ROOT).describe(relative_path)
    except ValueError as exc:
        raise HTTPException(403, "Invalid file path") from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "Completed video not found") from exc


@router.put("/api/downloads/identification")
def edit_identification(relative_path: str, payload: IdentificationEdit, admin=Depends(get_current_admin)):
    return _write_identification(relative_path, payload.model_dump())


@router.delete("/api/downloads/identification")
def reset_identification(relative_path: str, admin=Depends(get_current_admin)):
    return _write_identification(relative_path, None)


def _write_identification(relative_path, data):
    try:
        return get_index(settings.DOWNLOADS_ROOT).set_override(relative_path, data)
    except ValueError as exc:
        raise HTTPException(403, "Invalid file path") from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "Completed video not found") from exc


def _storage_cleanup_preview(active_job_ids):
    preview = scan_download_cleanup(settings.DOWNLOADS_ROOT, active_job_ids)
    cache = storage_maintenance.cache_inventory()
    cache_items = [dict(item, relative_path='@cache/' + item['relative_path']) for item in cache['items']]
    all_items = preview['items'] + cache_items
    # A bounded batch must make progress: parents cannot be removed while
    # their children remain outside the preview. Keep review-only jobs last.
    all_items.sort(key=lambda item: (
        bool(item.get('requires_review')), item['is_directory'],
        Path(item['relative_path']).name == INCOMPLETE_MARKER,
        -len(Path(item['relative_path']).parts), item['relative_path'].casefold(),
    ))
    total_bytes = preview['total_bytes'] + cache['total_bytes']
    from services.admin_download_library import _human_size
    return {**preview, 'items': all_items[:500], 'total_candidates': len(all_items),
            'total_files': preview['total_files'] + len(cache_items),
            'total_bytes': total_bytes, 'total_bytes_label': _human_size(total_bytes),
            'storage': {'disk_free_bytes': disk_free_bytes(settings.DOWNLOADS_ROOT),
                        'reserve_bytes': int(settings.MIN_FREE_DISK_GB * 1024**3),
                        'cache_bytes': cache['used_bytes'],
                        'reserved_bytes': sum(reservation_totals(settings.DOWNLOADS_ROOT).values()),
                        'profile': settings.STORAGE_PROFILE,
                        'download_bytes': get_path_size_bytes(settings.DOWNLOADS_ROOT)}}


def _cleanup_storage(paths, active_job_ids):
    from services.system_monitor import record_cleanup

    downloads_paths = None if paths is None else [path for path in paths if not path.startswith('@cache/')]
    cache_paths = None if paths is None else [path[len('@cache/'):] for path in paths if path.startswith('@cache/')]
    result = cleanup_download_library(settings.DOWNLOADS_ROOT, downloads_paths, active_job_ids)
    cache = storage_maintenance.cleanup_cache(cache_paths)
    outcome = {'deleted': result['deleted'] + ['@cache/' + path for path in cache['deleted']],
            'errors': result['errors'] + [dict(error, relative_path='@cache/' + error['relative_path']) for error in cache['errors']],
            'freed_bytes': result['freed_bytes'] + cache['freed_bytes'],
            'remaining': _storage_cleanup_preview(active_job_ids)}
    record_cleanup(outcome)
    return outcome


@router.post("/api/downloads/cleanup")
async def run_download_cleanup(
    payload: CleanupPayload | None = None,
    admin: database.User = Depends(get_current_admin),
):
    """Remove only the candidates shown by the cleanup preview."""
    del admin
    active_job_ids = await _active_downloader_job_ids()
    if payload and payload.dry_run:
        preview = await asyncio.to_thread(_storage_cleanup_preview, active_job_ids)
        selected = set(payload.paths) if payload.paths is not None else None
        planned = [item for item in preview['items'] if (
            item['relative_path'] in selected if selected is not None else not item.get('requires_review')
        )]
        return {'dry_run': True, 'planned': planned,
                'estimated_bytes': sum(item['size_bytes'] for item in planned), 'remaining': preview}
    return await asyncio.to_thread(
        _cleanup_storage,
        None if payload is None else payload.paths,
        active_job_ids,
    )


@router.get("/api/downloads/file")
def download_admin_file(
    relative_path: str = Query(...),
    admin: database.User = Depends(get_current_admin),
):
    del admin
    try:
        target = resolve_library_path(settings.DOWNLOADS_ROOT, relative_path)
    except ValueError as exc:
        raise HTTPException(403, "Invalid file path") from exc
    if not target.is_file():
        raise HTTPException(404, "File not found")
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


@router.post("/downloads/delete")
async def delete_download(
    relative_path: str = Form(...),
    admin: database.User = Depends(get_current_admin),
):
    try:
        target = resolve_library_path(settings.DOWNLOADS_ROOT, relative_path)
    except ValueError:
        return RedirectResponse("/admin?error=Invalid file", status_code=303)
    if not target.exists() or not target.is_file():
        return RedirectResponse("/admin?error=Invalid file", status_code=303)

    try:
        target.unlink()
        await asyncio.to_thread(sync_library_paths, settings.DOWNLOADS_ROOT, [relative_path])
        return RedirectResponse(f"/admin?msg=File deleted: {relative_path}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/admin?error=Could not delete file: {exc}", status_code=303)


@router.delete("/downloads/delete")
async def delete_download_api(
    relative_path: str = Query(...),
    admin: database.User = Depends(get_current_admin),
):
    """AJAX file deletion for the admin media inventory. Returns JSON so the
    frontend can remove the row without a full page reload, preserving scroll
    position and filters."""
    del admin
    try:
        target = resolve_library_path(settings.DOWNLOADS_ROOT, relative_path)
    except ValueError:
        raise HTTPException(403, "Invalid file path")
    if not target.is_file():
        raise HTTPException(404, "File not found")
    try:
        target.unlink()
        await asyncio.to_thread(sync_library_paths, settings.DOWNLOADS_ROOT, [relative_path])
        return {"success": True, "relative_path": relative_path}
    except OSError as exc:
        raise HTTPException(500, f"Could not delete file: {exc}")


# ------------------------------------------------------------------ #
# #9: TMDB API key management (admin-only, hot-reloadable)            #
# ------------------------------------------------------------------ #
from services.tmdb_service import tmdb_service


@router.get("/api/tmdb-key")
def get_tmdb_key(admin: database.User = Depends(get_current_admin)):
    """Return whether a TMDB key is configured and its source."""
    del admin
    return tmdb_service.key_status()


class TmdbKeyPayload(BaseModel):
    api_key: str = Field(min_length=1, max_length=256)


@router.put("/api/tmdb-key")
def set_tmdb_key(
    payload: TmdbKeyPayload,
    admin: database.User = Depends(get_current_admin),
):
    """Persist the admin key for every worker using this data volume."""
    del admin
    key = payload.api_key.strip()
    if not key:
        raise HTTPException(422, "TMDB API key cannot be empty")
    try:
        return tmdb_service.set_key(key)
    except OSError as exc:
        raise HTTPException(500, "Could not save TMDB key") from exc


@router.delete("/api/tmdb-key")
def delete_tmdb_key(admin: database.User = Depends(get_current_admin)):
    """Remove the admin-managed TMDB key file and hot-reload."""
    del admin
    try:
        return tmdb_service.set_key(None)
    except OSError as exc:
        raise HTTPException(500, "Could not delete TMDB key") from exc


def _update_response(action):
    try:
        result = action()
        return JSONResponse(result, status_code=202 if result["state"] == "updating" else 200)
    except UpdateError as exc:
        return JSONResponse({**updater.status(), "detail": str(exc)}, status_code=exc.status_code)


@router.get("/system/update/status")
def system_update_status(admin: database.User = Depends(get_current_admin)):
    return updater.status()


class UpdateSourcePayload(BaseModel):
    mode: str | None = Field(None, pattern="^(branch|release)$")
    provider: str | None = Field(None, pattern="^(auto|gitea|github)$")
    api_url: str | None = Field(None, max_length=1000)
    repository: str | None = Field(None, max_length=255)
    api_token: str | None = Field(None, max_length=4096)
    automatic_checks: bool | None = None
    check_interval_hours: int | None = Field(None, ge=1, le=168)


@router.get("/system/update/config")
def update_source(admin: database.User = Depends(get_current_admin)):
    return updater.configuration()


@router.put("/system/update/config")
def configure_update_source(payload: UpdateSourcePayload, admin: database.User = Depends(get_current_admin)):
    patch = payload.model_dump(exclude_unset=True)
    if any(value is None for value in patch.values()):
        raise HTTPException(422, "Update source settings cannot be null")
    try:
        return updater.configure(patch)
    except UpdateError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/system/update/history")
def update_history(admin: database.User = Depends(get_current_admin)):
    return {"items": updater.history()}


@router.get("/system/update/backups")
def update_backups(admin: database.User = Depends(get_current_admin)):
    return {"items": updater.backups()}


@router.post("/system/update/backups", status_code=201)
def create_update_backup(admin: database.User = Depends(get_current_admin)):
    try:
        with updater.lock():
            updater.recover()
            return updater.backup()
    except UpdateError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/system/update/backups/{name}")
def download_update_backup(name: str, admin: database.User = Depends(get_current_admin)):
    import re
    if not re.fullmatch(r"\d{8}-\d{6}-[a-f0-9]{8}\.zip", name):
        raise HTTPException(404, "Backup not found")
    path = updater.directory / "backups" / name
    if not path.is_file() or path.is_symlink():
        raise HTTPException(404, "Backup not found")
    return FileResponse(path, filename=name, media_type="application/zip", headers={"Cache-Control": "private, no-store"})


@router.post("/system/update/check")
def system_update_check(admin: database.User = Depends(get_current_admin)):
    return _update_response(updater.check)


@router.post("/system/update/git-pull")
def system_git_pull(db: Session = Depends(get_db), admin: database.User = Depends(get_current_admin)):
    # Keep the existing URL for clients; it now completes the Git/Compose update.
    return _update_response(lambda: updater.start("update"))


@router.post("/system/update/docker-restart")
def system_docker_restart(db: Session = Depends(get_db), admin: database.User = Depends(get_current_admin)):
    return _update_response(lambda: updater.start("restart"))


@router.post("/system/update/docker-recreate")
def system_docker_recreate(db: Session = Depends(get_db), admin: database.User = Depends(get_current_admin)):
    return _update_response(lambda: updater.start("rebuild"))
