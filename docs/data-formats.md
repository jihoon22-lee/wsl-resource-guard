# 저장 형식과 컨트롤러 요청

구성요소 사이의 계약입니다. Guard, 컨트롤러, 웹, CLI는 아래 파일과 소켓 요청으로만 정보를 주고받습니다. 구성요소를 따로 업데이트하거나 다른 구현으로 바꿀 때 이 문서를 기준으로 합니다.

## 형식을 바꾸는 규칙

- 필드 추가는 호환 변경입니다. 읽는 쪽은 모르는 필드를 무시하고, 없는 필드는 "미제공"으로 다룹니다. 없는 값을 0이나 정상으로 채우지 않습니다.
- 필드 삭제·이름 변경·의미 변경은 비호환 변경입니다. 해당 파일의 `version`을 올리고, 읽을 때 이전 버전을 이전하는 코드를 함께 넣습니다.
- `incidents.json`과 `delivery.json`에서 모르는 버전을 만나면 덮어쓰지 않고 오류로 처리합니다. 그동안 사건 갱신과 알림 전달이 멈추고 저널에 사유가 남습니다. `state.json`은 최근 표본일 뿐이므로 이후 버전의 파일은 이전 표본이 없는 것으로 보고 새로 씁니다.
- JSON 파일은 임시 파일에 쓴 뒤 이름을 바꿔 교체합니다(`atomic.py`). 읽는 쪽이 쓰다 만 파일을 보는 일은 없습니다. 사건·전달 기록·설정·공유 파일은 교체 전에 디스크에 반영하고, 표본마다 다시 쓰는 `state.json`은 반영을 기다리지 않습니다. 이력(`*.jsonl`)과 감사 기록은 한 줄씩 덧붙입니다.
- 시각은 epoch 초(float)입니다. 용량 단위는 필드 이름의 접미사(`_kib`, `_bytes`, `_gib`)를 따릅니다.

## 소유자 상태 디렉터리

기본 경로는 `~/.local/state/wsl-resource-guard`입니다. Guard만 씁니다. root 컨트롤러는 이 경로를 직접 열지 않고 소유자 권한의 작업 프로세스로 읽습니다.

### `state.json` — 최근 표본

`version`은 1입니다. 수집기만 쓰며 표본마다 전체를 교체합니다.

| 필드 | 내용 |
|---|---|
| `version`, `updated_at`, `writer_pid`, `writer_start_ticks` | 형식 버전, 표본 시각, 기록한 프로세스의 신원 |
| `severity`, `reasons`, `reason_severity`, `observations`, `pending_reasons` | 현재 판정과 그 근거, 근거별 위험도, 관찰 항목, 판정 대기 사유 |
| `condition_since`, `normal_since`, `abnormal_since` | 조건별 지속 시작 시각, 정상·비정상 구간의 시작 |
| `sustained_critical`, `critical_clear_since` | 직전 표본에서 지속 확인된 Critical 조건 키 목록과 하향 히스테리시스 해제 시작 시각 |
| `memory_diagnosis` | Windows↔WSL 캐시 기아 상관 진단 요약(해당 없으면 null) |
| `psi_alert`, `psi_normal_since` | PSI 경보의 독립 유지 상태 |
| `host_unobservable_since` | Windows 호스트 관측 실패가 연속 시작된 시각 (N11 경보 판단용) |
| `metrics` | 아래 "자원 값" |
| `sessions`, `mcp_rss_kib`, `mcp_count`, `mcp_process_count`, `cpu_jiffies` | LLM 세션·MCP 트리 집계와 CPU 사용률 계산용 누적값. CPU 기준값은 대상별 `id`, `jiffies`, `age`, `at`입니다. 최초 관측·신원 변경·장기 공백·카운터 누락 또는 감소 시 `cpu_percent`는 null입니다 |
| `process_trends` | 선택한 세션의 관찰 요약. `observed_at`, 세션 신원별 `sessions`(최초·최근 수치, 관측 횟수, 자식 생성·이탈 수, 증가 근거), `residual`(부모가 종료된 뒤 CPU를 쓰지 않은 동일 실행군)입니다. 관찰하지 못한 항목은 생략하거나 null을 씁니다 |
| `notified_severity`, `notified_reasons`, `last_alert`, `last_email_status`, `last_email_success`, `last_email_hour_slot`, `last_channel_errors` | 하위 호환 유지 필드. 상시 Guard의 알림은 `incidents.json`과 `delivery.json`을 씁니다 |

자원 값(`metrics`)의 필드:

| 필드 | 내용 |
|---|---|
| `timestamp` | 수집 시각 |
| `mem_total_kib`, `mem_available_kib`, `swap_total_kib`, `swap_free_kib` | `/proc/meminfo` |
| `pswpin_pages`, `pswpout_pages`, `swap_in_mib_per_minute`, `swap_out_mib_per_minute`, `oom_kills` | `/proc/vmstat` 누적값과 직전 표본 대비 속도 |
| `psi_some_avg60`, `psi_full_avg60`, `psi_status` | 메모리 PSI. 값은 숫자 또는 null이고 상태는 `normal`·`missing`·`error`·`partial`·`legacy` |
| `disks` | 드라이브별 행: `id`, `kind`(`windows`·`wsl`), `status`(`ok`·`unmounted`·`error`), `checked_at`, `observed_at`, 용량 필드. 조회 실패 시 마지막 관측값을 유지하고 `status`로 구분합니다. 이력 파일에는 VHDX 경로를 뺀 행을 씁니다 |
| `vmmem_bytes`, `vmmem_observed_at`, `vmmem_attempted_at` | Windows가 본 WSL VM 작업 집합과 관측·시도 시각. `host`의 값에서 채웁니다 |
| `host` | 아래 "Windows 호스트". 수집을 한 번도 시도하지 않았으면 빈 객체입니다 |
| `pressure` | `cpu`와 `io` 각각 `some_avg60`, `full_avg60`(숫자 또는 null), `status`(`normal`·`missing`·`error`) |
| `gpu` | `status`(`ok`·`missing`·`error`), `attempted_at`, `observed_at`, `devices`(장치별 `name`, `memory_used_bytes`, `memory_total_bytes`, `utilization_percent`). 이력에는 수치 요약만 기록합니다 |

Windows 호스트(`metrics.host`)의 필드. `schema`는 1입니다. 이력에는 성공한 메모리 관측의 수치와 출처, 관측 시각만 남깁니다.

| 필드 | 내용 |
|---|---|
| `schema`, `status`, `error`, `attempted_at`, `observed_at`, `failures` | 형식 버전, `ok`·`unavailable`·`timeout`·`busy`·`error`, 표시 문구, 마지막 시도와 마지막 성공 시각, 연속 실패 횟수. 실패하면 아래 값은 마지막 관측값이며 `status`로 구분합니다 |
| `memory` | `total_bytes`, `available_bytes`, `commit_used_bytes`, `commit_limit_bytes`, `commit_peak_bytes`(부팅 이후 최고치), `commit_source`(`performance_info`·`cim`·구형 에이전트의 `estimate`), `pagefile_allocated_bytes`, `pagefile_used_bytes`, `pagefile_peak_bytes`. 얻지 못한 값은 null |
| `vmmem` | `working_set_bytes`, `private_bytes`. 프로세스가 없으면 null |
| `volumes` | 고정 볼륨별 `id`, `total_bytes`, `free_bytes`, `filesystem`, `mounted`(WSL 마운트 여부). WSL에 마운트되지 않은 볼륨도 포함합니다 |
| `distros`, `distro`, `vhd_path` | 배포판별 `name`, `state`, `version`, `default`, `vhd_dir`, 현재 배포판 이름, 존재를 확인한 현재 배포판의 VHDX 경로(없으면 빈 문자열) |
| `wslconfig` | `present`(파일을 확인하지 못하면 null), `memory`, `swap`, `processors`, `auto_memory_reclaim`, `sparse_vhd`. 알려진 키만 읽습니다 |
| `processes` | 상위 8개 프로세스의 `name`, `working_set_bytes`, `private_working_set_bytes`. 새 에이전트는 전용 작업 집합, 구형과 PowerShell은 전체 작업 집합 기준입니다. 전용 값이 없으면 null입니다. 실시간 화면에만 표시합니다 |
| `windows` | `build`, `boot_at` |

### `incidents.json` — 경보 사건

`version`은 1입니다. 최대 256건, 약 3 MiB입니다. 필수 필드가 빠졌거나 시각 필드가 숫자가 아닌 행, 그리고 해석할 수 없는 파일(UTF-8이 아니거나 4 MiB를 넘는 경우 포함)은 Guard가 같은 디렉터리의 `incidents.damaged-*.json`(최근 5개)으로 옮기고 나머지로 계속 동작합니다.

| 필드 | 내용 |
|---|---|
| `version`, `updated_at`, `retention_days`, `truncated`, `clock_adjusted` | 형식 버전, 마지막 갱신, 보존 일수, 생략 여부, 시계 역행 감지 |
| `incidents` | 사건 행 목록 |

사건 행의 필드:

| 필드 | 내용 |
|---|---|
| `id` | 32자리 16진수. 알림 링크와 전달 기록의 키 |
| `key` | `<원인>:<범위>`. 디스크(`disk.E::host`)와 Windows 호스트(`host_ram:host`, `host_commit:host`)는 호스트 범위라 WSL 재시작을 넘어 이어집니다. RAM·PSI·swap·OOM·MCP는 boot ID, 세션은 프로세스 신원이 범위입니다 |
| `state` | `active`·`resolving`·`resolved`·`unknown`. 관측을 잃으면 `unknown`이며 해소로 바꾸지 않습니다 |
| `severity`, `revision`, `priority` | 위험도, 알림 단위(새 사건·위험도 상승·회복 확정 때 증가), `pressure`·`review` |
| `opened_at`, `observed_at`, `normal_since`, `resolved_at` | 시작, 마지막 관측, 정상 구간 시작, 해소 시각 |
| `recovery_pending`, `recovery_since`, `recovery_checked_at`, `recovery_paused`, `recovery_confirmed_at`, `recovery_unconfirmed` | 해소 뒤 회복 확정까지의 관찰 상태. `recovery_unconfirmed`는 관측으로 확정하지 못해 회복을 알리지 않기로 한 행이며 화면에 "감시 종료 · 회복 미확인"으로 표시합니다 |
| `reason`, `initial_reason`, `guidance`, `evidence`, `measurement`, `initial_value` | 표시 문구와 관측 근거 |
| `targets` | 관련 세션·도구의 요약(신원, 종류, 프로젝트, RSS, 종료 가능 여부) |
| `transitions`, `recurrences`, `stale`, `last_critical_at` | 최근 상태 전이 16개, 재발 횟수, 현재 관측 불가 여부, 직전 Critical 알림 시각(N10 재상승 억제용) |

### `delivery.json` — 사건별 전달 기록

`version`은 1입니다. 알림 worker만 씁니다. 손상된 JSON은 같은 디렉터리의 `delivery.damaged-*.json`(최근 5개)으로 격리하고 빈 상태로 복구합니다.

| 필드 | 내용 |
|---|---|
| `version`, `updated_at` | 형식 버전, 마지막 기록 |
| `events` | 사건 `id`별 항목: `revision`, `state`, `alerted_at`, `next_reminder_at`, `recovery_keys`, `notified_keys`, `channel_alerted_at`, `destinations` |
| `gmail_policy` | Gmail 일일 발송 한도·버스트 묶음·야간 보류 상태(`day`, `sent_count`, `last_alert_sent_at`, `buffer`) |

수신처 항목(`destinations`의 값)의 필드:

| 필드 | 내용 |
|---|---|
| `channel`, `label` | 채널과 표시 이름. 수신 주소는 저장하지 않습니다 |
| `status` | `pending`·`sending`·`accepted`·`retry`·`failed`·`unknown`·`skipped`·`buffered`·`deferred`·`suppressed` |
| `attempts`, `attempted_at`, `finished_at`, `next_at` | 시도 횟수와 시각, 다음 시도 가능 시각 |
| `detail`, `reason` | 상태 설명 문구, 실패·재시도·미확인일 때의 짧은 원인 |

### 그 밖의 파일

| 파일 | 내용 |
|---|---|
| `history.db` | SQLite DELETE 모드 시계열 저장소. Windows 프로세스 목록·명령행·VHD 경로는 보존하지 않습니다. 첫 실행 시 기존 `history-*.jsonl`·`disk-history-*.jsonl`을 1회 자동 임포트하고 원본은 백업으로 보존합니다 |
| `recent.json` | 최근 600초 메모리 버퍼의 소유자 전용 사본(0600). 표본당 최대 32 KiB, 최대 121개. 원자적으로 교체하며 디스크 동기화를 강제하지 않습니다 |
| `history-YYYY-MM-DD.jsonl` | 구형 이력 파일(읽기 호환·백업 보존) |
| `disk-history-YYYY-MM-DD.jsonl` | 구형 디스크 이력 파일(읽기 호환·백업 보존) |
| `rollup-YYYY-MM-DD.jsonl` | 지난 날짜의 이력 집계. 첫 줄은 `version`, `bucket_seconds`(300), `source`(원본 이력 파일의 크기와 수정 시각), 둘째 줄은 `buckets`(그래프용 5분 집계), `attribution`(프로젝트별 메모리), `sessions`(세션별 최고치). 원본에서 다시 만들 수 있는 파생 자료이며, `source`가 원본과 다르거나 행의 형식이 맞지 않으면 읽는 쪽이 무시하고 원본을 읽습니다 |
| `scheduled-delivery.json` | 정기 이메일의 `slot`, `status`, `attempted_at`, `finished_at`, `last_attempt_at`, `last_success_at` |
| `weekly-report.json` | 주간 리포트의 `slot`, `sent_at`, `status`(`sending`·`sent`·`failed`·`skipped`), `attempts`, `next_attempt_at`, `results` |
| `config-request-result.json` | 웹 설정 요청의 처리 결과: `id`, `key`, `value`, `ok`, `message`, `requested_at`, `applied_at` |
| `push-expired.json` | 푸시 서비스가 만료로 알린 구독 endpoint 목록 |
| `daemon.lock` | 상태 디렉터리당 Guard 하나를 보장하는 잠금 |

### SQLite 이력과 시점 조회

자동 마이그레이션은 Guard의 쓰기 경로에서 수행합니다. 웹 조회는 소유자 권한으로 기존 DB를 읽기 전용으로 엽니다.

- `resource_samples`는 WSL 수치, `host_memory`·`gpu_summary` 요약, 메모리 외 CPU·I/O PSI some, 표본 간격 `cadence`, 부팅 경계 `boot_ref`, Windows 수집 상태 `host_status`, 세션 수 `session_count`, 종류별 `events`와 상위 `mcp_groups` 요약(최대 64개)을 저장합니다. MCP 그룹의 필드명은 `mcp_groups_json`의 `columns`에 한 번만 기록하고 `rows`에 값을 담습니다. 표본이 재전송되어도 같은 시각의 최초 원본과 집계를 유지합니다. 디스크 용량은 `disk_samples`에 별도로 기록합니다.
- `session_samples`의 새 키는 `id:`와 부팅 ID·UID·PID·시작 tick을 조합한 신원 해시입니다. 신원 확인 실패 시 표본마다 별도 키를 씁니다. 구형 분 단위 키는 읽을 수 있으나 세션별 직전 증감 계산에서 제외합니다. `rss_kib`, `swap_kib`, `mcp_count` 외에 `cpu_percent`, `process_count`, `mcp_rss_kib`를 기록합니다. 예전 표본에서 없는 값은 미관측입니다.
- `session_hours`는 세션별 시간당 합·최고치·유효 표본 수·최초와 마지막 관측을 저장합니다. 온전한 시간만 합산하고 양 끝은 원본에서 읽습니다. SQLite 트리거가 구버전 Guard로 되돌아간 동안의 원본 추가도 집계에 포함합니다. 같은 시각·세션을 교체하면 기존 집계가 무효화되어, 다음 시작 때 전체 집계를 재생성하기 전까지는 원본을 읽습니다. `project_bucket_5m`은 프로젝트별 RSS, `session_rollup`은 세션별 최고치 조회용입니다.
- `incident_samples`는 새 조건 또는 OOM 발생 전후 최대 120초의 요약을 담습니다. 최근 표본과 같은 크기 제한에 세션 최대 64개, MCP 최대 16개입니다. 보존 기간과 최신 1,536개 한도를 함께 적용합니다. 보존 기간을 줄이거나 상한에 도달하면 오래된 표본부터 지웁니다.
- 컨트롤러 DB의 `service_memory`는 실행 단위를 판별할 수 있으면 `generation` 해시도 저장합니다. 세대가 바뀌면 추세 계산을 새로 시작합니다.

`GET /api/history`에서 SQLite 집계의 `bucket_start`·`bucket_end`는 첫·마지막 관측 시각입니다. `timestamp`는 마지막 표본 시각이고, 지표별 `bounds`에 `min`, `min_at`, `max`, `max_at`이 있습니다. `gap_before`가 참이면 `gap_reason`은 수집 공백(`interval`) 또는 부팅 경계(`boot`)입니다. 구형 JSONL 집계인 `legacy_aggregate`는 실제 극값 시각을 제공하지 않습니다. `events`의 각 종류는 관측 시각 `at`을 유지하며 OOM 카운터 증가량을 알면 `increase`를 포함합니다. `range=10m`은 최근 버퍼를 사용합니다.

`GET /api/history/detail`은 유한한 Unix 초 단위 시각으로 다음 두 요청만 받습니다. 중복 키나 추가 인자는 거부합니다.

- `at` 하나를 주면 정기 이력·최근 버퍼·사건 표본 중 가장 가까운 실제 표본을 찾습니다. 허용 거리(표본 주기)를 벗어나면 `gap`, 원본이 없으면 `unavailable`입니다. `previous_at`·`next_at`으로 이웃 표본을 탐색합니다. `captures`는 인접한 사건 표본 시각입니다.
- `start`와 `end`를 주면 양 끝을 포함한 최대 14일의 정기 표본에서 세션별 평균·최고 RSS와 관측 범위를 계산합니다. 평균은 유효 표본 수로 가중하고, 관측 범위는 최초와 마지막 관측의 차이입니다. `peak_at`은 구간 안에서 세션 최고 RSS를 처음 관측한 Unix 시각이며 RSS가 전부 결측이면 null입니다. 시점은 RSS, 구간은 최고 RSS 순으로 세션을 최대 100개까지 반환합니다. 일부만 제공할 때는 `truncated`로 알립니다.

응답에는 종료 조치용 신원이나 토큰이 없습니다. 과거 PID만으로 현재 대상에 조치할 수 없습니다.

## root 공유 디렉터리

`/var/lib/wrg-shared`입니다. root만 쓰고 Guard는 읽기만 합니다. 컨트롤러가 쓰는 파일은 0640, root:소유자 그룹이고 `dashboard.json`은 설치기가 씁니다.

| 파일 | 내용 |
|---|---|
| `alert-snooze.json` | 재알림 일시 정지: `until`, `actor`, `created_at` |
| `config-request.json` | 웹의 숫자 설정 변경 요청 한 건: `id`, `key`, `value`, `actor`, `requested_at`, `interval_seconds` |
| `incident-decisions.json` | 사건 `id`별 대응: `choice`(`acknowledge`·`defer`·`resume`), `at`, `until`, `severity`, `revision`, `actor` |
| `push-vapid.json`, `push-subscriptions.json` | 웹 푸시 키와 구독 |
| `dashboard.json` | 알림 링크에 쓰는 대시보드 `origin` |
| `service-leaks.json` | 컨트롤러가 탐지한 등록 서비스 메모리 지속 증가 목록(Guard가 읽어 누수 경보 사건 생성) |
| `launch/` | 시작 절차가 연결된 Compose 프로젝트의 자동 실행 플래그 |

## 컨트롤러 소켓

`/run/wrg-services/control.sock`입니다. 요청은 JSON 한 줄(32 KiB 이하)이고 응답도 JSON 한 줄입니다. 접속자의 UID가 root·등록 소유자·웹 계정일 때만 처리합니다.

```text
요청  {"op": "<연산>", ...}
응답  {"ok": true, "data": ...}
      {"ok": false, "error": "<문구>"}
      {"ok": false, "error": "<문구>", "code": "<정해진 코드>"}   정해진 코드가 있는 오류만
```

요청에는 연산 이름과 범위가 정해진 값만 들어갑니다. 명령문·경로·유닛 내용은 받지 않습니다.

| 종류 | 연산 |
|---|---|
| 조회 | `list`, `discover`, `monitor`, `summary`, `history`, `history-detail`, `attribution`, `session-history`, `alerts`, `incidents`, `target-detail`, `disks`, `docker-df`, `service-memory`, `settings`, `simulate`, `config-request`, `audit`, `logs`, `push-key`, `push-status`, `push-devices`, `action-status`, `support-bundle` |
| 변경 | `register`, `service-update`, `action`, `restore`, `snooze`, `incident-decision`, `config-change`, `config-batch`, `push-subscribe`, `push-unsubscribe`, `push-delete`, `push-test`, `push-test-device`, `action-preview`, `action-execute`, `action-escalate`, `kill`, `kill-stale` |

변경 연산은 감사 기록(`/var/lib/wrg-services/controller.db`, 구형 `/var/lib/wrg-services/audit.jsonl` 자동 임포트·백업 보존)에 식별자와 결과만 남깁니다. `push-key`는 조회지만 첫 호출 때 푸시 키를 만듭니다. 웹 계정의 요청 중 `kill`·`kill-stale`·`restore`와, Tailscale 서비스를 끄거나 다시 시작하는 `action`은 거부합니다.
