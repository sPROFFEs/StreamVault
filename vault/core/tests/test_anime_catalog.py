import asyncio
import json

import httpx

from services.anime_service import AnimeService


def test_internal_anime_search_uses_anilist_and_keeps_provider_identity():
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.host == "graphql.anilist.co"
        payload = json.loads(request.content)
        assert payload["variables"]["search"] == "Frieren"
        assert "isAdult: false" in payload["query"]
        return httpx.Response(200, json={"data": {"Page": {"media": [{
            "id": 154587, "title": {"english": "Frieren", "romaji": "Sousou no Frieren"},
            "seasonYear": 2023, "averageScore": 90,
        }]}}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            service = AnimeService(client=client)
            for _ in range(2):
                catalog = await service.catalog("search", "Frieren")
                assert catalog["source"] == "AniList"
                assert catalog["items"][0]["id"] == 154587
                assert catalog["items"][0]["title"] == "Frieren"
                assert catalog["items"][0]["enma_url"] == "https://www.enma.lol/frieren-154587"
        assert len(calls) == 1

    asyncio.run(scenario())


def test_jikan_detail_uses_the_anilist_id_for_enma():
    def respond(request):
        if request.url.host == "api.jikan.moe":
            return httpx.Response(200, json={"data": {"mal_id": 52991, "title": "Sousou no Frieren"}})
        assert json.loads(request.content)["variables"] == {"malId": 52991}
        return httpx.Response(200, json={"data": {"Media": {
            "id": 154587, "title": {"english": "Frieren: Beyond Journey's End"},
        }}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            detail = await AnimeService(client=client).catalog_detail("jikan", 52991)
            assert detail["enma_url"] == "https://www.enma.lol/frieren-beyond-journeys-end-154587"

    asyncio.run(scenario())


def test_anilist_outage_keeps_catalog_available_via_jikan():
    def respond(request):
        if request.url.host == "graphql.anilist.co":
            return httpx.Response(429, headers={"Retry-After": "30"})
        assert request.url.host == "api.jikan.moe"
        return httpx.Response(200, json={"data": [{"mal_id": 52991, "title": "Frieren"}]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            catalog = await AnimeService(client=client).catalog("season")
            assert catalog["source"] == "Jikan"
            assert catalog["items"][0]["id"] == 52991

    asyncio.run(scenario())
