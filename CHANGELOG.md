# 변경 기록

## 0.5.2 — 2027-01-01

- Windows 에이전트가 시스템 커밋 사용량·한도·부팅 이후 최고치를 직접 읽고, 프로세스별 전용 작업 집합과 전체 작업 집합을 따로 제공합니다. 구형 에이전트의 추정값과 PowerShell 폴백, 실패·미관측 상태를 구분합니다.
- 차트에서 극값의 실제 시각을 고정하고 당시 세션·프로젝트·MCP 점유와 직전 증감을 조회할 수 있습니다. 구간을 선택하면 세션별 평균·최고 RSS와 관측 범위를 표시합니다. OOM·메모리 압력·디스크 사건을 구분하고, 관측 공백을 끊고, 상위 프로젝트 7개와 나머지 합계를 모두 표시합니다.
- SQLite에 세션 신원·CPU·프로세스 수·MCP 트리 RSS 및 시간별 집계를 추가했습니다. 최근 10분 표본과 선택적인 사건 전후 2분 보존을 지원합니다. 중복 표본, 부팅 경계, 프로젝트 합계와 불완전한 구간을 처리합니다.
- 서비스 메모리 증가 판정에 실행 단위와 시간대별 최저치·추세를 반영했습니다. 세션과 하위 프로세스·MCP·FD 증가, 부모 종료 후 잔존 후보는 관찰용으로 제공합니다.
- 브라우저별 관심 대상, 목록 순서 고정, RSS 트리맵, 시간대별 압력·경보 히트맵과 모바일 시점 상세를 추가했습니다. 단위 검사에서 실제 Windows 알림 큐와 하트비트 파일을 격리했습니다.
- 휴대폰에서 가장 큰 세션과 직전 증감을 먼저 보여 주고, 구간 극값과 선택 시점 수치를 구별합니다. 최고 RSS를 누르면 실제 관측 시각을 열고, 좁은 화면에서도 히트맵의 모든 시간과 경보 사유를 보여 줍니다.
- 이전 버전으로 돌아간 동안 추가된 세션 표본도 재업데이트 후 구간 통계에 포함합니다.
- 공식 압축본에 브라우저로 검사한 대시보드와 의존성 고지를 포함합니다. 별도 빌드로 파일 목록이 바뀌어 웹 설치가 실패하던 문제를 해결했습니다.
- 프론트엔드 빌드 도구의 `css-select` 5가 사용하는 `domutils`를 4.1.2로 갱신했습니다. 소스 빌드에는 Node 20.19 이상이 필요합니다.

## 0.5.1 — 2026-12-22

- **운영 버그 수정**:
  - `OwnerHistoryDB.prune_storage(vacuum=True)`(`wrg storage prune --confirm`)가 새 CLI 프로세스에서 `_ensure_ready()` 직후 암묵적 트랜잭션을 커밋·autocommit 전환하지 않고 `VACUUM`을 호출해 `sqlite3.OperationalError: cannot VACUUM from within a transaction`이 발생하던 문제를 수정했습니다.
  - `stabilize_recovery()`가 회복 확인 대기 중 생성하는 `Evaluation`에 `memory_diagnosis`를 보존하도록 수정해 회복 대기 구간에서도 Windows↔WSL 캐시 기아 진단이 정상 표시됩니다.
- **프론트엔드 개발 의존성 보안 패치**:
  - `frontend/package.json`의 `pnpm.overrides`로 `css-what`을 `>=8.1.0`으로 고정해 Dependabot 알림(`CVE-2026-141400`, `CVE-2026-141401` 등 `css-what <8.1.0` moderate 취약점)을 해소했습니다(빌드 도구 전용 의존성).

## 0.5.0 — 2026-12-22

- **Gmail 과다 알림 방지 파이프라인 및 정확도 개선**:
  - 기본 Warning 라우팅을 실시간 채널(`alert_routing_warning = "push,windows_toast,discord,webhook"`)로 설정해 Gmail은 Critical 사건 위주로 수신합니다.
  - Gmail 전용 가드레일을 추가했습니다: 5분 버스트 병합 요약(`email_burst_window_seconds = 300`), 야간 보류 후 아침 요약 및 긴급(OOM·WSL RAM) 돌파(`email_quiet_mode = "defer_except_emergency"`), 일일 발송 상한(`email_daily_limit = 6`), Gmail 회복 메일 기본 비활성화(`email_recovery_notifications = false`), Critical Gmail 재알림 분리(`email_critical_reminder_seconds = 7200`).
  - `host_ram` 경보에 Windows 커밋 사용률 복합 게이트(`host_ram_pressure_commit_percent = 80.0`)와 극한 물리 RAM 하한 예외(`host_ram_critical_floor_gib = 0.5`)를 적용해 정상 WSL/Windows 파일 캐시 점유로 인한 오경보를 제거했습니다.
  - Critical 하강 히스테리시스(`critical_downgrade_sustain_seconds = 120`)와 재상승 쿨다운(`escalation_cooldown_seconds = 7200`)으로 임계 경계 플래핑을 차단했습니다.
  - `notified_keys` 회복 알림 누락 버그, 주간 리포트와 대시보드 7일 사건 수 불일치(`incidents.json` 단일 원천 통일 + 호스트/GPU 통계 추가), `_StreamHub` 유휴 스냅샷 잔존 및 로그 스트림 suffix-prefix 중복 제거를 수정했습니다.
  - 실제 14일 `history.db` 사본(20,136표본) 시뮬레이션 기준 예상 Gmail 266통(일평균 19.0통, 피크 47통) → 7통(일평균 0.5통, 피크 3통, **-97.4%**)으로 감소했습니다.
- **Windows Go 동반 에이전트(`wrg-host-agent.exe` 0.5.0) 및 브리지 개선**:
  - `NtQuerySystemInformation`(`SystemProcessInformation`) 기반으로 권한 제한 없이 SYSTEM/PPL `vmmemWSL` 메모리를 관측하고, `SystemPagefileInformation`으로 정확한 페이지파일 사용량·피크를 수집하며 GPU 조회에 60초 TTL 캐시를 추가했습니다.
  - WSL interop(`UtilAcceptVsock` / `Invalid argument`) 오류를 우회하는 네이티브 파일 큐 토스트 릴레이(`toast-queue/`, 에이전트 ≥ 0.5.0 시 자동 사용, 구버전 시 PowerShell 폴백)와 설정 가능한 `toast_app_id`를 추가했습니다.
  - `hostbridge.py`에 60초 에이전트 경로 캐시·distro 캐시·`mtime_ns` 기반 스냅샷 캐시를 도입해 캐시 히트 시 호스트 조회를 13.4ms → 0.88ms로 단축했습니다.
- **SQLite 롤업·스토리지 정리·폴링 최적화 (로드맵 S4 완료)**:
  - `DeliveryWorker`를 조건 변수 기반 이벤트 구동(유휴 시 60초 대기, `LEDGER_STAMP_SECONDS = 3600`)으로 전환해 유휴 fsync와 CPU 사용량을 대폭 절감했습니다.
  - `history.db`에 5분 프로젝트 버킷(`project_bucket_5m`, `bucket_5m_meta`)·`session_rollup`·`idx_resource_samples_sev_ts`와 1회 자동 백필·6시간 주기 `incremental_vacuum(256)`을 추가해 14일 사본 기준 `attribution` 480.1ms → 16.4ms(29.3×), `session_history(7d)` 189.0ms → 2.0ms(94.0×), `alert_episodes(14d)` 355.3ms → 70.0ms(5.1×)로 개선했습니다.
  - 라이브 `systemctl show` 일괄 호출(`Controller.unit_states`, 10유닛 75.6ms → 22.3ms), `/proc` raw 바이너리 읽기 및 문자열 prefix 프로젝트 매칭, `os.sysconf("SC_PAGE_SIZE")` 동적 페이지 크기를 적용했습니다.
- **신규 기능 5종 및 프론트엔드 개선**:
  - **14일 실측 임계값·Gmail 시뮬레이터**: `wrg alerts simulate [--days N] [--set KEY=VAL ...]` CLI, `POST /api/settings/simulate` API, 웹 설정 화면 미리보기 패널을 추가했습니다.
  - **Windows↔WSL 캐시 기아 상관 진단**: `wrg status` 및 웹 개요 배너에서 Windows 가용 RAM 저하·낮은 Commit%·여유 WSL RAM 조합을 자동 진단하고 `.wslconfig` 조치를 안내합니다.
  - **안전한 레거시 저장소 정리**: `wrg storage prune [--confirm] [--no-vacuum] [--json]`으로 SQLite 이관이 확인된 구형 JSONL 파일 정리 및 `auto_vacuum=INCREMENTAL` + `VACUUM` 압축을 제공합니다(사본 실측 195.3 MiB → 53.4 MiB, -72.6%).
  - **`pi`/`omp` 에이전트 탐지**: `omp`, `pi`, `@mariozechner/pi-coding-agent` 세션을 자동 분류합니다.
  - **웹 알림 채널 라우팅 태그 선택기 & UI 수정**: `alert_routing_warning`/`critical` 태그 토글(웹에서 활성 채널 최소 1개 유지 강제), `email_quiet_mode` 선택기, `interval_seconds` 비례 설정 폴링, GPU+디스크 동시 KPI 표시, 설정 임계값 기반 PSI 배지, 차트 스마트 Y축 스케일 및 오프스크린 임계 표시, 실제 Windows VHDX 경로 자동 채움, 서비스 메모리 피크 상위 6개 정렬을 적용했습니다(번들 gzip 43.32 KiB).

## 0.4.2 — 2026-12-15

- **프론트엔드·백엔드 계약 버그 및 UX 수정**:
  - `HISTORY_RANGES`에 `1h`·`12h` 구간을 추가해 타임라인 모든 범위 버튼이 정상 동작하도록 수정했습니다.
  - 타임라인 7일 원인 집계(`reasons_7d`)가 `episodes` 필드를 읽도록 수정해 `NaN건` 표시를 없앴고, 진행 중 사건(`state !== 'resolved'`)과 해소 사건을 정확히 분리했습니다.
  - 사건 상세(`#incident`)의 채널별 전송 현황이 `incident.delivery.destinations`를 정확히 읽도록 수정하고, `resolving`·`unknown`·`recovery_unconfirmed` 상태 배지와 조치 상세(`#action`) 1.5초 자동 폴링을 복구했습니다.
  - 웹 푸시·Service Worker 알림 링크를 `#timeline?tab=incidents`로 갱신하고, `POST` 요청 403 시 `/api/bootstrap` 1회 자동 CSRF 재발급 및 슬라이딩 세션 갱신(CSRF 토큰 보존)을 추가했습니다.
  - Vite 해시 정적 자산에 `Cache-Control: private, max-age=31536000, immutable`을 적용했습니다.
- **보안 경계 강화**:
  - 설정 즉시 반영 `SIGHUP` 신호 전송 시 `pidfd_open` + 시작 시각 + 소유자 UID 검증(`signal_verified_sighup`)을 적용하고 root에서 소유자 권한 강등 후 신호를 보냅니다.
  - 컨트롤러 소켓 핸들러와 SSE 스트림에서 내부 예외(`OSError`, `ValueError`, `TimeoutExpired` 등)가 클라이언트로 원문 노출되지 않도록 마스킹하고, 실패한 `action-*`·`incident-decision` 호출도 감사 로그에 기록합니다.
  - `actions.py` `escalate()` 호출 시 `execution_owner`가 영속화되도록 수정했습니다.
- **Windows Go 동반 에이전트(`wrg-host-agent.exe`) 기능 완성 및 복원력**:
  - Win32 레지스트리(`advapi32.dll`)로 `HKCU\...\Lxss` 배포판 경로(`ext4.vhdx` 자동 탐지)와 `OS.Build`, `GlobalMemoryStatusEx` 기반 페이지파일 지표를 수집합니다.
  - `wsl.exe`·Windows 토스트 PowerShell 호출에도 `CREATE_NO_WINDOW`를 적용해 콘솔 창 팝업을 완전히 제거했습니다.
  - `agent-config.json` 변경 시 재시작 없이 라이브 리로드하고, 데몬 모드 초기 수집 실패 시 종료 대신 로그 후 재시도하며, 원자적 스냅샷 교체 재시도·미래 타임스탬프 방어·Windows 앞선 시계 오차(최대 30초) 허용을 추가했습니다.
  - 신선한 Windows Go 에이전트 GPU 지표를 WSL `daemon.sample()`과 `history.db`가 직접 재사용해 중복 `nvidia-smi` 호출을 줄였습니다.
- **성능·동시성·안정성 개선**:
  - SQLite `query_history`에 SQL `GROUP BY` 버킷 집계와 `query_attribution` 고속 경로를 도입해 14일(20,160행) 이력 조회를 약 14배(326ms → 23ms) 단축하고, `history.db` 스키마 준비 캐시와 구형 WAL → DELETE 체크포인트 정리를 적용했습니다.
  - `/proc` 스캔을 `os.scandir` UID 사전 필터로 최적화해 표본당 스캔 시간을 약 75%(61ms → 15ms) 단축했습니다.
  - 멀티탭 SSE 공유 팬아웃 허브(`_StreamHub`)와 백그라운드 탭(`document.hidden`) SSE 일시 중지, 로그 스트림 중복 제거(`deque` + 1초 오버랩), 컨트롤러 스레드 잠금(`_state_lock`)·느린 조회 전용 워커 분리·`SIGTERM`/`SIGINT` 우아한 종료를 적용했습니다.
  - 손상된 `delivery.json` 자동 격리(`delivery.damaged-*.json`) 및 설정 변경 시 `DeliveryWorker` 동적 반영을 추가했습니다.
- **신규 기능 6종**:
  - **서비스 메모리 누수 경보 파이프라인**: 컨트롤러가 탐지한 지속 메모리 증가를 `service-leaks.json`으로 전달해 Guard가 `warning.service_leak.<id>` 경보 사건을 생성합니다.
  - **심각도별 알림 채널 라우팅**: `alert_routing_warning`·`alert_routing_critical` 설정으로 Warning/Critical별 발송 채널을 분리합니다.
  - **Docker 컨테이너 리소스·재시작·헬스체크 진단**: 서비스 카드에서 컨테이너별 메모리·재시작 횟수·최근 실패 헬스체크 로그(최대 3줄, 마스킹)를 표시합니다.
  - **민감정보 마스킹 진단 번들**: `wrg support-bundle [--output path]`(0600) 및 `GET /api/support-bundle`·설정 화면 **진단** 탭 다운로드를 제공합니다.
  - **VHDX 정리 가이드 & `.wslconfig` 최적화 진단**: 저장 공간 화면에 일일 증감량·임계 도달 예상일·VHDX 회수 가능량·복사 가능한 정리 명령과 `.wslconfig` 진단을 표시합니다.
  - **데스크톱 키보드 단축키 & 푸시 1시간 보류 빠른 조치**: `1`–`6` 화면 전환, `/` 검색, `r` 새로고침, `?` 도움말 모달과 PWA 푸시 알림에서 바로 1시간 보류하는 빠른 조치를 지원합니다.
- **유지보수성·테스트·문서 정비**:
  - `webapp.create_app`과 `daemon.sample`을 모듈화해 순환 복잡도와 함수 길이를 대폭 낮췄습니다.
  - Node 기본 테스트 러너 기반 프론트엔드 단위·백엔드 계약 테스트(`frontend/tests/frontend.test.mjs`, 13건)를 CI에 추가하고, Python·Go 단위 테스트와 브라우저 fixture 계약을 보강했습니다.
  - 개발 의존성 `filelock`을 `4.2.10` → `4.6.1`로 갱신해 `pip-audit` 취약점 30건을 해소했습니다(운영 웹 의존성 변경 없음).

## 0.4.1 — 2026-12-03

- Windows 호스트 에이전트가 GPU 상태를 조회할 때 `nvidia-smi.exe`의 콘솔 창이 열려 입력 포커스를 가져가던 문제를 수정했습니다.

- Windows PowerShell이 UTF-8 BOM을 붙여 저장한 기존 설정도 읽습니다. 잘못된 설정은 로그에 남기고 기본값 전체를 적용합니다.
- GPU가 `NaN`이나 무한대를 반환하면 해당 지표만 미제공으로 기록해 나머지 호스트 스냅샷을 보존합니다.
- Windows 설치기는 예약 작업을 시작한 뒤 새 스냅샷을 확인하며, 30초 안에 확인할 수 없으면 실패를 반환합니다.
- 시스템 guard의 Windows 하트비트 기록 경로와 읽기 전용 서비스의 이력 DB 조회를 수정하고 대시보드가 두 GPU 수집기의 필드명을 모두 읽도록 했습니다.

## 0.4.0 — 2026-11-30

- **프론트엔드 전면 재설계(Preact + `@preact/signals` + TypeScript + Vite)**: 기존 단일 파일 JS/CSS를 6개 통합 도메인(`#overview`·`#workloads`·`#services`·`#storage`·`#timeline`·`#settings`)과 56px 슬림 단일 헤더·모바일 하단 탭 바로 개편했습니다. 기존 해시 URL(`#top`·`#sessions`·`#mcp`·`#disks`·`#history`·`#alerts`·`#audit`)은 자동으로 새 경로로 리다이렉트합니다. 인라인 `style=` 없는 엄격한 CSP(`style-src 'self'; script-src 'self'`)를 유지하며 라이트·다크·웜·시스템 테마와 모바일 390px 레이아웃을 검수했습니다.
- **시계열 그래프 및 조사 화면 강화**: 가용 RAM(WSL+Windows 호스트 겹쳐보기)·PSI·Swap·GPU·프로젝트별 메모리 점유 그래프가 동일한 X축 시간 도메인·동기화 크로스헤어·Warning/Critical 기준 점선·15% Y축 여유 공간·드래그 확대를 지원합니다. 대상 상세(`#target`)에 구성 실행 파일과 하위 프로세스 트리(RSS 상위 32개)를 추가했고, SIGTERM 이후 남아 있는 검증된 프로세스에 대한 2단계 확인 강제 종료(`SIGKILL`, `action-escalate`)를 추가했습니다.
- **Starlette + uvicorn 순수 ASGI 웹 런타임**: Flask + Gunicorn을 Starlette + uvicorn으로 전환하고 비동기 Unix 소켓 IPC(`async_request_control`)를 도입했습니다. 2슬롯/50초 제한 없는 멀티탭 SSE(`/api/stream?metrics=1`)와 컨테이너 선택 가능한 실시간 로그 스트리밍(`/api/services/{id}/logs/stream`)을 지원합니다. 로컬 `/healthz`는 전용 최소 loopback 앱으로 격리하고 대시보드는 0700 Unix 소켓만 허용합니다.
- **하이브리드 SQLite WAL 저장소 및 상주 `owner-worker`**: 시계열 이력(`history.db`: 자원·호스트/GPU 수치 요약·세션·디스크)과 컨트롤러 기록(`controller.db`: 서비스 메모리·감사 로그)을 Python 표준 라이브러리 `sqlite3` WAL 모드로 전환했습니다. 첫 실행 시 기존 `history-*.jsonl`·`disk-history-*.jsonl`·`service-memory-*.jsonl`·`audit.jsonl`을 1회 자동 임포트하며 원본은 백업으로 보존합니다. `owner-worker`는 호출마다 프로세스를 띄우던 방식에서 권한 강등 상주 프로세스(`ResidentOwnerWorker`)로 전환했습니다.
- **확장된 웹 제어 경계**: 여러 임계값·야간 억제(`alert_quiet_hours`)·주간 리포트(`weekly_report_*`)·드라이브별 기준(`[disk_thresholds.<문자>]`)을 한 번에 편집해 `SIGHUP`으로 즉시 반영하는 일괄 설정(`config-batch`), 서비스 이름·URL 수정(`service-update`), 푸시 기기 목록 조회·개별 테스트·개별 삭제(`push-devices`·`push-test-device`·`push-delete`, 원시 endpoint/키 비노출)를 추가했습니다. 알림 채널 끄기, 호스트 경보 `0` 비활성화, Tailscale 중지는 계속 터미널 전용으로 제한합니다.
- **경보 정책 단일화 및 N10/N11 해결**: 구형 `notify=True` 경로와 `wrg once --notify`를 제거하고 `Incidents` 중심으로 단일화했습니다(7일 원인 집계 `reasons_7d`, 30분/1시간/4시간/8시간 유예). Critical 기준 부근 재상승 억제(N10 히스테리시스 + `critical_reminder_seconds` 내 재상승 억제)와 Windows 호스트 관측 불가 10분 지속 경보(N11)를 추가했습니다.
- **Windows 네이티브 Go 동반 에이전트(`wrg-host-agent.exe`) 및 WSL 감시기(N6)**: 외부 의존성 없는 Go 단일 바이너리가 Win32 API(`GlobalMemoryStatusEx`·`GetDiskFreeSpaceExW`·`Toolhelp32`·`GetProcessMemoryInfo`)로 호스트 스냅샷을 15초마다 기록합니다. `hostbridge.py`는 신선한 에이전트 스냅샷을 우선 읽어 PowerShell 기동 비용을 없애고, 미설치/오래된 경우 기존 PowerShell 경로로 자동 폴백합니다. WSL `wsl-heartbeat.json`이 일정 시간 끊기면(절전·재개 유예 적용) Windows 토스트 및 선택적 Discord/Webhook 알림을 보냅니다(`windows-agent/install-windows.ps1` 제공).

## 0.3.0 — 2026-11-16

- 값을 지금 읽을 수 없는 경보(연결이 끊긴 드라이브, 응답하지 않는 Windows)는 Critical이어도 Warning 재알림 간격으로만 다시 알립니다. 이전에는 같은 옛 값을 Critical 간격(기본 15분)마다 반복했습니다. 다시 읽을 수 있게 되면 바로 알리고 원래 간격으로 돌아갑니다.
- Windows 호스트의 가용 RAM과 커밋 사용률에 경보를 추가했습니다. 기본값은 가용 RAM 2 GiB 이하 Warning·1 GiB 이하 Critical, 커밋 90% 이상 Warning·97% 이상 Critical이며, 실제 관측 사이로 120초 이상(기본 주기에서 연속 세 번) 이어져야 발생합니다. WSL 재시작을 넘어 같은 경보로 이어지고, 호스트를 관측하지 못하거나 해당 값을 얻지 못하는 동안에는 회복으로 처리하지 않습니다. `wrg config set`에서 0으로 끌 수 있습니다.
- CPU·IO 압력(PSI)과 GPU 메모리를 수집해 웹 개요와 `wrg status`에 표시합니다. 표시 전용이며 경보에는 쓰지 않습니다. GPU 값은 호스트 상태와 같은 주기로 `nvidia-smi`에서 읽고 이력에는 기록하지 않습니다.
- 7일·14일 이력, 프로젝트별 메모리, 세션 이력 조회가 빨라졌습니다. Guard가 지난 날짜의 집계 파일(`rollup-*.jsonl`)을 하루에 하나씩 만들어 두고, 조회는 오늘 치만 원본을 읽습니다. 실제 14일 이력으로 잰 값은 이력 5.6초 → 0.8초, 세션 이력 3.0초 → 0.35초입니다. 업데이트 뒤 처음에는 지난 날짜를 이력 기록 주기마다 하루씩 집계합니다.
- 경보 사건 기록에 필드가 빠진 행이나 읽을 수 없는 내용이 있어도 경보가 멈추지 않습니다. Guard가 손상된 부분을 `incidents.damaged-*.json`으로 따로 보관하고 나머지로 계속 동작합니다. 이후 버전이 쓴 기록은 이전처럼 건드리지 않습니다.
- 디스크 경보가 WSL 가상 디스크(VHDX)가 있는 드라이브에서 나면, 그리고 VHDX가 그 드라이브 사용량의 30% 이상이면, VHDX의 비중과 정리로 돌려받을 수 있는 용량을 경보 본문과 상세 화면에 표시합니다. 디스크 경보의 제목은 `디스크 여유 부족 · E:`처럼 드라이브를 가리킵니다.
- 저장 공간 화면의 WSL 항목에, VHDX가 있는 드라이브의 여유가 WSL 내부 여유보다 작으면 실제로 쓸 수 있는 한도를 함께 표시합니다.
- 디스크 경보에 절대 용량 하한(`warning_disk_free_gib`, `critical_disk_free_gib`)과 드라이브별 기준(`[disk_thresholds.<문자>]`)을 추가했습니다. 기본값은 이전과 같은 비율 기준입니다. 예측과 화면·CLI의 기준 설명도 드라이브별 기준을 따릅니다.
- `disk_drives`에서 뺀 드라이브의 경보가 미확인 상태로 계속 남지 않고, 회복 알림 없이 "감시 종료 · 회복 미확인"으로 닫힙니다. 관측으로 확인하지 못한 종료는 화면에서도 해소로 표시하지 않습니다.
- Windows 호스트 상태를 수집해 웹 개요에 표시합니다. 물리 메모리 여유, 커밋 사용량, 페이지 파일, WSL VM 점유, `.wslconfig` 한도, 배포판 상태, 고정 볼륨 전체(WSL에 마운트되지 않은 볼륨 포함)입니다. `wrg status`에는 물리 메모리 여유와 커밋 사용량이 나옵니다. 볼륨·배포판·`.wslconfig` 값은 표시 전용입니다.
- Windows 호출을 `hostbridge.py` 하나로 모았습니다. 호스트 조회는 고정된 읽기 전용 스크립트이고, 시간 제한과 단일 실행을 적용하며, 실패하면 마지막 관측값과 사유를 함께 표시하고 재시도 간격을 늘립니다. PowerShell은 마운트된 C: 드라이브에서 찾으므로 Windows 드라이브의 마운트 경로를 바꿔도 동작합니다.
- 호스트 상태 수집 주기 기본값을 300초에서 60초로 바꿨습니다(`host_memory_refresh_seconds`). 주기마다 PowerShell을 한 번 실행하며, 실측으로 한 번에 1~3초가 걸렸습니다. 이력 파일에는 호스트 값과 VHDX 경로를 기록하지 않습니다.
- `wsl_vhd_path`를 비워 두면 Windows가 알려 준 현재 배포판 위치의 `ext4.vhdx`를 사용합니다. `wrg doctor`는 실제 조회 결과로 interop과 `.wslconfig`를 확인합니다.
- Guard가 표본을 마칠 때마다 systemd에 생존 신호를 보냅니다. 표본 수집이 180초 넘게 멈추면 systemd가 Guard를 다시 시작합니다. 유닛은 `Type=notify`로 바뀌므로 코드와 유닛을 설치기로 함께 업데이트하세요.
- 주간 리포트는 지정한 요일·시각에 PC가 꺼져 있었더라도 같은 주 안에 다시 켜지면 한 번 보냅니다. 발송 전에 시도를 기록하고, 명확한 실패는 한 시간 간격으로 최대 세 번까지 다시 시도합니다. 리포트 기록이 없는 첫 주에는 보내지 않습니다.
- 상태·사건·전달 기록·설정·공유 파일을 하나의 저장 경로로 통일해 모두 디스크 반영 뒤 교체합니다. 푸시 만료 목록도 쓰다 만 상태로 읽히지 않습니다.
- 구성요소 사이의 파일 형식과 컨트롤러 요청을 `docs/data-formats.md`에 문서화했습니다. `state.json`에 `version`을 추가했고, 이후 버전이 추가한 자원 필드가 있어도 이전 표본을 그대로 읽습니다.

## 0.2.5 — 2026-11-15

- 개발 의존성 감사에서 발견된 filelock의 알려진 취약점 13건을 해결하도록 filelock을 4.2.10으로 갱신했습니다. 검사 도구 전용이며 운영 웹 의존성은 바뀌지 않습니다.
- 알림 전송이 실패하거나 접수 여부를 확인하지 못하면 원인을 경보 상세와 Guard 로그에 남깁니다. 수신 주소와 비밀값은 포함하지 않습니다. 관측으로 확정되지 않은 회복은 전달 기록이 뒤처져 있어도 알리지 않습니다.
- Windows 알림 경로가 응답하지 않아도 Gmail·푸시 등 다른 채널의 전송이 멈추지 않습니다. 응답하지 않은 Windows 알림은 접수 여부 미확인으로 기록하고, 그동안 시도하지 못한 Windows 알림은 재시도합니다.
- WSL을 다시 시작해도 지속 중인 디스크 경보가 새 경보로 다시 열리거나 회복으로 잘못 알려지지 않습니다. 이전 버전의 디스크 경보 기록은 처음 실행할 때 이어서 사용하며, 같은 드라이브의 중복 기록은 하나로 합칩니다. 이 버전에서 0.2.4 이하로 되돌리면 지속 중인 디스크 경보가 한 번 다시 열리고 회복 알림이 한 번 잘못 나갈 수 있습니다.
- 날짜별 작업 기록 문서(`workthrough/`)를 제거했습니다. 이력은 Git과 이 변경 기록에서, 예정 작업과 미해결 항목은 `docs/roadmap.md`에서 관리합니다. 배포 압축본에도 더 이상 포함하지 않습니다.
- 부팅 복구를 `wrg-services-restore.service` 하나로 통합했습니다. Docker 준비 지연을 기다리고, 컨테이너가 없는 자동 실행 프로젝트와 healthcheck 미통과를 실패로 보고하며, 일부 실패가 다른 프로젝트의 복구를 막지 않습니다.
- 소유자 `<프로젝트>-startup.service`가 있는 Compose 프로젝트는 그 unit을 시작 절차로 사용합니다. 실행 조건 drop-in으로 자동 실행 끄기와 중지가 사용자 manager 시작·timer 의존성에 우회되지 않게 합니다.
- 실제로 설치·호출되지 않던 `devbox-wsl-service-recovery` 호환 진입점과 비활성화 함수를 제거했습니다.

## 0.2.4 — 2026-10-23

- Windows 호스트 메모리 조회의 실행 파일 확인까지 시간 제한에 포함해 감시 루프 정지를 막고 중복 조회를 제한했습니다.
- HTTP 프로토콜 오류를 서비스별로 격리하고 오래되거나 이전 실행의 검사 결과를 미확인으로 표시합니다. 관리 창도 실패와 미확인을 구분합니다.
- 회복 알림은 정상 관측이 연속 30분 이어진 뒤 확정합니다. 미관측·수집 공백·시계 역행·재초과 대기에서는 확인을 다시 시작하며, 위험도 하락은 기존 보류와 재알림 시각을 유지합니다.
- 정기 이메일의 시도·성공·실패·접수 미확인을 상태 요약에 반영합니다. 다음 슬롯의 실패나 발송 조건 미충족 뒤에도 마지막 성공 시각을 보존합니다.
- 화면의 관측 신선도를 서버와 같은 수집 주기 기준으로 판정하고, 카드 크기 검사가 분리된 DOM을 측정하던 간헐 실패를 수정했습니다.
- 배포 압축본에 Paseo 안내와 최신 작업 기록을 포함하고, 동봉 Markdown의 상대 링크 누락을 검증합니다.

## 0.2.3 — 2026-10-22

- 개발 의존성 감사에서 발견된 `PYSEC-2026-4320`을 해결하도록 certifi를 2026.10.19로 갱신했습니다.

- Paseo를 기존 서비스 관리에 등록할 수 있도록 영구 systemd 유닛 예제와 연결 상태 검사를 추가했습니다. HTTP·로컬 WebSocket·암호화 릴레이 응답을 따로 표시하며, 꺼짐·실패·미확인·오래된 결과를 구분합니다.
- Paseo의 자동 재시작 횟수와 하위 작업 중단 영향을 표시합니다. 연결 검사는 기존 대화와 별도 클라이언트를 사용하며 서비스 재시작이나 대화 전송을 수행하지 않습니다.
- 모바일 서비스 카드에서 상태 배지나 메모리 표시가 이름 영역을 0px로 밀어내던 문제를 수정했습니다. 서비스명·상태·자동 실행·메모리를 독립된 행으로 표시하고 PC의 상태 배지도 줄바꿈합니다.
- 320px·390px·768px에서 서비스명과 모든 셀의 실제 표시 영역을 검사하고, 격리된 Paseo 유닛의 비정상 종료 복구와 수동 중지를 검증합니다.

## 0.2.2 — 2026-10-19

- 기준값 부근에서 해소와 재발을 반복하는 경보를 줄였습니다. 해소 후 30분 안에 같은 원인이 다시 생기면 새 알림 없이 같은 경보로 이어 가고, 회복 알림은 30분 동안 재발이 없을 때 보냅니다. 위험도 상승은 즉시 알립니다.
- 7일/14일 이력과 구성 조회를 5분 동안 재사용해 긴 기간 그래프의 반복 계산을 줄였습니다.
- Windows 드라이브와 VHDX 조회에 5초 제한을 두어, 응답하지 않는 드라이브가 자원 감시와 알림을 멈추지 않게 했습니다.
- 간헐적으로 실패하던 브라우저 검사 2개를 안정화했습니다.

## 0.2.1 — 2026-10-18

- 조건이 잠깐 내려갔다 다시 넘을 때 같은 경보가 회복 후 새 사건으로 재발급되던 문제와, 상위 세션 구성 변화만으로 재알림·보류 해제가 일어나던 문제를 수정했습니다.
- HEAD 요청으로 실시간 갱신 슬롯이 고갈되던 문제, 비 UTF-8 컨테이너 로그 조회 실패, 상태 점검 응답 미종료, 불일치 프로세스 트리의 무한 탐색 가능성을 수정했습니다. 변화 없는 전달 기록을 2초마다 다시 쓰지 않습니다.
- 여러 날 그래프에 날짜와 정돈된 눈금을 표시하고, 경고 배지 색·사건 위험도 표시·대상 화면 복귀 경로·종료 결과 자동 재확인을 개선했습니다. 휴대전화 하단 탭에 경보를 추가하고 머리글을 줄였습니다.

## 0.2.0 — 2026-10-10

- 푸시·Gmail을 경보별 사건 상세로 연결하고 원인·관측·관련 작업·공유 범위·다음 행동을 제공합니다.
- Codex 앱 서버를 공용 실행기로 구분해 일반 종료를 차단합니다. 명시적 작업 ID와 로컬 색인이 일치할 때만 제목을 연결합니다.
- 웹 종료는 영향 미리보기와 동일 ID의 단일 실행을 거칩니다. 대상 변경, 응답 유실, 부분 종료, 남은 자식을 구분합니다. 구형 PID 단독/일괄 웹 종료는 거부합니다.
- 알림 전송을 감시 수집과 분리하고 사건·채널·기기/수신처별 전달 상태와 제한된 재시도를 추가했습니다. 실제 수신과 전송 서버 접수는 구분합니다.
- 사건별 재확인 보류, 일부 회복·관측 공백·재발, 푸시의 역순/중복 도착과 미완료 탭 보존을 처리합니다.
- PC/모바일 사용자 흐름과 실제 격리 프로세스 수명주기 검사를 추가했습니다. 실기기 수신 및 제공되지 않는 대화 메타데이터의 제한은 README의 지원 조건과 제한을 따릅니다.

## 0.1.2 — 2026-10-09

- 설정 변경을 한 건씩 접수하고 요청 ID로 완료를 확인하여 유실·다른 요청의 완료 오표시를 방지합니다.
- 부분 조회 실패·이전 데이터·재시도, 대화상자 입력 보존, 로그 응답 순서와 중복 갱신을 개선했습니다.
- 서비스 500개 차트의 호출 스택 초과를 수정하고 Chromium·WebKit PC/모바일 회귀 및 규모 검사를 추가했습니다. 큰 목록의 성능 한계와 실기기 미검증은 유지합니다.
- 서비스 상태·설정·디스크 조회 실패 시 내부 예외·명령 인수를 API에 노출하지 않습니다. 실패 상태·미관측 값·마지막 정상 표본은 유지합니다.

- 알림 실패가 다른 채널과 감시 저장을 중단하지 않도록 격리하고, PID 재사용을 고려한 pidfd 종료를 적용했습니다.
- 큰 일별 이력을 순차로 읽고 수집 공백·시계 역행·heartbeat 예정 슬롯을 올바르게 처리합니다.
- 푸시 키/구독 경합과 구독별 발송 오류, 서버 등록 실패 표시, SSE 연결 단절 후 경보 최신성을 수정했습니다.
- 보조 로그와 journal의 부분 실패 표시, 로그 상한을 통일했습니다.
- 설치 잠금 이후 충돌을 검사하고 사용자 지정 상태 경로·첫 수집·실패 복구를 검증합니다.
- CodeQL 분석 완료 증거와 언어별 결과를 검사하고 검증한 압축본을 릴리스 단계에 그대로 전달합니다.
- 의존성 관리를 pyproject.toml·uv.lock으로 통합하고 requirements 네 파일을 제거했습니다. 설치·CI·Dependabot도 uv 프로젝트 방식으로 전환했습니다.

- 개발·CI·웹 설치기의 패키지 관리에 고정 uv와 해시 잠금을 적용했습니다.
- Playwright 1.63, Gunicorn 26.2와 GitHub Actions 의존성을 갱신했습니다.
- 실제 Gunicorn 접근 제어·스트리밍과 artifact 전달·설치 실패 검사를 추가했습니다.

## 0.1.1 — 게시 차단

태그는 생성했으나 전체 CodeQL 검사에서 추가 오류 노출 경로가 발견되어 Release 게시와 운영 배포가 차단됐습니다. 태그는 변경하지 않으며 수정본은 0.1.2입니다.

## 0.1.0 — 최초 공개 준비

- 개인 배포 설정을 일반화하고 새로운 공개 Git 이력 사용
- 소유자 권한의 데이터 처리와 설치 경로 보호
- 설치 사전 검사·복구 자료·고정 경로 가상환경 전환
- PSI 미관측·부분 수집 표시와 중복 guard 방지
- 한국어 사용·구조·운영 문서와 MIT 라이선스
- 선택적 개발 CI, 필수 릴리스 보안 검사와 재현 가능한 배포 압축본

실제 검증 및 알려진 제약은 README의 지원 조건과 제한을 참조하세요.
