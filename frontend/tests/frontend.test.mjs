import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..', '..');

// Provide minimal browser globals before importing router.ts (which reads window.location.hash at module eval).
globalThis.window = {
  location: { hash: '' },
  history: { replaceState() {} },
  addEventListener() {},
  removeEventListener() {},
};

const fmt = await import('../src/format.ts');
const router = await import('../src/router.ts');

// --- Format helper unit tests ---

test('fmtGiBFromBytes handles valid, zero, null, and non-finite inputs', () => {
  assert.equal(fmt.fmtGiBFromBytes(null), '—');
  assert.equal(fmt.fmtGiBFromBytes(undefined), '—');
  assert.equal(fmt.fmtGiBFromBytes(Number.NaN), '—');
  assert.equal(fmt.fmtGiBFromBytes(Number.POSITIVE_INFINITY), '—');
  assert.equal(fmt.fmtGiBFromBytes(0, 1), '0.0 GiB');
  assert.equal(fmt.fmtGiBFromBytes(2 * 1024 ** 3, 2), '2.00 GiB');
});

test('fmtGiBFromKiB converts KiB to GiB accurately', () => {
  assert.equal(fmt.fmtGiBFromKiB(null), '—');
  assert.equal(fmt.fmtGiBFromKiB(1024 * 1024, 1), '1.0 GiB');
  assert.equal(fmt.fmtGiBFromKiB(512 * 1024, 2), '0.50 GiB');
});

test('fmtMiB formats MiB and GiB thresholds cleanly', () => {
  assert.equal(fmt.fmtMiB(null), '—');
  assert.equal(fmt.fmtMiB(512), '512 MiB');
  assert.equal(fmt.fmtMiB(2048), '2.0 GiB');
});

test('fmtPercent and fmtPid format edge cases safely', () => {
  assert.equal(fmt.fmtPercent(null), '—');
  assert.equal(fmt.fmtPercent(42.34, 1), '42.3%');
  assert.equal(fmt.fmtPid(null), '—');
  assert.equal(fmt.fmtPid(12345), '12345');
});

test('fmtDuration formats seconds, minutes, hours, and days', () => {
  assert.equal(fmt.fmtDuration(null), '—');
  assert.equal(fmt.fmtDuration(45), '45초');
  assert.equal(fmt.fmtDuration(125), '2분');
  assert.equal(fmt.fmtDuration(3720), '1시간 2분');
  assert.equal(fmt.fmtDuration(90000), '1일 1시간');
});

test('severityLabel, serviceStateInfo, and channelStatusLabel map all known states', () => {
  assert.equal(fmt.severityLabel('normal'), '정상');
  assert.equal(fmt.severityLabel('warning'), '주의');
  assert.equal(fmt.severityLabel('critical'), '위험');
  assert.equal(fmt.severityLabel('unknown'), '미확인');
  assert.equal(fmt.serviceStateInfo('active').tone, 'ok');
  assert.equal(fmt.serviceStateInfo('degraded').tone, 'warn');
  assert.equal(fmt.serviceStateInfo('failed').tone, 'crit');
  assert.equal(fmt.serviceStateInfo('missing').tone, 'warn');
  assert.equal(fmt.channelStatusLabel('configured').tone, 'ok');
  assert.equal(fmt.channelStatusLabel('disabled').tone, 'muted');
  assert.equal(fmt.channelStatusLabel('unsubscribed').tone, 'muted');
});

// --- Router unit tests ---

test('parseHash routes all 6 primary domains and 3 sub-routes', () => {
  assert.deepEqual(router.parseHash('').route, { name: 'overview', params: {} });
  for (const name of ['overview', 'workloads', 'services', 'storage', 'timeline', 'settings']) {
    const parsed = router.parseHash(`#${name}`);
    assert.equal(parsed.route.name, name);
    assert.equal(parsed.redirectedHash, undefined);
  }
  const inc = router.parseHash('#incident?id=0123456789abcdef0123456789abcdef&quick=defer60');
  assert.equal(inc.route.name, 'incident');
  assert.equal(inc.route.params.id, '0123456789abcdef0123456789abcdef');
  assert.equal(inc.route.params.quick, 'defer60');
});

test('parseHash redirects all 7 legacy v0.3 hashes cleanly', () => {
  const cases = [
    ['#top', 'workloads', 'projects'],
    ['#sessions', 'workloads', 'sessions'],
    ['#mcp', 'workloads', 'mcp'],
    ['#disks', 'storage', undefined],
    ['#history', 'timeline', 'charts'],
    ['#alerts', 'timeline', 'incidents'],
    ['#audit', 'timeline', 'audit'],
  ];
  for (const [raw, wantName, wantTab] of cases) {
    const { route, redirectedHash } = router.parseHash(raw);
    assert.equal(route.name, wantName);
    assert.equal(route.params.tab, wantTab);
    assert.ok(redirectedHash && redirectedHash.startsWith(`#${wantName}`));
  }
  const unknown = router.parseHash('#does-not-exist');
  assert.equal(unknown.route.name, 'overview');
  assert.equal(unknown.redirectedHash, '#overview');
});

// --- Live Python backend -> Frontend contract verification ---

function runPythonJson(code) {
  const py = path.join(repoRoot, '.venv', 'bin', 'python');
  const pythonBin = execFileSync('sh', ['-c', `test -x "${py}" && echo "${py}" || command -v python3`], {
    encoding: 'utf8',
  }).trim();
  const out = execFileSync(pythonBin, ['-c', code], { cwd: repoRoot, encoding: 'utf8' });
  return JSON.parse(out);
}

test('contract: backend HISTORY_RANGES covers every frontend Timeline range button', () => {
  const backendRanges = runPythonJson(
    'import json; from wsl_resource_guard.history import HISTORY_RANGES; print(json.dumps(sorted(HISTORY_RANGES.keys())))'
  );
  for (const uiRange of ['10m', '1h', '3h', '12h', '24h', '7d', '14d']) {
    assert.ok(backendRanges.includes(uiRange), `Backend HISTORY_RANGES missing UI range: ${uiRange}`);
  }
});

test('contract: backend incidents_reason_summary_7d emits numeric episodes field (never NaN)', () => {
  const summary = runPythonJson(`
import json
from wsl_resource_guard.incidents import incidents_reason_summary_7d
now = 1700001000.0
rows = [
    {'opened_at': now - 600, 'resolved_at': now - 300, 'state': 'resolved', 'reason': '가용 RAM 3.2 GiB'},
    {'opened_at': now - 120, 'state': 'active', 'reason': '가용 RAM 3.1 GiB'},
]
print(json.dumps(incidents_reason_summary_7d(rows, now=now)))
`);
  assert.equal(summary.length, 1);
  const count = summary[0].episodes ?? summary[0].count ?? 0;
  assert.equal(count, 2);
  assert.ok(Number.isFinite(count) && count > 0);
});

test('contract: backend incident delivery envelope contains destinations map', () => {
  const payload = runPythonJson(`
import json, tempfile
from pathlib import Path
from wsl_resource_guard.config import Settings
from wsl_resource_guard.delivery import Delivery
from wsl_resource_guard.notifications import NotificationResult
from wsl_resource_guard.owner_worker import OwnerData, dispatch
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    state = root / '.local/state/wsl-resource-guard'
    cfg = root / '.config/wsl-resource-guard'
    shared = root / 'shared'
    state.mkdir(parents=True); cfg.mkdir(parents=True); shared.mkdir(parents=True)
    now = 1700001000.0
    inc_id = 'a' * 32
    (state / 'incidents.json').write_text(json.dumps({
        'version': 1, 'updated_at': now,
        'incidents': [{'id': inc_id, 'key': 'available_ram:b1', 'state': 'active', 'severity': 'warning',
                       'revision': 1, 'opened_at': now - 10, 'observed_at': now, 'reason': 'RAM low',
                       'transitions': [], 'targets': []}]
    }))
    s = Settings(state_dir=str(state), secrets_path=cfg / 'secrets.json',
                 windows_toast_enabled=True, gmail_enabled=False, discord_enabled=False,
                 webhook_enabled=False, push_enabled=False)
    d = Delivery(s, shared, clock=lambda: now)
    d.tick(send=lambda dest, row, n, o: NotificationResult(dest['channel'], True, 'ok'))
    res = dispatch('incidents', {'id': inc_id}, reader=OwnerData(root))
    print(json.dumps(res['incidents'][0]))
`);
  assert.ok(payload.delivery && typeof payload.delivery === 'object');
  assert.ok(payload.delivery.destinations && typeof payload.delivery.destinations === 'object');
  const entries = Object.entries(payload.delivery.destinations);
  assert.equal(entries.length, 1);
  assert.equal(entries[0][1].channel, 'windows_toast');
  assert.equal(entries[0][1].status, 'accepted');
});

test('contract: backend disk_insights keys match frontend StorageView expectations', () => {
  const insight = runPythonJson(`
import json
from wsl_resource_guard.disks import disk_insights
disks = [
    {'id': 'C:', 'kind': 'windows', 'status': 'ok', 'total_bytes': 200*2**30, 'used_bytes': 150*2**30, 'available_bytes': 50*2**30},
    {'id': 'WSL', 'kind': 'wsl', 'status': 'ok', 'total_bytes': 100*2**30, 'used_bytes': 20*2**30, 'available_bytes': 80*2**30,
     'vhd': {'file_bytes': 60*2**30, 'host_drive': 'C:', 'status': 'ok'}},
]
hist = [
    {'date': '2026-12-10', 'disks': [{'id': 'C:', 'available_bytes': 70*2**30}]},
    {'date': '2026-12-11', 'disks': [{'id': 'C:', 'available_bytes': 60*2**30}]},
    {'date': '2026-12-12', 'disks': [{'id': 'C:', 'available_bytes': 50*2**30}]},
]
print(json.dumps(disk_insights(disks, hist, 15, 10)))
`);
  assert.equal(typeof insight['C:'].daily_delta_gib, 'number');
  assert.equal(typeof insight['C:'].days_to_critical, 'number');
  assert.equal(typeof insight['WSL'].vhd_reclaim_gib, 'number');
  assert.ok(insight['WSL'].vhd_reclaim_gib > 30);
});

test('contract: backend support_bundle schema is valid and redacted', () => {
  const bundle = runPythonJson(
    'import json; from wsl_resource_guard.support_bundle import build_support_bundle; print(json.dumps(build_support_bundle()))'
  );
  assert.equal(bundle.schema, 1);
  assert.equal(bundle.redacted, true);
  assert.ok(typeof bundle.version === 'string' && bundle.version.length > 0);
});

test('contract: backend settings_info exposes v0.5 channels, quiet_mode, and interval_seconds', () => {
  const info = runPythonJson(`
import json, tempfile
from pathlib import Path
from wsl_resource_guard.owner_worker import OwnerData
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / '.local/state/wsl-resource-guard').mkdir(parents=True)
    (root / '.config/wsl-resource-guard').mkdir(parents=True)
    print(json.dumps(OwnerData(root).settings_info()))
`);
  assert.equal(typeof info.interval_seconds, 'number');
  const byKey = Object.fromEntries(info.rules.map((r) => [r.key, r]));
  assert.equal(byKey.alert_routing_warning.kind, 'channels');
  assert.equal(byKey.alert_routing_warning.editable, true);
  assert.equal(byKey.email_quiet_mode.kind, 'quiet_mode');
  assert.equal(byKey.email_quiet_mode.editable, true);
  assert.equal(byKey.email_daily_limit.editable, true);
  assert.equal(byKey.gmail_enabled.editable, false);
});

test('contract: backend simulate_alert_policy matches frontend SimulationResult shape', () => {
  const sim = runPythonJson(`
import json, tempfile, time
from pathlib import Path
from wsl_resource_guard.config import Settings
from wsl_resource_guard.simulator import simulate_alert_policy
with tempfile.TemporaryDirectory() as td:
    s = Settings(state_dir=td)
    print(json.dumps(simulate_alert_policy(Path(td), s, {'email_daily_limit': 5}, days=7, now=time.time())))
`);
  assert.equal(sim.days, 7);
  assert.equal(typeof sim.sample_count, 'number');
  assert.equal(sim.applied_changes.email_daily_limit, 5);
  assert.equal(typeof sim.current.estimated_emails, 'number');
  assert.equal(typeof sim.proposed.estimated_emails, 'number');
  assert.equal(typeof sim.reduction_percent, 'number');
});

test('contract: backend diagnose_memory_correlation emits MemoryDiagnosis payload', () => {
  const diag = runPythonJson(`
import json
from wsl_resource_guard.config import Settings
from wsl_resource_guard.daemon import diagnose_memory_correlation
from wsl_resource_guard.metrics import SystemMetrics
m = SystemMetrics(
    timestamp=1700000000.0, mem_total_kib=20*1024*1024, mem_available_kib=12*1024*1024,
    swap_total_kib=8*1024*1024, swap_free_kib=8*1024*1024,
    psi_some_avg60=0.0, psi_full_avg60=0.0, pswpout_pages=0, oom_kills=0,
    vmmem_bytes=16*2**30,
    host={'schema': 1, 'status': 'ok', 'observed_at': 1700000000.0, 'memory': {
        'available_bytes': int(1.2*2**30), 'total_bytes': 32*2**30,
        'commit_used_bytes': 24*2**30, 'commit_limit_bytes': 40*2**30,
    }},
)
print(json.dumps(diagnose_memory_correlation(m, Settings())))
`);
  assert.equal(diag.kind, 'wsl_cache_starvation');
  assert.ok(typeof diag.title === 'string' && diag.title.length > 0);
  assert.ok(typeof diag.detail === 'string' && diag.detail.length > 0);
  assert.ok(typeof diag.hint === 'string' && diag.hint.length > 0);
});

const { nearestPoint, plotPaths } = await import('../src/chartMath.ts');
const { tiles } = await import('../src/treemap.ts');

test('hover respects observation gaps, nulls, and real bucket extrema', () => {
  const points = [{ ts: 60, value: 2, cadence: 60 }, { ts: 120, value: null },
    { ts: 180, value: 4, cadence: 60 }, { ts: 960, value: 1, cadence: 60, start: 900, end: 1120 }];
  assert.equal(nearestPoint(points, 120, 0, 1200), null);
  assert.equal(nearestPoint(points, 510, 0, 1200), null);
  assert.equal(nearestPoint(points, 1120, 0, 1200).ts, 960);
});

test('areas and stacked values break at gaps and plot a range band', () => {
  const points = [{ ts: 0, value: 1 }, { ts: 60, value: 2, low: 2, high: 4, start: 60, end: 90 },
    { ts: 120, value: 3, gapBefore: true }, { ts: 180, value: 4 }];
  for (const base of [null, new Map()]) {
    const result = plotPaths(points, [0, 240], (x) => x, (y) => y, true, base, 0);
    assert.equal(result.linePath.match(/M/g).length, 2);
    assert.equal(result.areaPath.match(/Z/g).length, 2);
    assert.ok(result.bandPath.includes('90.0'));
  }
});

test('treemap partitions by RSS without overlap and ignores unknown values', () => {
  const items = [50, 25, 15, 10, null, 0].map((rss, id) => ({ rss, id }));
  const result = tiles(items, 560, 220);
  assert.equal(result.length, 4);
  for (const tile of result) {
    assert.ok(Math.abs(tile.width * tile.height / (560 * 220) - tile.rss / 100) < 1e-6);
    for (const other of result) {
      if (other === tile) continue;
      assert.ok(other.x >= tile.x + tile.width || tile.x >= other.x + other.width ||
        other.y >= tile.y + tile.height || tile.y >= other.y + other.height);
    }
  }
});
