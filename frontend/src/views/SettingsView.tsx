import { useEffect, useState } from 'preact/hooks';
import { apiGet, apiPost } from '../api';
import { Badge, EmptyState, StatusNote } from '../components/Ui';
import { channelStatusLabel, fmtRelative, fmtTime } from '../format';
import {
  applyTheme,
  loadSettingsData,
  pushDevicesData,
  pushKeyData,
  settingsData,
  showNotice,
  themeChoice,
  type ThemeChoice,
} from '../store';
import type { ConfigRequestStatus, ConfigRule, SimulationResult } from '../types';

type SettingsTab = 'thresholds' | 'disks' | 'push' | 'diagnostics';

const CHANNEL_OPTIONS: Array<{ id: string; label: string }> = [
  { id: 'push', label: 'Web Push' },
  { id: 'windows_toast', label: 'Windows Toast' },
  { id: 'gmail', label: 'Gmail' },
  { id: 'discord', label: 'Discord' },
  { id: 'webhook', label: 'Webhook' },
];

const QUIET_MODE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'defer_except_emergency', label: '긴급(OOM·WSL RAM)만 즉시, 나머지 아침 요약' },
  { value: 'defer_all', label: '모두 야간 보류 후 아침 요약' },
  { value: 'off', label: '야간 보류 끄기 (즉시 발송)' },
];

function parseChannels(raw: unknown): string[] {
  return String(raw ?? '')
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
}

const DISK_LIMIT_LABELS: Record<string, string> = {
  warning_free_percent: 'Warning 여유 비율 (%)',
  critical_free_percent: 'Critical 여유 비율 (%)',
  warning_free_gib: 'Warning 용량 하한 (GiB, 0=끔)',
  critical_free_gib: 'Critical 용량 하한 (GiB, 0=끔)',
};

function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = atob(base64);
  const buf = new ArrayBuffer(raw.length);
  const out = new Uint8Array(buf);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

export function SettingsView() {
  const [tab, setTab] = useState<SettingsTab>('thresholds');
  const [drafts, setDrafts] = useState<Record<string, string | boolean>>({});
  const [diskDrafts, setDiskDrafts] = useState<Record<string, Record<string, string>>>({});
  const [saving, setSaving] = useState(false);
  const [reqStatus, setReqStatus] = useState<ConfigRequestStatus | null>(null);
  const [simBusy, setSimBusy] = useState(false);
  const [simResult, setSimResult] = useState<SimulationResult | null>(null);

  // Push browser state
  const [pushRegistered, setPushRegistered] = useState<boolean | null>(null);
  const [pushBusy, setPushBusy] = useState(false);
  const [bundleBusy, setBundleBusy] = useState(false);
  const [deviceLabel, setDeviceLabel] = useState(() => navigator.userAgent.includes('Mobile') ? '모바일 브라우저' : 'PC 브라우저');

  useEffect(() => {
    void loadSettingsData();
  }, []);

  const data = settingsData.value;
  const pkey = pushKeyData.value;
  const devices = pushDevicesData.value;

  useEffect(() => {
    if (data?.config_request?.id) {
      setReqStatus(data.config_request);
    }
  }, [data?.config_request]);

  // Check current browser's push registration
  useEffect(() => {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) return;
    void navigator.serviceWorker
      .getRegistration('/')
      .then((reg) => reg?.pushManager.getSubscription())
      .then(async (sub) => {
        if (!sub) {
          setPushRegistered(false);
          return;
        }
        const st = await apiPost<{ registered: boolean }>('/api/push/status', { subscription: sub.toJSON() });
        setPushRegistered(st.registered);
      })
      .catch(() => setPushRegistered(null));
  }, [pkey?.subscriptions]);

  if (!data) {
    return <StatusNote text="설정을 불러오는 중입니다…" />;
  }

  const ruleMap = new Map<string, ConfigRule>(data.rules.map((r) => [r.key, r]));
  const enabledChannels = new Set(
    CHANNEL_OPTIONS.filter((opt) => Boolean(ruleMap.get(`${opt.id}_enabled`)?.value)).map((opt) => opt.id)
  );

  const dirtyKeys = Object.entries(drafts).filter(([key, val]) => {
    const orig = ruleMap.get(key);
    if (!orig) return false;
    if (orig.kind === 'bool') return Boolean(val) !== Boolean(orig.value);
    if (orig.kind === 'quiet' || orig.kind === 'channels' || orig.kind === 'quiet_mode') {
      return String(val ?? '').trim() !== String(orig.value ?? '').trim();
    }
    return Number(val) !== Number(orig.value);
  });

  const dirtyDrives = Object.keys(diskDrafts);
  const totalDirty = dirtyKeys.length + dirtyDrives.length;

  const setRuleDraft = (rule: ConfigRule, val: string | boolean) => {
    setDrafts((prev) => ({ ...prev, [rule.key]: val }));
  };

  const toggleChannel = (rule: ConfigRule, currentRaw: unknown, channelId: string) => {
    const cur = parseChannels(currentRaw);
    let next: string[];
    if (cur.length === 0) {
      // Starting from "all active channels", toggling one channel selects all other channels.
      next = CHANNEL_OPTIONS.map((c) => c.id).filter((id) => id !== channelId);
    } else if (cur.includes(channelId)) {
      next = cur.filter((id) => id !== channelId);
    } else {
      next = CHANNEL_OPTIONS.map((c) => c.id).filter((id) => cur.includes(id) || id === channelId);
    }
    if (next.length > 0 && enabledChannels.size > 0 && !next.some((id) => enabledChannels.has(id))) {
      showNotice('웹에서는 최소 1개 이상의 활성 알림 채널을 유지해야 합니다.', 'warn');
      return;
    }
    setRuleDraft(rule, next.join(','));
  };

  const buildDraftChanges = (): Record<string, number | string | boolean> => {
    const changes: Record<string, number | string | boolean> = {};
    for (const [key, val] of dirtyKeys) {
      const rule = ruleMap.get(key)!;
      if (rule.kind === 'bool') changes[key] = Boolean(val);
      else if (rule.kind === 'quiet' || rule.kind === 'channels' || rule.kind === 'quiet_mode') {
        changes[key] = String(val ?? '').trim();
      } else if (rule.kind === 'int') changes[key] = parseInt(String(val), 10);
      else changes[key] = parseFloat(String(val));
    }
    return changes;
  };

  const runSimulation = async () => {
    setSimBusy(true);
    try {
      const res = await apiPost<SimulationResult>('/api/settings/simulate', {
        changes: buildDraftChanges(),
        days: 14,
      });
      setSimResult(res);
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '14일 시뮬레이션 실행 실패', 'crit');
    } finally {
      setSimBusy(false);
    }
  };

  const setDriveField = (drive: string, field: string, val: string) => {
    const existing = data.disk_thresholds?.[drive] || {};
    setDiskDrafts((prev) => {
      const cur = prev[drive] || Object.fromEntries(Object.entries(existing).map(([k, v]) => [k, String(v)]));
      return { ...prev, [drive]: { ...cur, [field]: val } };
    });
  };

  const resetDriveOverride = (drive: string) => {
    setDiskDrafts((prev) => ({ ...prev, [drive]: {} }));
  };

  const pollRequest = async (id: string) => {
    const intervalSec = Number(data.interval_seconds || 10);
    const maxAttempts = Math.min(40, Math.max(15, Math.ceil((intervalSec + 8) / 0.8)));
    for (let i = 0; i < maxAttempts; i++) {
      await new Promise((r) => setTimeout(r, 800));
      try {
        const st = await apiGet<ConfigRequestStatus>(`/api/settings/request?id=${encodeURIComponent(id)}`);
        setReqStatus(st);
        if (st.state === 'applied') {
          showNotice(st.message || '설정이 즉시 반영됐습니다.', 'ok');
          setDrafts({});
          setDiskDrafts({});
          await loadSettingsData();
          return;
        }
        if (st.state === 'failed') {
          showNotice(st.message || '설정 적용에 실패했습니다.', 'crit');
          return;
        }
      } catch {
        break;
      }
    }
  };

  const saveBatch = async () => {
    if (totalDirty === 0) return;
    setSaving(true);
    try {
      const changes = buildDraftChanges();
      let diskThresholds: Record<string, Record<string, number>> | undefined;
      if (dirtyDrives.length > 0) {
        diskThresholds = {};
        for (const drive of dirtyDrives) {
          const raw = diskDrafts[drive];
          const cleaned: Record<string, number> = {};
          for (const [k, v] of Object.entries(raw)) {
            if (v.trim() !== '') cleaned[k] = Number(v);
          }
          diskThresholds[drive] = cleaned;
        }
      }
      const res = await apiPost<{ id: string; message: string }>('/api/settings/batch', {
        changes,
        ...(diskThresholds ? { disk_thresholds: diskThresholds } : {}),
      });
      showNotice(res.message, 'info');
      setReqStatus({ id: res.id, state: 'pending', message: 'Guard에 반영 중…' });
      void pollRequest(res.id);
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '설정 일괄 적용 실패', 'crit');
    } finally {
      setSaving(false);
    }
  };

  const subscribeThisDevice = async () => {
    if (!pkey?.public_key) return;
    setPushBusy(true);
    try {
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') {
        showNotice('브라우저 알림 권한이 거부됐습니다.', 'warn');
        return;
      }
      const reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
      await navigator.serviceWorker.ready;
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(pkey.public_key),
      });
      const res = await apiPost<{ message: string }>('/api/push/subscribe', {
        subscription: sub.toJSON(),
        label: deviceLabel,
      });
      showNotice(res.message, 'ok');
      setPushRegistered(true);
      await loadSettingsData();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '푸시 등록 실패', 'crit');
    } finally {
      setPushBusy(false);
    }
  };

  const unsubscribeThisDevice = async () => {
    setPushBusy(true);
    try {
      const reg = await navigator.serviceWorker.getRegistration('/');
      const sub = await reg?.pushManager.getSubscription();
      if (sub) {
        await apiPost('/api/push/unsubscribe', { endpoint: sub.endpoint });
        await sub.unsubscribe();
      }
      showNotice('이 기기의 푸시 알림을 해제했습니다.', 'ok');
      setPushRegistered(false);
      await loadSettingsData();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '푸시 해제 실패', 'crit');
    } finally {
      setPushBusy(false);
    }
  };

  const testDevice = async (id: string) => {
    try {
      const res = await apiPost<{ message: string }>(`/api/push/devices/${encodeURIComponent(id)}/test`, {});
      showNotice(res.message, 'ok');
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '개별 기기 테스트 실패', 'crit');
      await loadSettingsData();
    }
  };

  const deleteDevice = async (id: string) => {
    try {
      const res = await apiPost<{ message: string }>(`/api/push/devices/${encodeURIComponent(id)}/delete`, {});
      showNotice(res.message, 'ok');
      await loadSettingsData();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '기기 삭제 실패', 'crit');
    }
  };

  const testAllPush = async () => {
    try {
      const res = await apiPost<{ message: string }>('/api/push/test', {});
      showNotice(res.message, 'ok');
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '푸시 테스트 실패', 'crit');
    }
  };

  const downloadSupportBundle = async () => {
    setBundleBusy(true);
    try {
      const data = await apiGet<Record<string, unknown>>('/api/support-bundle');
      const blob = new Blob([JSON.stringify(data, null, 2) + '\n'], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `wrg-support-bundle-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showNotice('비밀값이 자동 마스킹된 진단 번들을 다운로드했습니다.', 'ok');
    } catch (err) {
      showNotice(err instanceof Error ? err.message : '진단 번들 생성 실패', 'crit');
    } finally {
      setBundleBusy(false);
    }
  };

  return (
    <div id="view-settings" class="view-stack">
      <div class="view-header">
        <div>
          <h1>설정 · 진단</h1>
          <p class="muted">임계값·야간 억제·주간 리포트·드라이브별 기준을 일괄 편집해 SIGHUP으로 즉시 반영합니다.</p>
        </div>
      </div>

      {/* Sticky batch apply bar when dirty */}
      {totalDirty > 0 && (
        <div class="batch-bar">
          <span>
            변경 대기 <strong>{totalDirty}건</strong>
          </span>
          <div class="btn-group">
            <button
              type="button"
              class="btn btn-secondary btn-sm"
              disabled={simBusy || saving}
              onClick={() => void runSimulation()}
            >
              {simBusy ? '시뮬레이션 중…' : '14일 시뮬레이션'}
            </button>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              disabled={saving}
              onClick={() => {
                setDrafts({});
                setDiskDrafts({});
              }}
            >
              변경 취소
            </button>
            <button type="button" id="batch-apply" class="btn btn-primary btn-sm" disabled={saving} onClick={() => void saveBatch()}>
              {saving ? '반영 중…' : `변경 사항 일괄 적용 (${totalDirty}건)`}
            </button>
          </div>
        </div>
      )}

      {reqStatus?.id && (
        <StatusNote
          tone={reqStatus.state === 'applied' ? 'ok' : reqStatus.state === 'failed' ? 'crit' : 'neutral'}
          text={`최근 설정 요청 (${reqStatus.state || 'pending'}): ${reqStatus.message || `${reqStatus.key} 처리 중`}`}
        />
      )}

      <div class="subtabs" role="tablist">
        {(
          [
            ['thresholds', '임계값·주기'],
            ['disks', '디스크별 기준'],
            ['push', `알림·푸시 기기 (${devices.length})`],
            ['diagnostics', '시스템 진단'],
          ] as Array<[SettingsTab, string]>
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            class={`subtab${tab === id ? ' is-active' : ''}`}
            onClick={() => setTab(id)}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === 'thresholds' && (
        <div class="view-stack">
          <section class="card sim-card" id="settings-simulator">
            <div class="card-head">
              <div>
                <h2>14일 실측 알림 시뮬레이션</h2>
                <p class="muted small">
                  최근 14일 <code class="mono">history.db</code> 표본을 현재/변경 설정으로 리플레이해 예상 사건 수와 Gmail 발송량을 미리 확인합니다.
                </p>
              </div>
              <div class="btn-group">
                {simResult && (
                  <button type="button" class="btn btn-ghost btn-sm" onClick={() => setSimResult(null)}>
                    결과 닫기
                  </button>
                )}
                <button
                  type="button"
                  id="run-simulation"
                  class="btn btn-secondary btn-sm"
                  disabled={simBusy}
                  onClick={() => void runSimulation()}
                >
                  {simBusy ? '계산 중…' : totalDirty > 0 ? `변경안(${totalDirty}건) 시뮬레이션` : '현재 설정 시뮬레이션'}
                </button>
              </div>
            </div>
            {simResult && (
              <div class="sim-panel">
                <div class="sim-meta muted small">
                  분석 표본 <strong class="mono">{simResult.sample_count.toLocaleString()}건</strong> ({simResult.days}일)
                  {Object.keys(simResult.applied_changes).length > 0 && (
                    <>
                      {' '}
                      · 감소율{' '}
                      <Badge tone={simResult.reduction_percent >= 50 ? 'ok' : simResult.delta_emails > 0 ? 'warn' : 'info'}>
                        {simResult.delta_emails <= 0 ? `-${simResult.reduction_percent.toFixed(1)}%` : `+${simResult.delta_emails}통`}
                      </Badge>
                    </>
                  )}
                </div>
                <div class="sim-grid">
                  <div class="sim-col">
                    <div class="kpi-label">현재 설정</div>
                    <div class="kpi-value mono">{simResult.current.estimated_emails}통 <span class="kpi-unit">Gmail</span></div>
                    <div class="muted small mono">
                      사건 {simResult.current.incidents}건 (위험 {simResult.current.critical_incidents}건) · 일평균 {simResult.current.daily_avg_emails.toFixed(2)}통 · 피크 {simResult.current.peak_day_emails}통
                    </div>
                  </div>
                  <div class="sim-col">
                    <div class="kpi-label">{Object.keys(simResult.applied_changes).length > 0 ? '변경안 예상' : '기준선'}</div>
                    <div class="kpi-value mono">{simResult.proposed.estimated_emails}통 <span class="kpi-unit">Gmail</span></div>
                    <div class="muted small mono">
                      사건 {simResult.proposed.incidents}건 (위험 {simResult.proposed.critical_incidents}건) · 일평균 {simResult.proposed.daily_avg_emails.toFixed(2)}통 · 피크 {simResult.proposed.peak_day_emails}통
                    </div>
                  </div>
                </div>
                {Object.keys(simResult.proposed.by_cause_emails || {}).length > 0 && (
                  <div class="cell-tags">
                    <span class="muted small">예상 Gmail 원인:</span>
                    {Object.entries(simResult.proposed.by_cause_emails).map(([cause, count]) => (
                      <Badge key={cause} tone="muted">{cause}: {count}통</Badge>
                    ))}
                  </div>
                )}
              </div>
            )}
          </section>

          {data.groups.map((group) => {
            const groupRules = data.rules.filter((r) => r.group === group);
            if (groupRules.length === 0) return null;
            return (
              <section class="card" key={group}>
                <div class="card-head">
                  <h2>{group}</h2>
                </div>
                <div class="settings-list">
                  {groupRules.map((rule) => {
                    const currentVal = rule.key in drafts ? drafts[rule.key] : rule.value;
                    const isModified = rule.value !== rule.default;
                    return (
                      <div class="setting-row" key={rule.key}>
                        <div class="setting-info">
                          <div class="cell-tags">
                            <strong class="mono small">{rule.key}</strong>
                            {isModified && <Badge tone="info">사용자 값</Badge>}
                            {!rule.editable && <Badge tone="muted">터미널 전용</Badge>}
                          </div>
                          <div class="muted small">
                            {rule.description}
                            {rule.min != null && rule.max != null && ` (${rule.min}~${rule.max})`}
                          </div>
                        </div>
                        <div class="setting-control">
                          {rule.editable ? (
                            rule.kind === 'bool' ? (
                              <label class="toggle-label">
                                <input
                                  type="checkbox"
                                  checked={Boolean(currentVal)}
                                  onChange={(e) => setRuleDraft(rule, (e.target as HTMLInputElement).checked)}
                                />
                                <span>{Boolean(currentVal) ? '사용' : '끔'}</span>
                              </label>
                            ) : rule.kind === 'quiet' ? (
                              <input
                                type="text"
                                class="input input-sm mono"
                                placeholder="예: 23-08"
                                value={String(currentVal ?? '')}
                                onInput={(e) => setRuleDraft(rule, (e.target as HTMLInputElement).value)}
                                aria-label={rule.key}
                              />
                            ) : rule.kind === 'quiet_mode' ? (
                              <select
                                class="input input-sm"
                                value={String(currentVal ?? 'defer_except_emergency')}
                                onChange={(e) => setRuleDraft(rule, (e.target as HTMLSelectElement).value)}
                                aria-label={rule.key}
                              >
                                {QUIET_MODE_OPTIONS.map((opt) => (
                                  <option key={opt.value} value={opt.value}>
                                    {opt.label}
                                  </option>
                                ))}
                              </select>
                            ) : rule.kind === 'channels' ? (
                              <div class="channel-pills" role="group" aria-label={rule.key}>
                                <button
                                  type="button"
                                  class={`channel-pill${parseChannels(currentVal).length === 0 ? ' is-selected' : ''}`}
                                  onClick={() => setRuleDraft(rule, '')}
                                >
                                  전체 활성 채널
                                </button>
                                {CHANNEL_OPTIONS.map((opt) => {
                                  const selectedList = parseChannels(currentVal);
                                  const isSelected = selectedList.length === 0 || selectedList.includes(opt.id);
                                  const isEnabled = enabledChannels.size === 0 || enabledChannels.has(opt.id);
                                  return (
                                    <button
                                      key={opt.id}
                                      type="button"
                                      class={`channel-pill${isSelected ? ' is-selected' : ''}${!isEnabled ? ' is-disabled-ch' : ''}`}
                                      onClick={() => toggleChannel(rule, currentVal, opt.id)}
                                      title={isEnabled ? opt.label : `${opt.label} (현재 비활성 채널)`}
                                    >
                                      {opt.label}
                                      {!isEnabled ? ' (끔)' : ''}
                                    </button>
                                  );
                                })}
                              </div>
                            ) : (
                              <input
                                type="number"
                                class="input input-sm mono input-num"
                                step={rule.kind === 'float' ? '0.1' : '1'}
                                min={rule.min ?? undefined}
                                max={rule.max ?? undefined}
                                value={String(currentVal ?? '')}
                                onInput={(e) => setRuleDraft(rule, (e.target as HTMLInputElement).value)}
                                aria-label={rule.key}
                              />
                            )
                          ) : (
                            <span class="mono small muted">
                              {rule.kind === 'channels' && String(rule.value ?? '').trim() === ''
                                ? '전체 활성 채널'
                                : String(rule.value)}
                            </span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </section>
            );
          })}
        </div>
      )}

      {tab === 'disks' && (
        <div class="view-stack">
          <p class="muted">드라이브별 예외 기준을 설정하면 공통 디스크 임계값 대신 적용됩니다. 비우면 공통 기준을 따릅니다.</p>
          {data.disk_drives.map((rawDrive) => {
            const letter = rawDrive.replace(':', '').toUpperCase();
            const existing = data.disk_thresholds?.[letter] || {};
            const draft = diskDrafts[letter];
            const values = draft || Object.fromEntries(Object.entries(existing).map(([k, v]) => [k, String(v)]));
            const hasOverride = Object.keys(existing).length > 0 || (draft && Object.keys(draft).length > 0);
            return (
              <section class="card" key={letter}>
                <div class="card-head">
                  <h2>드라이브 {letter}: 기준</h2>
                  {hasOverride && (
                    <button type="button" class="btn btn-ghost btn-sm" onClick={() => resetDriveOverride(letter)}>
                      공통 기준으로 복원
                    </button>
                  )}
                </div>
                <div class="settings-list">
                  {Object.entries(DISK_LIMIT_LABELS).map(([field, label]) => (
                    <div class="setting-row" key={field}>
                      <div class="setting-info">
                        <strong>{label}</strong>
                        <span class="mono muted small">{field}</span>
                      </div>
                      <input
                        type="number"
                        step="0.5"
                        class="input input-sm mono input-num"
                        placeholder="공통값 사용"
                        value={values[field] ?? ''}
                        onInput={(e) => setDriveField(letter, field, (e.target as HTMLInputElement).value)}
                        aria-label={`${letter} ${field}`}
                      />
                    </div>
                  ))}
                </div>
              </section>
            );
          })}
        </div>
      )}

      {tab === 'push' && (
        <div class="view-stack">
          <section class="card">
            <div class="card-head">
              <h2>이 브라우저 푸시 알림</h2>
              <Badge tone={pkey?.available ? 'ok' : 'muted'}>{pkey?.available ? '사용 가능' : '사용 불가'}</Badge>
            </div>
            {!pkey?.available ? (
              <p class="muted">{pkey?.reason || '이 PC에서는 웹 푸시를 사용할 수 없습니다.'}</p>
            ) : (
              <div class="push-controls">
                <input
                  type="text"
                  class="input input-sm"
                  maxLength={80}
                  value={deviceLabel}
                  onInput={(e) => setDeviceLabel((e.target as HTMLInputElement).value)}
                  placeholder="기기 이름 (예: 내 폰 Chrome)"
                  aria-label="푸시 기기 이름"
                />
                {pushRegistered ? (
                  <button type="button" class="btn btn-secondary btn-sm" disabled={pushBusy} onClick={() => void unsubscribeThisDevice()}>
                    이 기기 해제
                  </button>
                ) : (
                  <button type="button" class="btn btn-primary btn-sm" disabled={pushBusy} onClick={() => void subscribeThisDevice()}>
                    이 기기 푸시 켜기
                  </button>
                )}
                <button type="button" class="btn btn-ghost btn-sm" disabled={devices.length === 0} onClick={() => void testAllPush()}>
                  전체 테스트 발송
                </button>
              </div>
            )}
          </section>

          <section class="card">
            <div class="card-head">
              <h2>등록된 푸시 기기 ({devices.length})</h2>
            </div>
            {devices.length === 0 ? (
              <EmptyState title="등록된 푸시 기기가 없습니다." />
            ) : (
              <div class="table-wrap">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>기기 이름</th>
                      <th>푸시 서버</th>
                      <th>등록 시각</th>
                      <th>작업</th>
                    </tr>
                  </thead>
                  <tbody>
                    {devices.map((dev) => (
                      <tr key={dev.id}>
                        <td>
                          <strong>{dev.label || '이름 없는 기기'}</strong>
                          <div class="mono muted small">{dev.id}</div>
                        </td>
                        <td class="mono small">{dev.host || '—'}</td>
                        <td class="mono small">{dev.created_at ? fmtTime(dev.created_at, true) : '—'}</td>
                        <td>
                          <div class="btn-group">
                            <button type="button" class="btn btn-secondary btn-sm" onClick={() => void testDevice(dev.id)}>
                              테스트
                            </button>
                            <button type="button" class="btn btn-ghost btn-sm text-crit" onClick={() => void deleteDevice(dev.id)}>
                              삭제
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section class="card">
            <div class="card-head">
              <h2>알림 채널 상태</h2>
            </div>
            <ul class="compact-list">
              {Object.entries(data.channels || {}).map(([ch, st]) => {
                const info = channelStatusLabel(st);
                const err = data.channel_errors?.[ch];
                return (
                  <li class="compact-row" key={ch}>
                    <div class="compact-main">
                      <strong class="mono">{ch}</strong>
                      {err && <span class="text-crit small">{err}</span>}
                    </div>
                    <Badge tone={info.tone}>{info.label}</Badge>
                  </li>
                );
              })}
            </ul>
          </section>
        </div>
      )}

      {tab === 'diagnostics' && (
        <div class="view-stack">
          <section class="card">
            <div class="card-head">
              <h2>화면 테마</h2>
            </div>
            <div class="btn-group">
              {(
                [
                  ['system', '시스템 자동'],
                  ['light', '라이트'],
                  ['dark', '다크'],
                  ['warm', '웜'],
                ] as Array<[ThemeChoice, string]>
              ).map(([choice, label]) => (
                <button
                  key={choice}
                  type="button"
                  class={`btn btn-sm ${themeChoice.value === choice ? 'btn-primary' : 'btn-secondary'}`}
                  onClick={() => applyTheme(choice)}
                >
                  {label}
                </button>
              ))}
            </div>
          </section>

          <section class="card">
            <div class="card-head">
              <h2>설치·구성 진단</h2>
              <button
                type="button"
                id="download-support-bundle"
                class="btn btn-secondary btn-sm"
                disabled={bundleBusy}
                onClick={() => void downloadSupportBundle()}
              >
                {bundleBusy ? '번들 생성 중…' : '진단 번들 다운로드'}
              </button>
            </div>
            <p class="muted small">
              진단 번들은 secrets.json·VAPID 키·푸시 endpoint·원시 프로세스 인수를 자동 제거한 JSON 요약본입니다.
            </p>
            <dl class="kv-list">
              <div class="kv-item">
                <dt>설정 파일</dt>
                <dd class="mono small">{data.config_path}</dd>
              </div>
              <div class="kv-item">
                <dt>감시 드라이브</dt>
                <dd class="mono small">{data.disk_drives.join(', ') || '—'}</dd>
              </div>
              <div class="kv-item">
                <dt>프로젝트 루트</dt>
                <dd class="mono small">{data.project_roots.join(', ') || '—'}</dd>
              </div>
              {data.weekly_report?.slot && (
                <div class="kv-item">
                  <dt>주간 리포트</dt>
                  <dd class="mono small">
                    {data.weekly_report.slot} · {fmtRelative(data.weekly_report.sent_at)}
                  </dd>
                </div>
              )}
              {data.code_copies && (
                <div class="kv-item">
                  <dt>설치 코드 일치</dt>
                  <dd>
                    <Badge tone={data.code_copies.level === 'OK' ? 'ok' : 'warn'}>{data.code_copies.level}</Badge>{' '}
                    <span class="small">{data.code_copies.detail}</span>
                  </dd>
                </div>
              )}
            </dl>
            {data.load_warnings.length > 0 && (
              <div class="warning-box">
                <strong>설정 파일 경고</strong>
                <ul class="banner-list">
                  {data.load_warnings.map((w, i) => (
                    <li key={i}>{w}</li>
                  ))}
                </ul>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
