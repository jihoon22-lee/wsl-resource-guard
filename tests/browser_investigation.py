"""Offline desktop and touch drilldown using the built UI, CSP and real SQLite readers."""
import argparse
from pathlib import Path
import tempfile
import time
from urllib.parse import parse_qsl, urlparse

from playwright.sync_api import expect, sync_playwright

from browser_offline import fixtures, ORIGIN, serve, session_row, SESSION_PID
from wsl_resource_guard.investigation import history_detail
from wsl_resource_guard.owner_worker import OwnerData
from wsl_resource_guard.recent import RecentSamples
from wsl_resource_guard.config import Settings
from wsl_resource_guard.storage import OwnerHistoryDB, _open_db


def seed(home):
    path = home / '.local/state/wsl-resource-guard'
    db = OwnerHistoryDB(path)
    base = int(time.time() // 300) * 300 - 4 * 3600
    conn = _open_db(db.path, wal=False)
    try:
        db._ensure_ready(conn)
        with conn:
            for i in range(241):
                if 50 <= i < 76:
                    continue
                ts = base + i * 60
                sessions = [dict(provider='codex', project=f'project-{j}', root_pid=500 + j,
                                 session_id=f'{j:032x}', age_seconds=100 + 60 * i, cpu_percent=2.5,
                                 process_count=8, mcp_count=1, swap_kib=8192, mcp_rss_kib=23456,
                                 rss_kib=(j + 1) * 170000 + i * 100) for j in range(10)]
                if i == 196:
                    sessions[0]['rss_kib'] = 5 * 2**20
                db._insert_resource_row(conn, {
                    'timestamp': ts, 'severity': 'critical', 'cadence': 60,
                    'reasons': ['D: 디스크 여유 5.0%'] + (['OOM kill 1건 발생'] if i == 196 else []),
                    'metrics': {'mem_available_kib': (2 if i == 196 else 8 + (i % 5) / 2) * 2**20,
                                'swap_total_kib': 8 * 2**20, 'swap_free_kib': (i % 3 + 2) * 2**20,
                                'psi_some_avg60': 15 if i == 197 else 2 + i % 7, 'psi_full_avg60': (i % 6) * .4,
                                'oom_kills': int(i >= 196), 'swap_in_mib_per_minute': 0, 'swap_out_mib_per_minute': 3,
                                'host_memory': {'observed_at': ts - 10, 'commit_source': 'performance_info',
                                                'commit_used_bytes': 23 * 2**30, 'commit_limit_bytes': 40 * 2**30,
                                                'commit_peak_bytes': 31 * 2**30, 'available_bytes': 6 * 2**30}},
                    'mcp_count': 1, 'mcp_groups': [{'root_pid': 123, 'session_root_pid': 500, 'root_name': 'demo-mcp',
                                                  'project': 'project-0', 'rss_kib': 23456, 'process_count': 2}],
                    'sessions': sessions,
                })
    finally:
        conn.close()
    recent = RecentSamples()
    settings = Settings(state_dir=str(path), incident_samples_enabled=False)
    now = int(time.time()) - 180 + .375
    for i in range(11):
        recent.observe(settings, {
            'timestamp': now + 15 * i, 'severity': 'normal', 'reasons': [], 'events': [],
            'metrics': {'mem_available_kib': 4 * 2**20, 'psi_some_avg60': 1.5},
            'sessions': [], 'mcp_count': 0, 'mcp_rss_kib': 0, 'mcp_process_count': 0,
        }, [])
    return path, base + 196 * 60


def check(browser, home, path, peak, mobile, screenshots):
    view = 'mobile' if mobile else 'desktop'
    context = browser.new_context(viewport={'width': 390 if mobile else 1440, 'height': 870},
                                  is_mobile=mobile, has_touch=mobile, service_workers='block', locale='ko-KR')
    page = context.new_page()
    page.set_default_timeout(10000)
    errors, gets, posts, queries = [], [], [], []
    page.on('pageerror', lambda err: errors.append(str(err)))
    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
    data = fixtures()
    data['/api/incidents']['incidents'][0].update(opened_at=peak, reason='가용 RAM 2 GiB', key='available_ram:boot')
    mon = data['/api/monitor']
    mon['metrics']['host']['memory'].update(commit_peak_bytes=31 * 2**30, commit_source='performance_info')
    mon['metrics']['host']['processes'][0].update(private_working_set_bytes=6 * 2**30)
    mon['sessions'] += [{**session_row(i), 'project': f'project-{i}', 'rss_kib': i * 85000} for i in range(1, 8)]
    mon['process_trends'] = {
        'observed_at': time.time(), 'residual': [{'name': 'node', 'count': 3, 'idle_seconds': 720}],
        'sessions': {f'{SESSION_PID:032x}': {'first': {'children': 3}, 'last': {'children': 17},
                                             'started': 15, 'exited': 1, 'samples': 40,
                                             'since': time.time() - 1200, 'findings': ['children']}}}
    reader = OwnerData(home)

    def route(request):
        url = urlparse(request.request.url)
        args = dict(parse_qsl(url.query))
        if url.path == '/api/history/detail':
            values = {k: float(v) for k, v in args.items()}
            queries.append(values)
            return request.fulfill(json=history_detail(path, values))
        if url.path == '/api/history':
            return request.fulfill(json=reader.history(args['range']))
        if url.path == '/api/attribution':
            return request.fulfill(json=reader.attribution(args['range']))
        return serve(request, posts, gets, data)

    def inspect(label):
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'), label
        assert not errors, errors
        if screenshots:
            page.screenshot(path=str(screenshots / f'{view}-{label}.png'))

    page.route(ORIGIN + '/**', route)
    page.goto(ORIGIN + '/#timeline?tab=charts')
    page.get_by_role('button', name='24시간', exact=True).click()
    chart = page.locator('#chart-ram svg')
    expect(chart.locator('.chart-band').first).to_be_attached()
    assert (chart.locator('.chart-line').first.get_attribute('d') or '').count('M') >= 2
    expect(page.locator('#chart-attribution .chart-line')).to_have_count(8)
    expect(page.locator('#history-heatmap')).to_be_visible()
    heatmap = page.locator('#history-heatmap')
    expect(heatmap.locator('table button:enabled').first).to_be_enabled()
    assert heatmap.evaluate("""e => {
        const rect = e.getBoundingClientRect();
        return [...e.querySelectorAll('table button')].every(b => {
            const hour = b.getBoundingClientRect();
            return hour.left >= rect.left && hour.right <= rect.right;
        });
    }"""), 'hours must fit without scrolling sideways'
    heatmap.get_by_role('button', name='경보 발생', exact=True).click()
    expect(heatmap.locator('button[title$="· 1건"]').first).to_be_enabled()
    heatmap.get_by_role('button', name='메모리 압력', exact=True).click()
    expect(page.locator('.event-chip', has_text='OOM')).to_have_count(1)
    if not mobile:
        chart.hover()
        assert not queries, 'pointer hover made a request'
        page.mouse.move(0, 0)
    inspect('timeline')
    inspector = page.locator('#history-inspector')
    chip = page.locator('.event-chip', has_text='OOM')
    chip.tap() if mobile else chip.click()
    expect(inspector).to_contain_text('project-0')
    assert queries[-1]['at'] == peak
    expect(inspector.locator('tbody tr').first).to_contain_text('5.00 GiB')
    expect(inspector).to_contain_text('31.0 GiB')
    expect(inspector).to_contain_text('+100 KiB')
    expect(page.locator('#chart-ram .chart-readout')).to_contain_text('구간 최저 2.00 GiB')
    expect(page.locator('#chart-psi .chart-readout')).to_contain_text('구간 최고 15.0%')
    expect(page.locator('#chart-psi')).to_contain_text('some 주의')
    expect(page.locator('#chart-psi')).to_contain_text('full 위험')
    expect(inspector.locator('.detail-stats')).to_contain_text('2.0% / 1.6%')
    expect(inspector.locator('a[href*="target"]')).to_have_count(0)
    inspect('moment')
    if mobile:
        assert chart.bounding_box()['y'] < inspector.bounding_box()['y'], 'selected chart hidden by panel'
        leader = inspector.locator('.leading-session')
        for value in ('project-0', '5.00 GiB', '+4.82 GiB'):
            expect(leader).to_contain_text(value)
        expect(leader).to_be_in_viewport(ratio=1)
        # A phone with browser chrome has considerably less room than the
        # default emulated screen. The active chart and top user must coexist.
        for width, height in ((360, 640), (390, 664)):
            page.set_viewport_size({'width': width, 'height': height})
            for theme in ('light', 'dark', 'warm'):
                page.evaluate('t => document.documentElement.dataset.theme = t', theme)
                chart.evaluate("""el => new Promise(done => requestAnimationFrame(() => {
                    el.closest('.chart-card').scrollIntoView({block: 'start'});
                    requestAnimationFrame(() => requestAnimationFrame(() => done(true)));
                }))""")
                expect(leader).to_be_in_viewport(ratio=1)
                assert inspector.locator('.inspector-content').evaluate('el => el.scrollTop === 0')
                assert leader.evaluate('el => el.getBoundingClientRect().bottom <= el.closest("aside").getBoundingClientRect().bottom')
                rect = chart.bounding_box()
                assert rect['y'] + rect['height'] <= inspector.bounding_box()['y'] + 1, (width, height, rect)
                inspect(f'{width}-{theme}')
        page.evaluate("document.documentElement.dataset.theme = 'light'")
        page.set_viewport_size({'width': 390, 'height': 870})
    inspector.get_by_role('button', name='MCP', exact=True).click()
    expect(inspector).to_contain_text('demo-mcp')
    inspector.get_by_role('button', name='프로젝트', exact=True).click()
    expect(inspector).to_contain_text('project-9')
    if mobile:
        inspector.get_by_role('button', name='뒤 표본 →').tap()
    else:
        page.keyboard.press('ArrowRight')
    expect(inspector.locator('.detail-stats')).to_be_visible()
    page.wait_for_function("document.querySelector('#history-inspector .detail-stats')?.textContent.includes('15.0%')")
    assert queries[-1]['at'] == peak + 60
    if mobile:
        expect(leader).to_contain_text('project-9')
    inspector.get_by_role('button', name='실시간 복귀').click()
    expect(inspector).to_have_count(0)
    # The event in the PSI chart precedes that bucket's PSI maximum.
    marker = page.locator(f'#chart-psi [data-event-at="{peak}"] circle').last
    marker.tap() if mobile else marker.click()
    expect(inspector.locator('.detail-stats')).to_be_visible()
    assert queries[-1]['at'] == peak, 'event was mistaken for the closest line'
    inspector.get_by_role('button', name='실시간 복귀').click()
    expect(inspector).to_have_count(0)
    # Pick the lowest rendered RAM coordinate, independent of plot dimensions.
    chart.scroll_into_view_if_needed()
    point = chart.locator('.chart-line').first.evaluate(r"""line => {
        const pts = Array.from(line.getAttribute('d').matchAll(/[ML]([.\d]+) ([.\d]+)/g));
        const [,x,y] = pts.sort((a,b) => Number(b[2])-Number(a[2]))[0];
        const pos = new DOMPoint(Number(x), Number(y)).matrixTransform(line.getScreenCTM());
        return [pos.x, pos.y];
    }""")
    if mobile:
        page.touchscreen.tap(*point)
    else:
        page.mouse.click(*point)
    expect(inspector.locator('.detail-stats')).to_be_visible()
    assert queries[-1]['at'] == peak, 'RAM low point must select the actual sample'
    expect(inspector.locator('tbody tr').first).to_contain_text('project-0')
    inspector.get_by_role('button', name='실시간 복귀').click()
    expect(inspector).to_have_count(0)
    if mobile:
        chart.tap()
    else:
        chart.click()
    expect(inspector.locator('.detail-stats')).to_be_visible()
    inspector.get_by_role('button', name='실시간 복귀').click()
    if mobile:
        page.get_by_role('button', name='구간 분석').tap()
    else:
        bounds = chart.bounding_box()
        x, y = bounds['x'], bounds['y'] + bounds['height'] / 2
        page.mouse.move(x + bounds['width'] * .4, y)
        page.mouse.down()
        page.mouse.move(x + bounds['width'] * .86, y, steps=4)
        page.mouse.up()
    expect(inspector).to_contain_text('평균 RSS')
    inspect('range')
    inspector.get_by_role('button', name='선택 구간 확대').click()
    expect(page.get_by_role('button', name='확대 초기화')).to_be_visible()
    inspector.get_by_role('button', name='project-0 최고 RSS 5.00 GiB 시점 보기').click()
    expect(inspector.locator('.detail-stats')).to_be_visible()
    assert queries[-1]['at'] == peak
    expect(inspector.locator('tbody tr').first).to_contain_text('5.00 GiB')
    page.keyboard.press('Escape')
    expect(inspector).to_have_count(0)
    expect(page.get_by_role('button', name='확대 초기화')).to_be_visible()
    page.get_by_role('button', name='10분', exact=True).click()
    expect(chart.locator('.chart-band')).to_have_count(0)
    chart.tap() if mobile else chart.click()
    expect(inspector.locator('.detail-stats')).to_be_visible()
    expect(page.locator('#chart-ram .chart-readout')).not_to_contain_text('구간 최저')
    if mobile:
        expect(inspector.locator('.leading-session')).to_contain_text('기록된 세션 없음')
    inspector.get_by_role('button', name='실시간 복귀').click()
    page.goto(ORIGIN + '/#incident?id=' + 'a' * 32)
    page.get_by_role('link', name='당시 자원 보기 →').click()
    expect(inspector).to_contain_text('project-0')
    page.goto(ORIGIN + '/#workloads')
    expect(page.locator('.distribution svg')).to_be_visible()
    page.locator('.process-trends summary').click()
    expect(page.locator('.process-trends')).to_contain_text('하위 프로세스 지속 증가')
    inspect('workloads')
    search = page.get_by_label('워크로드 검색')
    search.fill('project-3')
    expect(page.locator('#sessions-table tbody tr:visible')).to_have_count(1)
    expect(page.locator('#sessions-table tbody tr:visible')).to_contain_text('project-3')
    search.fill('')
    first = page.locator('#sessions-table tbody tr').first
    first.locator('.watch-toggle').click()
    if not mobile:
        first.hover()
        mon['sessions'][0]['rss_kib'] *= 2
        mon['sessions'].reverse()
        page.keyboard.press('r')
        expect(first).to_contain_text('2.00 GiB')
        expect(first).to_contain_text(str(SESSION_PID))
        page.mouse.move(0, 0)
        expect(first).not_to_contain_text(str(SESSION_PID))
    page.get_by_role('tab', name='프로젝트별', exact=False).click()
    page.locator('#view-workloads .watch-toggle').first.click()
    page.goto(ORIGIN + '/#services')
    page.locator('#view-services .watch-toggle').first.click()
    page.goto(ORIGIN + '/#overview')
    page.reload()
    expect(page.locator('#watch-list article')).to_have_count(3)
    expect(page.locator('#overview-host')).to_contain_text('부팅 후 최고')
    expect(page.locator('.host-detail-grid')).to_contain_text('6.00 GiB / 9.00 GiB')
    inspect('overview')
    assert not posts and not errors, (posts, errors)
    context.close()
    print(view, 'history and workload checks passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser', choices=('chromium', 'webkit'), default='chromium')
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        root = Path(directory)
        state, stamp = seed(root)
        browser = getattr(playwright, args.browser).launch()
        try:
            for narrow in (False, True):
                check(browser, root, state, stamp, narrow, args.screenshots)
        finally:
            browser.close()
