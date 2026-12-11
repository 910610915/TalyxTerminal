from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as pw:
    b=pw.chromium.launch(headless=True)
    p=b.new_page(viewport={'width':1360,'height':940})
    errors=[]
    p.on('pageerror',lambda e:errors.append(str(e)))
    p.goto(Path('report.html').resolve().as_uri())
    p.set_default_timeout(3500)
    print(p.locator('#counts').inner_text(),p.locator('#reason').inner_text(),p.locator('#description').inner_text())
    assert '1688' in p.locator('#metrics').inner_text()
    for mode in ('v21','fast','push'):
        p.locator('[data-mode='+mode+']').click()
        print(mode,p.locator('#counts').inner_text())
    p.locator('#example').click()
    assert '13:13' in p.locator('#reason').inner_text()
    p.locator('#cursor').fill('132')
    assert '13:14' not in p.locator('#feed').inner_text()
    p.locator('#next').click()
    assert '方向确认' in p.locator('#feed').inner_text()
    p.locator('#prev').click()
    p.locator('#end').click()
    p.locator('#counter').click()
    assert '10:33' in p.locator('#reason').inner_text()
    p.locator('#chart g').first.click()
    p.locator('#feed button').last.click()
    p.select_option('#sample','extra')
    assert '597' in p.locator('#metrics').inner_text()
    p.select_option('#stock','sz000425')
    p.select_option('#src','tx')
    p.select_option('#date','2026-12-07')
    assert p.locator('#src').input_value()=='sina'
    p.locator('#play').click()
    p.wait_for_timeout(650)
    p.locator('#play').click()
    assert 0<int(p.locator('#cursor').input_value())<6
    p.set_viewport_size({'width':820,'height':800})
    assert p.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert not errors,errors
    print('Interactive checks OK')
    b.close()
