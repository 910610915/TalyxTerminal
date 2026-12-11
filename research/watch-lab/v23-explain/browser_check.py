from playwright.sync_api import sync_playwright
from pathlib import Path

root = Path(__file__).resolve().parent
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_page(viewport={"width": 1360, "height": 980})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto((root / "report.html").as_uri())
    alarm = page.inner_text(".pair article:first-child")
    assert "10:00" in alarm and "10:04" in alarm
    print(alarm, page.inner_text("#story"))
    page.screenshot(path=str(root / "screen.png"))
    for opt in page.locator("#source option").all():
        page.select_option("#source", opt.get_attribute("value"))
        assert alarm == page.inner_text(".pair article:first-child")
    page.click("#cut")
    assert page.inner_text("#info").count("数据源不可用") == 6
    page.click("#reset")
    assert "沪深 300" in page.inner_text("#story")
    page.click('[data-row="mid"]')
    assert "数据源不可用" in page.inner_text("#info")
    page.click("#next")
    page.click("#next")
    assert "13:13" in page.inner_text(
        "#facts"
    ) and "数据源不可用" not in page.inner_text("#info")
    page.select_option("#type", "all")
    page.select_option("#symbol", "sz000425")
    assert "徐工机械" in page.inner_text("#alarm")
    page.select_option("#type", "tip")
    page.select_option("#symbol", "sh600036")
    assert not page.is_visible(".pair")
    page.select_option("#symbol", "sz002261")
    for w in (1360, 880, 390):
        page.set_viewport_size({"width": w, "height": 850})
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), w
    assert not errors, errors
    b.close()
    print("15 scenarios, navigation and layout OK")
