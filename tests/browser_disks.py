"""Storage & disk threshold rendering checks for v0.4.0 Preact UI."""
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
        page.goto(ORIGIN + '/#storage')
        expect(page.locator('#view-storage')).to_contain_text('C:')
        expect(page.locator('#view-storage')).to_contain_text('9시간')
        expect(page.locator('#view-storage')).to_contain_text('Docker 디스크 사용량')
        browser.close()
    assert not errors, errors
    print('browser_disks: storage view verified')


if __name__ == '__main__':
    main()
