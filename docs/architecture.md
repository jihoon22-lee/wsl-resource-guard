# 구조와 권한 경계

```mermaid
flowchart LR
  Browser[소유자 브라우저] --> TS[Tailscale Serve]
  TS --> Web[wrg-web 사용자 / Unix socket]
  Web --> Controller[root 컨트롤러 / 제한된 연산]
  CLI[소유자 CLI] --> Controller
  Controller --> Worker[소유자 UID 데이터 작업]
  Worker --> Data[사용자 설정·상태·이력]
  Controller --> System[systemd·Docker]
  Guard[소유자 guard] --> Data
  Controller --> Shared[root 소유 공유 요청]
  Shared --> Guard
  Guard --> Incidents[소유자 경보 사건]
  Incidents --> Delivery[별도 알림 worker]
  Delivery --> Channels[푸시·Gmail 등]
  Controller --> Actions[root 조치 미리보기·결과]
```

웹은 Starlette + uvicorn 순수 ASGI 런타임(`web_server.py`)으로 동작합니다. 대시보드는 0700 Unix listener와 Tailscale 로그인 allowlist를 확인하고 변경 요청에 Origin·CSRF를 검증하며, 로컬 `/healthz`는 전용 최소 loopback 앱으로 격리합니다.
컨트롤러 소켓은 SO_PEERCRED로 root·등록 소유자·웹 UID만 허용합니다.
웹은 임의 명령·경로·유닛 내용을 전달할 수 없습니다. 기존 서비스 발견 결과를 등록하고 정해진 연산만 실행합니다.

사용자 경로는 root 프로세스에서 직접 열지 않고 고정 연산을 가진 상주 소유자 작업 프로세스(`ResidentOwnerWorker`)가 읽습니다.
작업 프로세스는 보조 그룹 없이 소유자 UID·기본 GID로 실행되며 파일·출력 크기와 실행 시간을 제한합니다.
사용자 데이터는 해당 계정 자체가 접근할 수 있어야 합니다. 원시 알림 비밀값은 웹 응답에 포함하지 않습니다.
시계열 이력(`history.db`)은 크로스-UID 읽기 전용 호환을 위해 `DELETE` 저널 모드로, 컨트롤러 기록(`controller.db`)은 `WAL` 모드로 Python 표준 라이브러리 `sqlite3`에 저장합니다. `history.db`는 5분 프로젝트 집계(`project_bucket_5m`, `bucket_5m_meta`)·`session_rollup`·주기적 `incremental_vacuum`을 유지하며, 이관이 완료된 구형 JSONL 백업은 `wrg storage prune --confirm`으로 안전하게 정리할 수 있습니다.

개발 체크아웃은 하나이며 아래 경로는 설치기가 관리하는 실행 사본입니다. 별도의 `-public` 개발 경로는 필요하지 않습니다.
CLI/guard는 사용자 `.local/lib/wsl-resource-guard`, 웹/컨트롤러는 `/opt/wsl-resource-guard`에 설치됩니다.
서로 다른 사본의 커밋과 dirty 여부는 설치 스탬프로 비교합니다. unknown은 정상 일치로 판단하지 않습니다.

guard가 사용자 state/history를 기록합니다. 중복 guard와 `once`는 동일 상태 디렉터리 잠금을 공유합니다.
컨트롤러의 등록 정보·감사 이력과 설정 변경 요청은 root 소유 경로에 별도로 저장합니다.
자동 실행 설정과 현재 active 상태는 독립이며, 등록 삭제가 앱 프로그램·DB 삭제를 의미하지 않습니다.
시작 절차가 연결된 Compose 프로젝트의 실행 허용 여부는 root 소유 플래그(`/var/lib/wrg-shared/launch`)와 이번 부팅의 표식(`/run/wrg-services/launch`)으로 전달합니다.
컨트롤러는 소유자 사용자 manager를 D-Bus로 호출할 뿐 소유자 HOME에 쓰지 않으며, unit 이름은 발견된 Compose 프로젝트 이름에서만 만듭니다.

PSI에는 숫자 또는 null과 수집 상태가 있습니다. 집계 시 부분 관측을 표시하며,
경보 판단의 연속 시간에 관측 실패 시간을 포함하지 않습니다. 과거 데이터는 형식을 유지해 읽습니다.

의존성 선언과 잠금은 `pyproject.toml`·`uv.lock`으로 통합합니다. 웹 가상환경은 최종 경로에서 준비·검증한 뒤
유닛이 참조하도록 전환하며, guard/컨트롤러는 기존 시스템 Python 실행 구조를 유지합니다.
사용자/시스템 설치는 owner 잠금 안에서 충돌을 검사하고, daemon은 상태 디렉터리별 실행 잠금을 추가로 잡습니다.

프로세스 종료와 설정 즉시 반영(`SIGHUP`) 모두 snapshot/state의 PID·시작 시각·UID와 현재 대상을 비교하고 pidfd 신호를 사용합니다.
root 컨트롤러의 실제 신호 전달도 소유자 UID·기본 GID·빈 보조 그룹으로 제한합니다.
푸시 키 생성과 구독 등록/해제는 공통 잠금 안에서 처리하며, 잘못된 구독 하나가 다른 구독의 발송을 막지 않습니다.

## 시점·구간 조회

소유자 Guard는 정기 표본을 SQLite에 기록하고, 최근 10분의 요약은 `recent.py`의 크기 제한 큐에 둡니다. 별도 프로세스인 소유자 worker가 같은 자료를 읽을 수 있도록 `recent.json`을 원자적으로 교체합니다. 사건이 시작되면 직전 2분을 복사하고 이후 2분 동안의 표본을 추가합니다. 같은 시각을 다시 보관해도 표본이 늘지 않습니다.

`timeline.py`는 시간순 원본을 읽어 극값별 관측 시각과 지표별 사건을 보존합니다. 수집 주기의 두 배를 넘긴 공백과 부팅 경계에서 집계 구간을 끊습니다. `investigation.py`는 같은 읽기 트랜잭션에서 시점의 원본 수치와 점유 내역을 조회합니다. 구간은 온전한 시간별 집계와 양 끝의 원본을 합치며, 사건 전후의 촘촘한 표본은 평균에서 제외합니다. 읽기 전용 `history-detail` 요청의 형식은 [데이터 계약](data-formats.md)을 따릅니다.

## 증가 추세 판정

컨트롤러는 systemd의 InvocationID 또는 Compose의 컨테이너 ID·시작 시각 조합을 해시해 메모리 표본에 기록합니다. 최근 최대 360개(6시간)의 관측에서 실행 단위 변경, 결측, 90초 초과 공백 또는 시계 역행을 만나면 그 이전 표본은 무시합니다. 구형 이력은 실행 단위를 알 수 없는 범위에서만 비교합니다.

서비스는 180개 이상이면서 최소 3시간 연속된 표본에서 시작 대비 512 MiB 이상이면서 30% 이상인 증가 후보를 검사합니다. 다섯 등시간 구간의 최저치가 내려가지 않고 네 경계 중 세 곳 이상에서 올라야 합니다. 첫 구간에서 마지막 구간까지의 최저치 상승 폭은 요구 증가량의 60% 이상이어야 하며, 시간과의 상관이 양수이고 결정계수가 0.8 이상일 때만 후보로 분류합니다.

소유자 Guard의 `ProcessObserver`는 30초 이상 간격으로 상위 64개 세션의 최근 한 시간을 비교합니다. FD는 상위 12개 세션의 루트만 세고 접근 실패·PID 변경·8,192개 초과는 미관측으로 둡니다. 지표별로 최소 10분간 연속 관측한 뒤 서비스와 같은 최저치·상관 기준으로 증가 여부를 확인합니다. 후보 기준은 RSS 512 MiB·30%, CPU 25%p·50%, 자식 10개·30%, MCP 그룹 5개·50%, MCP 하위 프로세스 10개·50%, FD 128개·50%입니다. 각 지표의 절대 증가량과 상대 증가율을 모두 충족해야 합니다. 잔존 후보는 이전에 관측한 부모가 사라지고 세션 트리에서 벗어난 같은 사용자·실행 이름의 프로세스가 3개 이상이며 10분간 CPU 누적값이 그대로인 경우입니다. 이 정보는 화면에만 제공하고 알림·종료 경로에는 전달하지 않습니다.

## Windows 호출 및 동반 에이전트

Windows 동반 Go 에이전트(`wrg-host-agent.exe` 0.5.0+)가 설치돼 있으면 Win32/NT API(`GlobalMemoryStatusEx`, `NtQuerySystemInformation` 기반 `vmmem`·페이지파일, 60초 GPU 캐시)로 15초마다 `%LOCALAPPDATA%\wsl-resource-guard\host-snapshot.json`을 원자적으로 기록하고, `hostbridge.py`가 `mtime_ns` 캐시로 이를 1ms 미만으로 읽어 PowerShell 기동 비용을 없앱니다. 동시에 Guard가 기록하는 `wsl-heartbeat.json`을 감시하고 `toast-queue/`에 적재된 알림을 네이티브 Windows 토스트로 릴레이해 WSL interop 실패를 우회합니다(구버전 에이전트 시 PowerShell 폴백).
새 에이전트는 물리 메모리는 `GlobalMemoryStatusEx`, 시스템 커밋 사용량·한도·부팅 이후 최고치는 `GetPerformanceInfo`에서 읽습니다. 커밋은 페이지 수에 해당 표본의 페이지 크기를 곱하며 실패·범위 초과 시 미관측으로 둡니다. NT 프로세스 목록에서는 전용 작업 집합으로 순위를 매기되 전체 작업 집합과 vmmem 수치를 보존합니다. 구형 에이전트의 커밋은 추정값으로 구분합니다.

에이전트가 없거나 스냅샷이 오래된 경우 `hostbridge.py`는 마운트된 C: 드라이브의 PowerShell로 자동 폴백합니다. 호스트 조회는 코드에 고정된 읽기 전용 스크립트이며 설정값이나 요청 값을 넣지 않습니다. 호출 전체에 시간 제한을 두고 같은 종류의 호출은 한 번에 하나만 실행하므로, Windows 마운트가 응답하지 않아도 자원 수집과 다른 알림 채널은 계속됩니다. 조회가 연속으로 실패하면 다음 시도까지의 간격을 최대 15분까지 늘리며, 호스트 관측 불가가 10분 이상 이어지면 경고 사건(N11)을 생성합니다.
호스트 상태는 소유자 Guard만 조회하며 root 컨트롤러는 Windows 실행 파일을 호출하지 않습니다. 조회는 읽기 전용이고 Windows 프로세스나 설정을 바꾸는 기능은 없습니다.
조회에 실패하면 마지막 관측값을 유지하고 상태로 구분합니다. Windows 프로세스 이름은 최근 표본에만 두고 이력과 알림에는 넣지 않습니다(수치 요약만 `history.db`에 기록).

## 사건·신원·조치

`identity.py`는 boot ID·UID·PID·시작 토큰을 묶어 프로세스 신원을 만듭니다. native argv를 보존해 공백 경로나 설정 옵션 뒤의 Codex app-server도 구분합니다. 원시 argv는 웹/알림에 내보내지 않습니다. 작업 제목은 소유자 worker가 읽은 명시적 ID와 로컬 색인이 일치할 때만 연결하며 cwd 기반 추정은 하지 않습니다.

`incidents.py`는 원인·대상별 사건 ID, revision, 관측 근거와 회복 상태를 관리합니다. Windows 드라이브와 Windows 호스트 메모리 사건은 WSL 재시작을 넘어 같은 사건으로 이어지고, RAM·PSI·swap·OOM·MCP·세션 사건은 해당 부팅 범위입니다. 소유자 상태의 `incidents.json`은 최대 256건·약 3 MiB로 제한하며 생략을 표시합니다. 사건별 대응은 root 공유 `incident-decisions.json`에 별도로 기록합니다. 최신 관측을 잃으면 정상으로 해제하지 않습니다.

`delivery.py`의 이벤트 구동 단일 worker(유휴 60초 대기, 시간당 ledger 스탬프)가 사건·채널·수신처별 전송 상태와 Gmail 버스트/야간 요약/일일 상한 상태를 `delivery.json`에 기록합니다. 전송 시도를 먼저 저장하고, 재시작 후 중단된 시도는 접수 미확인으로 처리합니다. 명확한 실패는 제한된 재시도를 사용하며 timeout처럼 결과가 불명확한 전송은 즉시 자동 반복하지 않습니다. 정기 메일·주간 보고도 수집 루프와 분리합니다. `state.json`은 수집기만 쓰고 웹/CLI는 전달 요약을 읽기 전용으로 합칩니다.

`actions.py`의 root 소유 `actions.json`은 짧은 미리보기와 조치 기록을 저장합니다. 확인된 전체 프로세스 신원·구성의 fingerprint와 사용자를 대조한 뒤, 첫 신호 전에 실행 상태를 영속화합니다. 동일 ID로 실행을 반복하지 않으며 원래 자식의 잔존을 root 종료와 별도로 확인합니다. 미리보기 120초, 기록 최대 128건이며 새 미리보기 생성 시 만료된 미사용 미리보기와 1일 이전 기록을 정리합니다. 임의 셸·경로·신호 번호는 API가 받지 않습니다.

주요 API는 `/api/incidents`, `/api/targets/<id>`, `/api/actions/preview`, `/api/actions/<id>/execute`, `/api/actions/<id>/escalate`, `/api/actions/<id>`, `/api/settings/batch`, `/api/settings/simulate`, `/api/services/<id>/update`, `/api/services/<id>/logs/stream`, `/api/push/devices`, `/api/support-bundle`, `/api/stream?metrics=1`(멀티탭 공유 팬아웃)입니다. 쓰기에는 기존 Origin·CSRF·Tailscale 경계가 적용됩니다. 구형 웹의 PID 단독/일괄 종료 경로는 제거됐으며 컨트롤러에서도 웹 UID의 직접 `kill`/`kill-stale`은 거부합니다. CLI 종료에도 공용 실행기·서비스 보호가 적용됩니다.

서비스 워커는 같은 사건의 revision·관측 시각만 최대 256건 저장합니다. 웹 페이지·대화 제목·알림 본문은 캐시하지 않습니다. 알림 링크는 허용된 사건 ID로 같은 origin 안에서 만들며 다른 탭의 미완료 입력을 강제로 이동시키지 않습니다.
