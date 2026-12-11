from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as pw:
    b=pw.chromium.launch(headless=True)
    p=b.new_page(viewport={'width':1360,'height':900})
    errors=[]
    p.on('pageerror',lambda e:errors.append(str(e)))
    p.goto(Path('report.html').resolve().as_uri())
    print(p.locator('#reason').inner_text())
    assert p.locator('#chart g').count()==18
    p.locator('#chart g').first.click()
    assert '09:37' in p.locator('#reason').inner_text()
    for k in ['v1','initial','important','v2']:
        p.locator('[data-mode='+k+']').click()
        print(k,p.locator('#rail button').count())
    p.select_option('#stock','sz300308')
    p.select_option('#date','2026-12-07')
    assert '中际旭创' in p.locator('#mini').inner_text()
    p.set_viewport_size({'width':850,'height':800})
    assert p.evaluate('document.documentElement.scrollWidth<=innerWidth')
    print('Errors',errors)
    assert not errors
    b.close()
