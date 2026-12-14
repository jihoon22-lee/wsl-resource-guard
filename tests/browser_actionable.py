"""Actionable alert & target investigation browser checks for v0.4.0 Preact UI.

Run: .venv/bin/python tests/browser_actionable.py --browser chromium
"""
import argparse
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from browser_offline import ORIGIN, SESSION_PID, fixtures, serve, session_row, target_fixture


def run(browser_name: str) -> None:
    posts, gets, errors = [], [], []
    overrides = fixtures()
    inc_id = 'b' * 32
    now = time.time()
    overrides['/api/incidents'] = {
        'version': 1, 'updated_at': now, 'stale': False,
        'incidents': [{
            'id': inc_id, 'key': 'warning.session.1234567', 'state': 'active', 'severity': 'warning',
            'reason': '세션 RSS 6.5 GiB가 경고 임계값을 초과했습니다',
            'opened_at': now - 300, 'observed_at': now, 'revision': 1,
            'targets': [{'id': f'{SESSION_PID:032x}', 'name': 'claude', 'root_pid': SESSION_PID, 'rss_kib': 6 * 1024 * 1024}],
            'delivery': {
                'revision': 1, 'state': 'active', 'alerted_at': now - 290,
                'destinations': {'gmail:1': {'channel': 'gmail', 'label': 'Gmail', 'status': 'accepted', 'detail': '접수됨'}},
            },
        }],
        'reasons_7d': [{'label': '세션 RSS', 'episodes': 1, 'total_seconds': 300}],
    }

    with sync_playwright() as p:
        browser = getattr(p, browser_name).launch()
        context = browser.new_context(viewport={'width': 1280, 'height': 900})
        page = context.new_page()
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route(ORIGIN + '/**', lambda r: serve(r, posts, gets, overrides))

        # Incident deep link -> real delivery destination + 4h defer + target link
        page.goto(ORIGIN + f'/#incident?id={inc_id}')
        expect(page.locator('#incident-detail')).to_contain_text('세션 RSS 6.5 GiB')
        expect(page.locator('#incident-detail')).to_contain_text('Gmail')
        expect(page.locator('#incident-detail')).to_contain_text('accepted')
        page.get_by_role('button', name='4시간 유예').click()
        assert posts[-1] == (f'/api/incidents/{inc_id}/decision', {'choice': 'defer', 'minutes': 240}), posts

        # Navigate to target -> preview -> SIGTERM -> SIGKILL
        page.get_by_role('link', name='대상 조사').click()
        expect(page.locator('#target-detail')).to_contain_text(f'PID {SESSION_PID}')
        page.locator('#preview-termination').click()
        expect(page.locator('#execute-termination')).to_be_disabled()
        page.locator('#understand-impact').check()
        page.locator('#execute-termination').click()
        expect(page.locator('#operation-detail')).to_contain_text('아직 실행 중인 대상')
        page.locator('#confirm-sigkill').check()
        page.locator('#escalate-sigkill').click()
        expect(page.locator('#operation-detail')).to_contain_text('강제 종료(SIGKILL) 완료')

        browser.close()

    assert not errors, errors
    print(f'browser_actionable ({browser_name}): ok')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser', choices=('chromium', 'webkit'), default='chromium')
    run(parser.parse_args().browser)


if __name__ == '__main__':
    main()
