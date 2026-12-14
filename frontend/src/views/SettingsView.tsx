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
import type { ConfigRequestStatus, ConfigRule } from '../types';

type SettingsTab = 'thresholds' | 'disks' | 'push' | 'diagnostics';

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

  const dirtyKeys = Object.entries(drafts).filter(([key, val]) => {
    const orig = ruleMap.get(key);
    if (!orig) return false;
    if (orig.kind === 'bool') return Boolean(val) !== Boolean(orig.value);
    if (orig.kind === 'quiet') return String(val) !== String(orig.value ?? '');
    return Number(val) !== Number(orig.value);
  });

  const dirtyDrives = Object.keys(diskDrafts);
  const totalDirty = dirtyKeys.length + dirtyDrives.length;

  const setRuleDraft = (rule: ConfigRule, val: string | boolean) => {
    setDrafts((prev) => ({ ...prev, [rule.key]: val }));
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
    for (let i = 0; i < 12; i++) {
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
      const changes: Record<string, number | string | boolean> = {};
      for (const [key, val] of dirtyKeys) {
        const rule = ruleMap.get(key)!;
        if (rule.kind === 'bool') changes[key] = Boolean(val);
        else if (rule.kind === 'quiet') changes[key] = String(val).trim();
        else if (rule.kind === 'int') changes[key] = parseInt(String(val), 10);
        else changes[key] = parseFloat(String(val));
      }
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
                            <span class="mono small muted">{String(rule.value)}</span>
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
