(() => {
    const spanish = document.documentElement.lang === "es";
    const t = (english, es) => spanish ? es : english;
    const byId = id => document.getElementById(id);
    const grid = byId("anime-grid");
    const modal = byId("anime-modal");
    const close = byId("anime-close");
    const title = byId("anime-title");
    const meta = byId("anime-meta");
    const artwork = byId("anime-media-box");
    const description = byId("anime-description");
    const sources = byId("anime-sources");
    const status = byId("anime-status");
    const search = byId("anime-search");
    const retry = byId("anime-retry");
    const season = byId("anime-season");
    const top = byId("anime-top");
    let catalogRequest, detailRequest, returnFocus;
    let view = "season";

    function safeUrl(value) {
        try {
            const url = new URL(value);
            if (url.protocol === "https:" && !url.username && !url.password) return url;
        } catch (_) {}
        return null;
    }

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function poster(item, lazy) {
        const placeholder = element("span", t("No artwork", "Sin carátula"), "anime-card__placeholder");
        const url = safeUrl(item.poster_url);
        if (!url) return placeholder;
        const image = element("img");
        image.alt = "";
        image.src = url.href;
        image.decoding = "async";
        image.width = 300;
        image.height = 450;
        if (lazy) image.loading = "lazy";
        image.addEventListener("error", () => image.replaceWith(placeholder), {once: true});
        return image;
    }

    function facts(item) {
        return [item.year, item.episodes ? `${item.episodes} ${t("eps.", "ep.")}` : null,
            item.score ? `${item.score}/10` : null].filter(Boolean).join(" · ");
    }

    async function fetchJson(url, signal) {
        const response = await fetch(url, {signal});
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
    }

    function card(item, provider) {
        const button = element("button", null, "catalog-card anime-card");
        button.type = "button";
        const name = item.title || "Anime";
        const frame = element("span", null, "anime-card__art");
        frame.append(poster(item, true));
        button.append(frame, element("span", name, "catalog-card__title"),
            element("span", facts(item), "catalog-card__meta"));
        button.addEventListener("click", () => void showDetails(item, provider, button));
        const entry = element("article", null, "anime-card-item");
        entry.append(button);
        const link = externalLink(t("Watch on Enma", "Ver en Enma"), item.enma_url);
        if (link) {
            link.setAttribute("aria-label", `${t("Watch on Enma", "Ver en Enma")} · ${name}`);
            entry.append(link);
        }
        return entry;
    }

    async function loadCatalog(next) {
        view = next;
        catalogRequest?.abort();
        const request = catalogRequest = new AbortController();
        const params = new URLSearchParams({view});
        if (view === "search") params.set("q", search.value.trim());
        else search.value = "";
        top.setAttribute("aria-pressed", String(view === "top"));
        season.setAttribute("aria-pressed", String(view === "season"));
        grid.setAttribute("aria-busy", "true");
        retry.hidden = true;
        status.textContent = t("Loading anime…", "Cargando anime…");
        grid.replaceChildren();
        try {
            const data = await fetchJson(`/anime/api/catalog?${params}`, request.signal);
            if (request.signal.aborted) return;
            const provider = data.source === "Jikan" ? "jikan" : "anilist";
            grid.replaceChildren(...data.items.map(item => card(item, provider)));
            status.textContent = data.items.length
                ? `${data.items.length} ${t("titles", "títulos")} · ${data.source}`
                : t("No titles found.", "No se encontraron títulos.");
        } catch (_) {
            if (request.signal.aborted) return;
            retry.hidden = false;
            status.textContent = t("The catalog is temporarily unavailable.", "El catálogo no está disponible temporalmente.");
        } finally {
            if (catalogRequest === request) grid.setAttribute("aria-busy", "false");
        }
    }

    function externalLink(name, destination) {
        const url = safeUrl(destination);
        if (!url || !name) return null;
        const link = element("a", name, "button button--compact button--ghost");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        return link;
    }

    function addLink(name, destination) {
        const link = externalLink(name, destination);
        if (link) sources.append(link);
    }

    async function showDetails(item, provider, trigger) {
        detailRequest?.abort();
        const request = detailRequest = new AbortController();
        returnFocus = trigger;
        title.textContent = item.title || "Anime";
        meta.textContent = facts(item);
        artwork.replaceChildren(poster(item));
        sources.replaceChildren();
        const enmaLabel = t("Watch on Enma", "Ver en Enma");
        const enmaLink = externalLink(enmaLabel, item.enma_url);
        if (enmaLink) sources.append(enmaLink);
        description.textContent = t("Loading details…", "Cargando ficha…");
        if (!modal.open) modal.showModal();
        try {
            const result = await fetchJson(`/anime/api/catalog/${provider}/${encodeURIComponent(item.id)}`, request.signal);
            if (request.signal.aborted || !modal.open) return;
            if (!enmaLink) addLink(enmaLabel, result.enma_url);
            description.textContent = result.synopsis || t("No synopsis available.", "Sin sinopsis disponible.");
            meta.textContent = [facts(result), ...(result.genres || []).slice(0, 3)].filter(Boolean).join(" · ");
            const trailer = safeUrl(result.trailer_url);
            if (trailer && ["www.youtube.com", "youtube.com", "youtu.be"].includes(trailer.hostname)) {
                addLink(t("Watch trailer", "Ver tráiler"), trailer.href);
            }
            for (const destination of (result.streaming || []).slice(0, 12)) {
                if (destination) addLink(destination.name, destination.url);
            }
            addLink(provider === "anilist" ? "AniList" : "MyAnimeList", result.url);
        } catch (_) {
            if (request.signal.aborted) return;
            description.textContent = t("The details could not be loaded.", "No se pudo cargar la ficha.");
            const retryDetails = element("button", t("Try again", "Reintentar"), "button button--compact");
            retryDetails.type = "button";
            retryDetails.addEventListener("click", () => void showDetails(item, provider, trigger));
            sources.append(retryDetails);
        }
    }

    byId("anime-search-form").addEventListener("submit", event => {
        event.preventDefault();
        void loadCatalog(search.value.trim() ? "search" : "season");
    });
    top.addEventListener("click", () => void loadCatalog("top"));
    season.addEventListener("click", () => void loadCatalog("season"));
    retry.addEventListener("click", () => void loadCatalog(view));
    close.addEventListener("click", () => modal.close());
    modal.addEventListener("click", event => { if (event.target === modal) modal.close(); });
    modal.addEventListener("close", () => {
        detailRequest?.abort();
        if (returnFocus?.isConnected) returnFocus.focus();
    });
    window.addEventListener("pagehide", () => {
        catalogRequest?.abort();
        if (modal.open) modal.close();
    });
    window.addEventListener("pageshow", event => { if (event.persisted && !grid.children.length) void loadCatalog(view); });
    void loadCatalog("season");
})();
