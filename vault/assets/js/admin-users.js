(() => {
    const panel = document.getElementById("user-manager-section");
    if (!panel) return;
    const search = panel.querySelector("#um-search");
    const status = panel.querySelector("#um-status");
    const empty = panel.querySelector("#um-empty");
    const accounts = [...panel.querySelectorAll("[data-username]")];

    function filterAccounts() {
        const query = search.value.trim().toLowerCase();
        let visibleAccounts = 0;
        for (const account of accounts) {
            account.hidden = !account.dataset.username.toLowerCase().includes(query)
                || (status.value !== "all" && status.value !== account.dataset.status);
            if (!account.hidden) visibleAccounts++;
        }
        empty.hidden = visibleAccounts > 0;
    }
    search.addEventListener("input", filterAccounts);
    status.addEventListener("change", filterAccounts);
    filterAccounts();
})();
