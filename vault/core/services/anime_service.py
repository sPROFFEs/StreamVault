import asyncio
from collections import OrderedDict
from datetime import date
import re
import time
import unicodedata

import httpx
from bs4 import BeautifulSoup


_ANILIST = "https://graphql.anilist.co"
_FIELDS = "id title { english romaji native } coverImage { large } averageScore episodes seasonYear season status"
_SEARCH = f"""query ($search: String, $season: MediaSeason, $year: Int, $sort: [MediaSort]) {{
    Page(page: 1, perPage: 24) {{ media(type: ANIME, isAdult: false, search: $search,
        season: $season, seasonYear: $year, sort: $sort) {{ {_FIELDS} }} }}
}}"""
_DETAIL = f"""query ($id: Int!) {{ Media(id: $id, type: ANIME, isAdult: false) {{
    {_FIELDS} description(asHtml: false) genres trailer {{ id site }}
    externalLinks {{ site url type }} siteUrl
}} }}"""
_ENMA_BY_MAL = """query ($malId: Int!) {
    Media(idMal: $malId, type: ANIME, isAdult: false) { id title { english romaji native } }
}"""


def _enma_url(anilist_id, title):
    if type(anilist_id) is not int or anilist_id <= 0:
        return None
    text = unicodedata.normalize("NFKD", (title or "").replace("'", "").replace("’", ""))
    slug = re.sub(r"[^a-z0-9]+", "-", text.encode("ascii", "ignore").decode().lower()).strip("-")
    return f"https://www.enma.lol/{slug or 'anime'}-{anilist_id}"


class AnimeUnavailable(RuntimeError):
    pass


class AnimeService:
    def __init__(self, *, client=None) -> None:
        self.base_url = "https://api.jikan.moe/v4"
        self._client = client
        self._owns_client = client is None
        self._cache = OrderedDict()
        self._pending = {}
        self._retry_anilist = 0.0

    @property
    def client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(6, connect=3, pool=2),
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))
        return self._client

    async def close(self):
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _cached(self, key, ttl, load):
        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            self._cache.move_to_end(key)
            return cached[1]
        pending = self._pending.get(key)
        if pending is None:
            if len(self._pending) >= 12:
                raise AnimeUnavailable()
            async def refresh():
                try:
                    result = await load()
                    duration = min(ttl, 30) if isinstance(result, dict) and result.get("source") == "Jikan" else ttl
                    self._cache[key] = (time.monotonic() + duration, result)
                    self._cache.move_to_end(key)
                    if len(self._cache) > 128:
                        self._cache.popitem(last=False)
                    return result
                finally:
                    self._pending.pop(key, None)
            pending = self._pending[key] = asyncio.create_task(refresh())
            pending.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        return await asyncio.shield(pending)

    async def _anilist(self, query, variables):
        if time.monotonic() < self._retry_anilist:
            raise AnimeUnavailable()
        try:
            async with asyncio.timeout(8):
                response = await self.client.post(_ANILIST, json={"query": query, "variables": variables})
            if response.status_code == 404:
                return {}
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                self._retry_anilist = time.monotonic() + (min(int(retry), 3600) if retry.isdecimal() and len(retry) < 8 else 60)
            response.raise_for_status()
            data = response.json()
            if data.get("errors") and not data.get("data"):
                raise ValueError("AniList returned an invalid response")
            return data.get("data") or {}
        except (httpx.HTTPError, TimeoutError, ValueError, AttributeError) as exc:
            self._retry_anilist = max(self._retry_anilist, time.monotonic() + 10)
            raise AnimeUnavailable() from exc

    async def catalog(self, view, query=""):
        async def load():
            params = {"sort": ["SCORE_DESC", "POPULARITY_DESC"] if view == "top" else ["POPULARITY_DESC"]}
            if view == "season":
                today = date.today()
                params.update(season=("WINTER", "SPRING", "SUMMER", "FALL")[(today.month - 1) // 3], year=today.year)
            if query:
                params.update(search=query, sort=["SEARCH_MATCH"])
            try:
                data = await self._anilist(_SEARCH, params)
                rows = (data.get("Page") or {}).get("media", [])
                return {"source": "AniList", "items": [self._anilist_item(item) for item in rows if item and item.get("id")]}
            except AnimeUnavailable:
                try:
                    if query:
                        items = await self.search(query)
                    elif view == "top":
                        items = await self.get_top()
                    else:
                        items = await self.get_current_season()
                except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                    raise AnimeUnavailable() from exc
                return {"source": "Jikan", "items": [item for item in items if item["id"]]}
        return await self._cached((view, query.casefold()), 120, load)

    async def catalog_detail(self, source, anime_id):
        async def load():
            if source == "jikan":
                try:
                    result = await self.get_details(anime_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        return None
                    raise AnimeUnavailable() from exc
                except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                    raise AnimeUnavailable() from exc
                if result:
                    try:
                        async with asyncio.timeout(3):
                            match = (await self._anilist(_ENMA_BY_MAL, {"malId": anime_id})).get("Media")
                        if match:
                            result["enma_url"] = self._anilist_item(match)["enma_url"]
                    except (AnimeUnavailable, TimeoutError):
                        pass
                return result
            item = (await self._anilist(_DETAIL, {"id": anime_id})).get("Media")
            return self._anilist_item(item, detail=True) if item else None
        return await self._cached((source, anime_id), 300, load)

    def _anilist_item(self, item, *, detail=False):
        title = item.get("title") or {}
        name = title.get("english") or title.get("romaji") or title.get("native")
        score = item.get("averageScore")
        result = {"id": item["id"], "title": name, "enma_url": _enma_url(item["id"], name),
                  "poster_url": (item.get("coverImage") or {}).get("large"), "year": item.get("seasonYear"),
                  "score": score / 10 if isinstance(score, (int, float)) else None, "episodes": item.get("episodes"),
                  "season": item.get("season"), "status": item.get("status")}
        if detail:
            trailer = item.get("trailer") or {}
            links = item.get("externalLinks") or []
            result.update(synopsis=BeautifulSoup(item.get("description") or "", "html.parser").get_text(" ", strip=True),
                          genres=item.get("genres") or [], url=item.get("siteUrl"),
                          streaming=[{"name": link.get("site"), "url": link.get("url")} for link in links
                                     if link and link.get("type") == "STREAMING"],
                          trailer_url=f"https://www.youtube.com/watch?v={trailer.get('id')}" if trailer.get("site") == "youtube" else None)
        return result

    async def get_current_season(self) -> list[dict]:
        data = await self._get("/seasons/now")
        return [self._format_item(item) for item in data.get("data", [])]

    async def get_top(self) -> list[dict]:
        data = await self._get("/top/anime")
        return [self._format_item(item) for item in data.get("data", [])]

    async def search(self, query: str) -> list[dict]:
        data = await self._get("/anime", params={"q": query, "limit": 24})
        return [self._format_item(item) for item in data.get("data", [])]

    async def get_details(self, mal_id: int) -> dict:
        data = await self._get(f"/anime/{mal_id}/full")
        return self._format_detail(data["data"]) if data.get("data") else None

    async def _get(self, path: str, params: dict | None = None) -> dict:
        async with asyncio.timeout(8):
            response = await self.client.get(f"{self.base_url}{path}", params=params)
        response.raise_for_status()
        return response.json()

    def _format_item(self, item: dict) -> dict:
        return {
            "id": item.get("mal_id"),
            "title": item.get("title"),
            "synopsis": item.get("synopsis"),
            "poster_url": (((item.get("images") or {}).get("jpg") or {}).get("large_image_url")
                           or ((item.get("images") or {}).get("jpg") or {}).get("image_url")),
            "score": item.get("score"),
            "episodes": item.get("episodes"),
            "year": item.get("year"),
            "season": item.get("season"),
            "status": item.get("status"),
            "trailer_url": ((item.get("trailer") or {}).get("embed_url") or (item.get("trailer") or {}).get("url")),
        }

    def _format_detail(self, item: dict) -> dict:
        detail = self._format_item(item)
        detail["streaming"] = item.get("streaming") or []
        detail["external"] = item.get("external") or []
        detail["studios"] = [studio.get("name") for studio in item.get("studios", [])]
        detail["genres"] = [genre.get("name") for genre in item.get("genres", [])]
        detail["url"] = item.get("url")
        return detail


anime_service = AnimeService()
