from playwright.sync_api import expect


def test_anime_browses_searches_and_opens_details_inside_streamvault(baseline_page):
    driver = baseline_page
    driver.login()
    page = driver.page
    page.route("**/anime", lambda route: route.continue_())
    enma_url = "https://www.enma.lol/frieren-beyond-journeys-end-154587"
    item = {"id": 154587, "title": "Frieren", "year": 2023, "enma_url": enma_url}
    driver.payloads["/anime/api/catalog"] = (200, {"source": "AniList", "items": [item]})
    driver.payloads["/anime/api/catalog/anilist/154587"] = (200, {
        **item, "synopsis": "A journey after the quest.", "streaming": [
            {"name": "Crunchyroll", "url": "https://www.crunchyroll.com/series/fixture"},
            {"name": "Invalid link", "url": "javascript:alert(1)"},
        ],
    })
    page.goto(driver.base_url + "/anime")
    expect(page.get_by_role("link", name="Open Enma")).to_have_attribute("href", "https://www.enma.lol/")
    expect(page.get_by_role("button", name="Frieren")).to_be_visible()
    expect(page.locator("#anime-grid a")).to_have_attribute("href", enma_url)
    page.get_by_role("searchbox", name="Search anime").fill("Frieren")
    page.get_by_role("searchbox", name="Search anime").press("Enter")
    expect(page.get_by_role("button", name="Frieren")).to_be_visible()
    assert any(query == "view=search&q=Frieren" for _, path, query in driver.requests if path == "/anime/api/catalog")
    trigger = page.get_by_role("button", name="Frieren")
    trigger.click()
    dialog = page.get_by_role("dialog", name="Frieren")
    expect(dialog).to_contain_text("A journey after the quest.")
    expect(dialog.get_by_role("link", name="Watch on Enma")).to_have_attribute("href", enma_url)
    expect(dialog.get_by_role("link", name="Crunchyroll")).to_be_visible()
    expect(dialog.locator("iframe")).to_have_count(0)
    expect(dialog.get_by_role("link", name="Invalid link")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_focused()
