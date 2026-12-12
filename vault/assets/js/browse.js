const LANG = window.APP_LANG === "es" ? "es" : "en";
const TMDB_LANG = LANG === "es" ? "es-ES" : "en-US";
const TEXT = {
    en: {
        favorites: "Favorites",
        downloads: "Downloaded",
        catalog: "Catalog",
        savedLibrary: "Saved personal library for this user.",
        downloadedLibrary: "Movies and episodes available on this server and connected nodes.",
        resultsFor: (query) => `Results for "${query}".`,
        trendingCaption: "Discover your next movie or series.",
        untitled: "Untitled",
        noDate: "No date",
        unrated: "unrated",
    },
    es: {
        favorites: "Favoritos",
        downloads: "Descargado",
        catalog: "Catálogo",
        savedLibrary: "Biblioteca personal guardada por usuario.",
        downloadedLibrary: "Películas y episodios disponibles en este servidor y los nodos conectados.",
        resultsFor: (query) => `Resultados para "${query}".`,
        trendingCaption: "Descubre tu próxima película o serie.",
        untitled: "Sin titulo",
        noDate: "Sin fecha",
        unrated: "sin rating",
    },
}[LANG];

const TMDB_CACHE = {
    has(key) { try { return sessionStorage.getItem(`sv_tmdb_${key}`) !== null; } catch (_) { return false; } },
    get(key) { try { return JSON.parse(sessionStorage.getItem(`sv_tmdb_${key}`)); } catch(_) { return null; } },
    set(key, val) { try { sessionStorage.setItem(`sv_tmdb_${key}`, JSON.stringify(val)); } catch(_) {} }
};

const state = {
    mediaType: "movie", // "movie" | "tv"
    view: "discover",   // "discover" | "favorites" | "downloads"
    query: "",
    genre: "",
    sortBy: "popularity.desc",
    genreList: [],
    items: new Map(),
    favorites: new Map(),
    searchTimer: null,
    page: 1,
    loadingMore: false,
    generation: 0,
    controller: null,
    favoritesLoaded: false,
    hasMore: false,
    failedPage: false,
    metadataQueue: Promise.resolve(),
};

const elements = {
    typeFilter: document.getElementById("type-filter"),
    genreFilter: document.getElementById("genre-filter"),
    sortFilter: document.getElementById("sort-filter"),
    viewFilter: document.getElementById("view-filter"),
    search: document.getElementById("browse-search"),
    refreshButton: document.getElementById("refresh-button"),
    resultsTitle: document.getElementById("results-title"),
    resultsCaption: document.getElementById("results-caption"),
    resultsCount: document.getElementById("results-count"),
    grid: document.getElementById("browse-grid"),
    empty: document.getElementById("browse-empty"),
    loadMoreButton: document.getElementById("load-more-button"),
};

async function boot() {
    const params = new URLSearchParams(window.location.search);
    state.mediaType = params.get("type") || "movie";
    state.view = params.get("view") || "discover";
    state.query = params.get("q") || "";
    state.genre = params.get("genre") || "";
    state.sortBy = params.get("sort") || "popularity.desc";

    if (elements.typeFilter) elements.typeFilter.value = state.mediaType;
    if (elements.viewFilter) elements.viewFilter.value = state.view;
    updateSortOptions();
    if (elements.search) elements.search.value = state.query;

    elements.typeFilter?.addEventListener("change", onTypeChange);
    elements.genreFilter?.addEventListener("change", onGenreChange);
    elements.sortFilter?.addEventListener("change", onSortChange);
    elements.viewFilter?.addEventListener("change", onViewChange);
    elements.search?.addEventListener("input", onSearchInput);
    elements.loadMoreButton?.addEventListener("click", loadMore);

    elements.empty.querySelector("button")?.addEventListener("click", resetFilters);
    document.getElementById("retry-catalog")?.addEventListener("click", () => {
        if (state.failedPage) loadMore();
        else loadCatalog(true);
    });
    elements.refreshButton.onclick = () => loadCatalog(true);
    elements.genreFilter.disabled = state.view !== "discover";
    // Genres and results do not depend on one another.
    loadGenres();
    if (!restoreCatalog()) loadCatalog();
}

async function loadGenres() {
    try {
        const mediaType = state.mediaType;
        const res = await fetch(`/api/tmdb/genres/${mediaType}?lang=${LANG}`);
        if (!res.ok) return;
        const genres = await res.json();
        if (mediaType !== state.mediaType) return;
        state.genreList = Array.isArray(genres) ? genres : [];
        if (elements.genreFilter) {
            const allOption = `<option value="">${LANG === "es" ? "Todos los géneros" : "All genres"}</option>`;
            elements.genreFilter.innerHTML = allOption + state.genreList.map(g => `<option value="${g.id}">${escapeHtml(g.name)}</option>`).join("");
            if (state.genre) {
                if (!state.genreList.some(g => String(g.id) === String(state.genre))) {
                    const option = new Option(LANG === "es" ? "Género seleccionado" : "Selected genre", state.genre);
                    elements.genreFilter.add(option);
                }
                elements.genreFilter.value = state.genre;
            } else {
                state.genre = "";
                elements.genreFilter.value = "";
            }
        }
    } catch (err) {
        console.error("Failed to load genres", err);
    }
}

async function requestJSON(url, signal) {
    const response = await fetch(url, { signal });
    if (!response.ok) throw new Error(`Request failed: ${response.status}`);
    return response.json();
}

async function loadCatalog(force = false) {
    clearTimeout(state.searchTimer);
    const generation = ++state.generation;
    state.controller?.abort();
    state.controller = new AbortController();
    const signal = state.controller.signal;
    state.loadingMore = false;
    state.page = 1;
    state.hasMore = false;
    state.failedPage = false;
    state.metadataQueue = Promise.resolve();
    if (force) state.favoritesLoaded = false;
    const filters = { ...state };
    const retrying = document.activeElement?.id === "retry-catalog";
    showLoading();
    try {
        let items;
        if (filters.view === "favorites") {
            await loadFavorites(signal);
            items = getFavoriteItems();
        } else if (filters.view === "downloads") {
            const result = await loadDownloadedPage(filters, 1, signal);
            if (generation !== state.generation) return;
            items = result.items;
            state.hasMore = result.hasMore;
        } else {
            items = await loadDiscoverItems(filters, signal);
        }
        if (generation !== state.generation) return;
        renderCatalog(items);
        if (retrying) (elements.grid.querySelector("a") || elements.search).focus();
    } catch (error) {
        if (generation !== state.generation || error.name === "AbortError") return;
        elements.grid.replaceChildren();
        elements.resultsCount.textContent = "";
        document.getElementById("browse-error").hidden = false;
    } finally {
        if (generation === state.generation) elements.grid.setAttribute("aria-busy", "false");
    }
}

function showLoading() {
    elements.grid.setAttribute("aria-busy", "true");
    elements.resultsCount.textContent = LANG === "es" ? "Cargando…" : "Loading…";
    elements.grid.innerHTML = Array.from({ length: 8 }, () =>
        `<div class="catalog-card catalog-card--skeleton" aria-hidden="true"><div class="catalog-card__skeleton-img"></div><div class="catalog-card__skeleton-line"></div></div>`
    ).join("");
    elements.empty.hidden = true;
    document.getElementById("browse-error").hidden = true;
    elements.loadMoreButton.hidden = true;
    elements.loadMoreButton.disabled = false;
    elements.loadMoreButton.textContent = LANG === "es" ? "Cargar más" : "Load more";
}

async function loadDownloadedPage(filters, page, signal) {
    const isSeries = filters.mediaType === "tv";
    const params = new URLSearchParams({
        origin: "all", media_type: isSeries ? "series" : "movie", sort: filters.sortBy,
        page, page_size: 40,
    });
    if (filters.query) params.set("q", filters.query);
    const data = await requestJSON(`/api/downloads/library?${params}`, signal);
    const items = (isSeries ? data.series : data.movies) || [];
    const cards = isSeries ? groupDownloadedEpisodes(items) :
        items.map(item => ({...item, downloaded_movie_path: item.relative_path}));
    return {items: cards, hasMore: page < Number(data.pages || 1)};
}

const normalizeTitle = value => String(value || "").normalize("NFKD").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "");

function groupDownloadedEpisodes(episodes) {
    const shows = new Map();
    for (const episode of episodes) {
        const title = episode.title || episode.name;
        const key = episode.series_key || (episode.tmdb_id ? `tmdb:${episode.tmdb_id}` :
            `title:${episode.year || ""}:${normalizeTitle(title) || title || episode.relative_path}`);
        if (!shows.has(key)) shows.set(key, {item: {...episode, title, series_key: key}, numbers: new Set()});
        const show = shows.get(key);
        const numbers = episode.episode_numbers?.length ? episode.episode_numbers : [episode.episode_number];
        for (const number of numbers) {
            if (Number.isInteger(number)) show.numbers.add(`${episode.season_number ?? 1}:${number}`);
        }
    }
    return [...shows.values()].map(({item, numbers}) => ({...item, episode_count: numbers.size}));
}

function hydrateDownloadedCards(items, cards) {
    const signal = state.controller.signal;
    const generation = state.generation;
    const pending = items.filter(item => !item.poster_path && !item.poster_url ||
        item.downloaded_movie_path && !item.tmdb_id && !item.id);
    state.metadataQueue = state.metadataQueue.then(async () => {
        for (let i = 0; i < pending.length && !signal.aborted; i += 4) {
            await Promise.all(pending.slice(i, i + 4).map(async item => {
                const enriched = await enrichDownloadedItem(item, signal);
                if (enriched === item || signal.aborted || generation !== state.generation) return;
                const key = catalogKey(item);
                const card = cards.get(key);
                if (!card?.isConnected) return;
                state.items.set(key, enriched);
                // Keep the link itself so keyboard and remote focus survive artwork updates.
                const updated = renderCard(enriched);
                for (const name of ["href", "aria-label", "data-id"]) card.setAttribute(name, updated.getAttribute(name));
                card.replaceChildren(...updated.childNodes);
            }));
        }
    });
}

async function enrichDownloadedItem(item, signal) {
    const type = state.mediaType;
    const query = item.title || item.name;
    const year = Number(item.year) || null;
    const id = item.tmdb_id || item.id;
    if (!id && !query) return item;
    const identity = item.downloaded_movie_path
        ? JSON.stringify([item.downloaded_movie_path, item.modified_at, item.size_bytes])
        : `${query}:${year || ""}`;
    const cacheKey = id ? `library:${TMDB_LANG}:${type}:${id}` : `library-v2:${TMDB_LANG}:${type}:${identity}`;
    try {
        let metadata;
        if (TMDB_CACHE.has(cacheKey)) {
            metadata = TMDB_CACHE.get(cacheKey);
        } else {
            const params = new URLSearchParams({lang: TMDB_LANG});
            if (id) {
                metadata = await requestJSON(`/api/tmdb/${type}/${id}?${params}`, signal);
                if (Number(metadata.id) !== Number(id)) return item;
            } else if (item.downloaded_movie_path) {
                params.set("path", item.downloaded_movie_path);
                metadata = await requestJSON(`/api/downloads/files/catalog-metadata?${params}`, signal);
                if (!metadata?.id) metadata = null;
            } else {
                params.set("q", query);
                if (year) params.set("year", year);
                const results = normalizeResults(await requestJSON(`/api/tmdb/search/${type}?${params}`, signal));
                const titleKey = normalizeTitle(query);
                const matches = new Map();
                for (const candidate of results) {
                    const date = candidate.release_date || candidate.first_air_date || "";
                    const names = [candidate.title, candidate.name, candidate.original_title, candidate.original_name];
                    if (candidate.id && names.some(name => name && normalizeTitle(name) === titleKey) &&
                        (!year || Number(date.slice(0, 4)) === year)) matches.set(candidate.id, candidate);
                }
                metadata = matches.size === 1 ? matches.values().next().value : null;
            }
            if (!signal.aborted && (metadata || !item.downloaded_movie_path)) TMDB_CACHE.set(cacheKey, metadata);
        }
        return metadata ? {...metadata, ...item, id: metadata.id, poster_path: metadata.poster_path} : item;
    } catch (_) {
        return item;
    }
}

function filterItems(items, filters) {
    const query = filters.query.toLocaleLowerCase();
    const result = items.filter(item => (!query || String(item.title || item.name || "").toLocaleLowerCase().includes(query)) &&
        (!filters.genre || filters.view !== "discover" || item.genre_ids?.includes(Number(filters.genre))));
    if (filters.sortBy === "vote_average.desc") result.sort((a, b) => (b.vote_average || b.rating || 0) - (a.vote_average || a.rating || 0));
    if (filters.sortBy === "primary_release_date.desc") result.sort((a, b) => (b.release_date || b.first_air_date || "").localeCompare(a.release_date || a.first_air_date || ""));
    return result;
}

async function loadDiscoverItems(filters = state, signal, page = state.page) {
    const langParam = `lang=${encodeURIComponent(TMDB_LANG)}`;
    if (filters.query) {
        const items = normalizeResults(await requestJSON(`/api/tmdb/search/${filters.mediaType}?q=${encodeURIComponent(filters.query)}&${langParam}`, signal));
        // The service already matches localized/alternative titles.
        return filterItems(items, { ...filters, query: "" });
    }
    let sortField = filters.sortBy || "popularity.desc";
    if (sortField === "primary_release_date.desc" && filters.mediaType === "tv") sortField = "first_air_date.desc";
    let endpoint = `/api/tmdb/discover/${filters.mediaType}?sort_by=${encodeURIComponent(sortField)}&page=${page}&${langParam}`;
    if (filters.genre) endpoint += `&with_genres=${encodeURIComponent(filters.genre)}`;
    if (filters.sortBy === "vote_average.desc") endpoint += "&vote_count.gte=100";
    return normalizeResults(await requestJSON(endpoint, signal));
}

function normalizeResults(payload) {
    if (Array.isArray(payload)) return payload;
    return Array.isArray(payload?.results) ? payload.results : [];
}

async function loadMore() {
    const downloaded = state.view === "downloads";
    if (state.loadingMore || !(downloaded ? state.hasMore : state.view === "discover" && !state.query)) return;
    state.loadingMore = true;
    const generation = state.generation;
    const nextPage = state.page + 1;
    const trigger = document.activeElement;
    const signal = state.controller.signal;
    elements.grid.setAttribute("aria-busy", "true");
    elements.loadMoreButton.disabled = true;
    try {
        const result = downloaded ? await loadDownloadedPage(state, nextPage, signal) :
            {items: await loadDiscoverItems({...state}, signal, nextPage)};
        if (generation !== state.generation) return;
        state.page = nextPage;
        const firstNewCard = appendCatalog(result.items);
        state.hasMore = downloaded ? result.hasMore : result.items.length >= 20;
        elements.loadMoreButton.hidden = !state.hasMore;
        state.failedPage = false;
        document.getElementById("browse-error").hidden = true;
        if ((trigger === elements.loadMoreButton || trigger?.id === "retry-catalog") &&
            (document.activeElement === trigger || document.activeElement === document.body)) {
            (firstNewCard || elements.grid.querySelector("a") || elements.search).focus({preventScroll: true});
        }
    } catch (error) {
        if (generation !== state.generation || error.name === "AbortError") return;
        state.failedPage = true;
        document.getElementById("browse-error").hidden = false;
    } finally {
        if (generation === state.generation) {
            state.loadingMore = false;
            elements.grid.setAttribute("aria-busy", "false");
            elements.loadMoreButton.disabled = false;
        }
    }
}

async function loadFavorites(signal) {
    if (state.favoritesLoaded) return;
    const data = await requestJSON("/api/library/favorites", signal);
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    state.favorites = new Map((data.items || []).map(item => [`${item.media_type}:${item.tmdb_id}`, item]));
    state.favoritesLoaded = true;
}

function getFavoriteItems() {
    return filterItems([...state.favorites.values()], state)
        .filter((item) => item.media_type === state.mediaType)
        .map((item) => ({
            id: item.tmdb_id,
            media_type: item.media_type,
            title: item.title,
            name: item.title,
            poster_path: item.poster_path,
            release_date: item.release_date,
            vote_average: item.rating,
        }));
}

async function onTypeChange() {
    state.mediaType = elements.typeFilter.value;
    state.genre = "";
    loadGenres();
    updateQueryString();
    loadCatalog();
}

function onGenreChange() {
    state.genre = elements.genreFilter.value;
    updateQueryString();
    loadCatalog();
}

function onSortChange() {
    state.sortBy = elements.sortFilter.value;
    updateQueryString();
    loadCatalog();
}

function defaultSort() {
    return state.view === "downloads" ? "recent" : "popularity.desc";
}

function updateSortOptions() {
    const downloaded = state.view === "downloads";
    for (const option of elements.sortFilter.options) {
        option.hidden = option.disabled = option.hasAttribute("data-library-sort") !== downloaded;
    }
    if (!Array.from(elements.sortFilter.options).some(option => option.value === state.sortBy && !option.disabled)) {
        state.sortBy = defaultSort();
    }
    elements.sortFilter.value = state.sortBy;
}

function onViewChange() {
    state.view = elements.viewFilter.value;
    updateSortOptions();
    elements.genreFilter.disabled = state.view !== "discover";
    updateQueryString();
    loadCatalog();
}

function onSearchInput() {
    const query = elements.search.value.trim();
    if (query === state.query) return;
    state.query = query;
    ++state.generation;
    state.controller?.abort();
    elements.resultsCount.textContent = LANG === "es" ? "Buscando…" : "Searching…";
    window.clearTimeout(state.searchTimer);
    state.searchTimer = window.setTimeout(() => {
        updateQueryString();
        loadCatalog();
    }, 250);
}

function updateQueryString() {
    const params = new URLSearchParams();
    params.set("type", state.mediaType);
    params.set("view", state.view);
    if (state.genre) params.set("genre", state.genre);
    if (state.sortBy && state.sortBy !== defaultSort()) params.set("sort", state.sortBy);
    if (state.query) params.set("q", state.query);
    window.history.replaceState({ ...history.state }, "", `${window.location.pathname}?${params.toString()}`);
}

function renderCatalog(items) {
    state.items.clear();

    elements.resultsTitle.textContent = state.view === "favorites"
        ? TEXT.favorites : state.view === "downloads" ? TEXT.downloads : TEXT.catalog;
    elements.resultsCaption.textContent = state.view === "favorites"
        ? TEXT.savedLibrary
        : state.view === "downloads" ? TEXT.downloadedLibrary
            : (state.query ? TEXT.resultsFor(state.query) : TEXT.trendingCaption);
    elements.resultsCount.textContent = `${items.length} ${LANG === "es" ? "resultados" : "results"}`;

    if (!items.length) {
        elements.grid.innerHTML = "";
        elements.empty.hidden = false;
        elements.loadMoreButton.hidden = true;
        return;
    }

    elements.empty.hidden = true;
    elements.grid.replaceChildren();
    appendCatalog(items);
    elements.loadMoreButton.hidden = state.view === "downloads" ? !state.hasMore :
        state.view !== "discover" || !!state.query || items.length < 20;
}

function catalogKey(item) {
    return String(item.series_key || item.relative_path || item.id);
}

function appendCatalog(items) {
    const cards = new Map(), added = [];
    for (const item of items) {
        const key = catalogKey(item);
        if (state.items.has(key)) continue;
        state.items.set(key, item);
        cards.set(key, renderCard(item));
        added.push(item);
    }
    elements.grid.append(...cards.values());
    if (state.view === "downloads") hydrateDownloadedCards(added, cards);
    elements.resultsCount.textContent = `${state.items.size} ${LANG === "es" ? "resultados" : "results"}`;
    return cards.values().next().value;
}

function renderCard(item) {
    const actions = state.view === 'favorites';
    const mediaType = item.media_type || state.mediaType;
    const id = item.tmdb_id || item.id;
    const path = item.downloaded_movie_path;
    const href = path && (item.tmdb_id
        ? `/media/${item.tmdb_id}?${new URLSearchParams({type: "movie", download: path})}`
        : `/media/downloaded?${new URLSearchParams({path})}`);
    const card = window.SVMediaCard.render({...item, media_type: mediaType}, {
        contextMenu: false, actions,
        href,
        onRemoved: actions ? () => {
            state.favorites.delete(`${mediaType}:${id}`);
            renderCatalog(getFavoriteItems());
        } : undefined,
    });
    const link = card.matches('a') ? card : card.querySelector('a');
    link.addEventListener('click', () => rememberCatalog(link));
    return card;
}

function escapeHtml(value) {
    return String(value)
        .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

document.addEventListener("DOMContentLoaded", boot);


function resetFilters() {
    state.query = ""; state.genre = ""; state.sortBy = defaultSort();
    elements.search.value = ""; elements.genreFilter.value = ""; elements.sortFilter.value = state.sortBy;
    updateQueryString(); loadCatalog(); elements.search.focus();
}

function rememberCatalog(card) {
    try {
        sessionStorage.setItem("sv_catalog_return", JSON.stringify({
            url: location.pathname + location.search, detail: card.getAttribute("href"),
            focus: card.getAttribute("href"), scroll: scrollY, page: state.page, hasMore: state.hasMore,
            items: [...state.items.values()], time: Date.now(),
        }));
    } catch (_) {}
}

function restoreCatalog() {
    try {
        const saved = JSON.parse(sessionStorage.getItem("sv_catalog_return"));
        if (!saved || saved.url !== location.pathname + location.search || Date.now() - saved.time > 300000) return false;
        state.page = saved.page;
        state.hasMore = saved.hasMore;
        state.controller = new AbortController();
        renderCatalog(saved.items);
        elements.grid.setAttribute("aria-busy", "false");
        requestAnimationFrame(() => {
            const card = [...elements.grid.querySelectorAll("a")].find(a => a.getAttribute("href") === saved.focus);
            (card || elements.grid.querySelector("a") || elements.search)?.focus({ preventScroll: true }); window.scrollTo(0, saved.scroll);
        });
        sessionStorage.removeItem("sv_catalog_return");
        return true;
    } catch (_) { return false; }
}
