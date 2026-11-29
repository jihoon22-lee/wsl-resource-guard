"""Review scenario checks across desktop and mobile viewports for v0.4.0 Preact UI.

Run: .venv/bin/python tests/browser_review_scenarios.py --browser chromium
"""
import argparse
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from browser_offline import ORIGIN, fixtures, history_fixture, serve


def run(browser_name: str) -> None:
    posts, gets, errors = [], [], []
    overrides = fixtures()
    overrides['/api/history'] = history_fixture(48, 300)

    with sync_playwright() as p:
        browser = getattr(p, browser_name).launch()
        for label, vp in (('desktop', {'width': 1440, 'height': 900}), ('mobile', {'width': 390, 'height': 844})):
            ctx = browser.new_context(viewport=vp)
            page = ctx.new_page()
            page.on('pageerror', lambda e: errors.append(f'{label}: {e}'))
            page.route(ORIGIN + '/**', lambda r: serve(r, posts, gets, overrides))

            for route, selector in (
                ('#overview', '#view-overview .kpi-card'),
                ('#workloads', '#view-workloads'),
                ('#services', '#view-services'),
                ('#storage', '#view-storage'),
                ('#timeline?tab=charts', '#chart-ram svg.ts-chart'),
                ('#timeline?tab=incidents', '#alerts-summary'),
                ('#settings', '#view-settings'),
            ):
                page.goto(ORIGIN + '/' + route)
                expect(page.locator(selector).first).to_be_visible()
                overflow = page.evaluate('() => document.documentElement.scrollWidth - window.innerWidth')
                assert overflow <= 1, f'{label} overflow {overflow}px on {route}'
            ctx.close()
        browser.close()

    assert not errors, errors
    print(f'browser_review_scenarios ({browser_name}): ok')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser', choices=('chromium', 'webkit'), default='chromium')
    run(parser.parse_args().browser)


if __name__ == '__main__':
    main()
