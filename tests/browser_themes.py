"""Theme contrast & switching checks (light, dark, warm) for v0.4.0 Preact UI."""
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from browser_offline import ORIGIN, serve


def main() -> None:
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={'width': 1280, 'height': 800})
        page = ctx.new_page()
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route(ORIGIN + '/**', lambda r: serve(r, [], [], {}))
        page.goto(ORIGIN + '/#settings')
        expect(page.locator('#view-settings')).to_be_visible()
        page.get_by_role('tab', name='시스템 진단').click()
        for label, expected in (('라이트', 'light'), ('다크', 'dark'), ('웜', 'warm')):
            page.get_by_role('button', name=label, exact=True).click()
            actual = page.evaluate('() => document.documentElement.dataset.theme')
            assert actual == expected, (label, actual)
        browser.close()
    assert not errors, errors
    print('browser_themes: light, dark, warm verified')


if __name__ == '__main__':
    main()
