from pathlib import Path
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parent
with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    page = browser.new_page(viewport=dict(width=1380, height=955))
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto((root / "report.html").as_uri())
    assert page.locator("#events tr").count() == 72, errors
    assert page.locator("#code option").count() == 101
    assert page.locator("#faults tr").count() == 10
    assert page.locator("#changed tr").count() == 112
    assert page.locator("#crashes tr").count() == 3
    page.screenshot(path=str(root / "preview.png"))
    page.click("#focus")
    assert page.locator("#events tr").count() == 4
    page.select_option("#day", "2026-12-07")
    assert page.locator("#events tr").count() == 7
    page.select_option("#type", "all")
    page.select_option("#code", "all")
    page.click("#peak")
    assert page.locator("#events tr").count() == 67
    page.click("#chart")
    page.click("#all")
    assert page.locator("#events tr").count() == 2097
    page.click("summary")
    assert page.is_visible("#changed")
    for width in (1250, 900, 390):
        page.set_viewport_size(dict(width=width, height=900))
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), width
    assert not errors, errors
    browser.close()
    print("view OK")
