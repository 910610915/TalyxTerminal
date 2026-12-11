from pathlib import Path
from playwright.sync_api import sync_playwright

p = Path(__file__).resolve().parent
errors = []
with sync_playwright() as pw:
    b = pw.chromium.launch(headless=True)
    page = b.new_page(viewport={"width": 1390, "height": 1050})
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto((p / "report.html").as_uri())
    assert "信息佐证" in page.inner_text("#decision")
    for el in page.locator("[data-jump]").all():
        el.click()
        print(
            page.inner_text("#heading"),
            page.inner_text("#decision"),
            page.inner_text("#answer"),
        )
    page.select_option("#stock", "sz000425")
    assert "徐工机械" in page.inner_text("#heading")
    page.select_option("#stock", "sh600036")
    assert not page.is_visible("#detail")
    page.select_option("#sample", "tencent")
    assert "20 条" in page.inner_text("#sub")
    page.select_option("#goal", "follow")
    assert "0.5268" in page.inner_text("#fit")
    page.select_option("#sample", "all")
    page.select_option("#goal", "confirmation")
    page.locator("[data-jump]").first.click()
    page.select_option("#filter", "news")
    page.click("#next")
    page.click("#prev")
    assert "10:30" in page.inner_text("#heading")
    page.locator("[data-jump]").first.click()
    page.screenshot(path=str(p / "screen.png"))
    for w in [1366, 975, 390]:
        page.set_viewport_size({"width": w, "height": 820})
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), w
    assert not errors, errors
    b.close()
    print("UI OK")
