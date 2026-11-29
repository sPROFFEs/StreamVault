from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request

from services.anime_service import AnimeUnavailable, anime_service
from shared_templates import templates

router = APIRouter(prefix="/anime", tags=["Anime"])


@router.get("")
async def anime_page(request: Request):
    return templates.TemplateResponse(request, "anime.html")


@router.get("/api/catalog")
async def anime_catalog(view: Literal["season", "top", "search"] = "season", q: str = Query("", max_length=100)):
    query = q.strip() if view == "search" else ""
    if view == "search" and not query:
        return {"source": "AniList", "items": []}
    try:
        return await anime_service.catalog(view, query)
    except AnimeUnavailable as exc:
        raise HTTPException(503, "Anime catalogue temporarily unavailable") from exc


@router.get("/api/catalog/{source}/{anime_id}")
async def anime_catalog_detail(source: Literal["anilist", "jikan"], anime_id: int = Path(gt=0)):
    try:
        result = await anime_service.catalog_detail(source, anime_id)
    except AnimeUnavailable as exc:
        raise HTTPException(503, "Anime details temporarily unavailable") from exc
    if not result:
        raise HTTPException(404, "Anime not found")
    return result


@router.get("/api/season")
async def anime_season():
    return await anime_service.get_current_season()


@router.get("/api/top")
async def anime_top():
    return await anime_service.get_top()


@router.get("/api/search")
async def anime_search(q: str):
    if not q.strip():
        return []
    return await anime_service.search(q.strip())


@router.get("/api/{mal_id}")
async def anime_detail(mal_id: int):
    detail = await anime_service.get_details(mal_id)
    if not detail:
        raise HTTPException(404, "Anime no encontrado")
    return detail
