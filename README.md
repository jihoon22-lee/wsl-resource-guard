# WSL Resource Guard

WSL2의 메모리·swap·PSI·디스크와 LLM/MCP 프로세스를 감시하고, 개인 Tailscale 화면에서 등록한 서비스를 관리합니다.
토큰 사용량·구독 인증·비용 통계는 이 프로젝트의 범위가 아닙니다.

## 주요 기능

- 이력 차트에서 RAM 최저점과 PSI 최고점의 실제 시각을 선택해 당시 세션·프로젝트·MCP 점유량과 직전 증감을 조회하고, 선택 구간별 평균·최고 RSS와 관측 기간을 비교
- 시간대별 압력·사건 히트맵, 워크로드별 RSS 트리맵, 세션·프로젝트·서비스 관심 목록과 프로세스 증가 추세
- RAM·swap 입출력·PSI·OOM·Windows 볼륨·WSL 디스크 관측과 SQLite 롤업 이력(`history.db`), 안전한 레거시 저장소 정리(`wrg storage prune`), 드라이브별 디스크 경보 기준 및 VHDX/`.wslconfig`·Windows↔WSL 캐시 기아 진단
- Windows 네이티브 Go 동반 에이전트(`wrg-host-agent.exe`, 미설치 시 PowerShell 자동 폴백)를 통한 호스트 물리 메모리·커밋·정확한 페이지파일·`NtQuerySystemInformation` 기반 vmmem·GPU·`Lxss` VHDX 경로 관측, 네이티브 토스트 릴레이(`toast-queue/`) 및 WSL 하트비트 감시(N6)
- Codex, Claude, OpenCode, Gemini, Aider, Devin, Antigravity, Pi(`omp`/`pi`) 세션·MCP 프로세스 분류, 하위 프로세스 트리 조사 및 2단계 확인 종료(`SIGTERM` → 선택적 `SIGKILL`)
- 기존 systemd·Docker Compose 서비스 등록, 이름·URL 편집, 실행 상태·자동 실행 독립 제어, 컨테이너별 메모리·재시작·헬스체크 로그 및 실시간 SSE 로그 스트리밍
- 소유자만 접근하는 Tailscale 순수 ASGI(Starlette + uvicorn) 웹 대시보드 — Preact + TypeScript + Vite 6도메인 UI, 멀티탭 공유 SSE, 키보드 단축키(`1`–`6`, `/`, `r`, `?`), 동기화 시계열 차트, 라이트/다크/웜 테마
- 임계값·야간 억제·심각도별 알림 채널 라우팅 태그 선택기(`alert_routing_warning`/`critical`)·Gmail 버스트/야간 요약/일일 상한·14일 실측 시뮬레이션 미리보기(`wrg alerts simulate` / `/api/settings/simulate`)·주간 리포트·드라이브별 기준 일괄 편집 및 `SIGHUP` 즉시 반영
- Incidents 단일 경보 모델(호스트 Commit% 복합 게이트·Critical 하강 히스테리시스·재상승 쿨다운·N11 호스트 관측 불가·서비스 메모리 누수 경보), Windows 알림·Gmail·Discord·범용 webhook·Web Push, 주간 보고서 및 민감정보 마스킹 진단 번들(`wrg support-bundle` / `/api/support-bundle`)

## 시작하기

systemd가 활성화된 Ubuntu on WSL2와 Python 3.11 이상이 필요합니다.
웹은 선택 사항이며 Tailscale 로그인·HTTPS Serve와 관리자 설치가 필요합니다.

```bash
git clone https://github.com/jihoon22-lee/wsl-resource-guard.git
cd wsl-resource-guard
bash install-user.sh
export PATH="$HOME/.local/bin:$PATH"
wrg doctor
wrg status
```

설치기는 사용자 서비스를 시작합니다. 이미 시스템 guard가 설치되어 있으면 사용자 설치를 거부합니다.
부팅 서비스 승격과 웹 설치는 [설치 안내](docs/installation.md)를 먼저 읽으세요.
릴리스 설치에는 프로젝트가 업로드한 `wsl-resource-guard-<version>.tar.gz`를 사용합니다.

## 문서

- [설치·업데이트·제거](docs/installation.md)
- [웹과 CLI 사용법](docs/usage.md)
- [설정](docs/configuration.md)
- [구조와 권한 경계](docs/architecture.md)
- [저장 형식과 컨트롤러 요청](docs/data-formats.md)
- [운영·복구·문제 해결](docs/operations.md)
- [Paseo 서비스 등록과 연결 검사](docs/paseo.md)
- [예정 작업과 미해결 항목](docs/roadmap.md)
- [개발·검증·릴리스](CONTRIBUTING.md), [보안 제보](SECURITY.md), [변경 기록](CHANGELOG.md)

## 지원 조건과 제한

- 시점 상세는 SQLite 원본 또는 최근·사건 표본이 있어야 열립니다. 이전 이력에 없던 CPU, 프로세스 수, MCP 상세, 부팅 이후 최고 커밋은 복원할 수 없습니다. Windows 프로세스 목록과 전체 명령행·실행 경로는 장기 보존하지 않습니다.
- 세션 신원을 확인할 수 없거나 관측이 중단되면 직전 세션 증감은 미관측으로 남깁니다. RSS는 공유 페이지를 중복 집계할 수 있습니다. 점유 순위와 증가 추세만으로 장애 원인이나 회수할 수 있는 메모리를 확정할 수 없습니다. 과거 표본은 조회 전용입니다.
- 관심 목록은 현재 브라우저에 저장합니다. 세션은 같은 신원만 추적하고 재실행된 세션은 별개로 취급합니다. 프로젝트와 서비스는 각각 표시 이름과 등록 ID를 기준으로 추적합니다. 새 MCP·자식·FD·잔존 후보는 관찰 전용이고 자동 종료하지 않습니다.
- 최근 10분은 Guard가 실행 중일 때만 쌓입니다. 사건 전후 고해상도 표본은 수와 크기에 상한이 있습니다. 일반 이력은 기간 기준으로 보존하므로 DB 크기는 세션 수와 기록 주기에 따라 달라집니다. [이력 읽는 법](docs/usage.md)과 [보존 설정](docs/configuration.md)을 확인하세요.
- 정확한 시스템 커밋·최고치와 프로세스별 전용 작업 집합은 새 Windows 에이전트를 별도로 적용해야 제공됩니다. 이전 에이전트의 커밋은 추정치로 표시합니다. PowerShell 폴백은 CIM 커밋과 전체 작업 집합을 제공할 수 있습니다.

단일 Linux 소유자와 개인 Tailnet을 대상으로 합니다. 공개 인터넷용 관리 화면이 아니며 Funnel은 지원하지 않습니다.
태그 장치, 설치 중 소유자·Tailnet 주소 변경은 자동 마이그레이션하지 않습니다.
Windows interop가 없으면 Windows 관측·토스트를 사용할 수 없습니다. Docker·외부 알림은 선택 사항입니다.

PSI 미관측은 실제 0과 구분합니다. 이전 버전이 0으로 남긴 기록의 관측 여부는 복원할 수 없습니다.
설치는 완전한 원자적 전환이 아니며 복구 백업과 이전 가상환경을 보존합니다.
GitHub Actions의 fixture 검증과 실제 WSL 설치 검증은 별도입니다.
Paseo 연결 검사는 npm 0.12.x·기본 home·loopback TCP를 대상으로 하며, 릴레이 왕복 성공과 모바일 단말 접속은 구분합니다. 기존 실행 주체에서 시스템 서비스로 전환할 때에는 작업 중단과 재연결이 필요합니다.
pidfd 미지원 환경에서는 세션 종료 기능을 사용할 수 없습니다. 시스템 guard의 사용자 지정 상태 경로는 소유자 HOME 아래 정규 디렉터리로 제한됩니다.
개발 경로는 하나를 사용하며 기존 실행 사본은 설치기가 관리합니다. 의존성은 `pyproject.toml`과 `uv.lock`, 프론트엔드는 `frontend/pnpm-lock.yaml`에서 관리합니다.
웹 설정은 일괄 변경 요청을 `SIGHUP`으로 즉시 반영하며, 알림 채널 끄기·호스트 경보 `0` 비활성화·Tailscale 중지는 PC 터미널 전용으로 유지합니다.
PC 자체가 꺼져 있으면 알림을 보낼 수 없으며 외부 상시 감시는 없습니다. WSL VM이 정지한 경우에는 Windows 동반 에이전트(`wrg-host-agent.exe`)를 설치해 두면 절전·재개 유예 이후 Windows 토스트 및 선택적 Discord/Webhook으로 알립니다.

Windows 호스트 상태는 네이티브 Go 에이전트(`wrg-host-agent.exe`)가 실행 중이면 `%LOCALAPPDATA%\wsl-resource-guard\host-snapshot.json`에서 1ms 미만으로 읽고, 에이전트가 없거나 오래된 경우 기존 PowerShell 브리지로 자동 폴백합니다. 호스트 관측 불가가 10분 이상 이어지면(이전에 관측됐거나 일시적 실패 시) 경고 사건(N11)을 생성합니다. 기본 이름(`ext4.vhdx`)이 아닌 가상 디스크는 `wsl_vhd_path`로 지정해야 합니다. GPU 값은 `nvidia-smi`가 있을 때만 표시합니다. 서명되지 않은 로컬 빌드 `wrg-host-agent.exe`는 Windows Defender/SmartScreen 정책에 따라 사용자 허용이 필요할 수 있으며, 0.5.0의 `NtQuerySystemInformation` vmmem·페이지파일 및 `toast-queue/` 릴레이는 `windows-agent/install-windows.ps1`로 Windows 호스트에 재배포한 뒤 실기기에서 동작합니다.

부팅 복구는 `wrg-services-restore.service` 하나가 등록 정보의 자동 실행 설정대로 수행합니다. 외부 진입점(예: Windows 로그온 작업)은 앱 목록 없이 이 unit을 시작하며, 로그온 트리거는 로그인 전 무인 기동이 아닙니다. PC·WSL 전체 재부팅을 통한 복구는 실증하지 않았습니다.

Codex 앱 서버 같은 공용 실행기를 개별 대화로 취급하지 않습니다. 대화 제목은 명시적 작업 ID와 로컬 메타데이터가 연결될 때만 표시하며, 제공되지 않은 제목·활동·저장/재개 가능성은 미확인으로 남깁니다. 공용 서버 전체 종료는 일반 세션 조치에서 차단합니다. 0.2.4 운영 확인에서 Gmail과 Android Chrome의 실제 알림 수신을 확인했으며, Chrome은 휴대전화 홈 화면에서도 일반 우선순위 푸시를 받았습니다. 같은 휴대전화의 Samsung Internet은 알림 허용·재등록 후에도 미수신이어서 원인을 확정하지 못했습니다. 절전·네트워크 전환과 다른 단말 환경은 별도 확인이 필요합니다.

공개 릴리스는 [GitHub Releases](https://github.com/jihoon22-lee/wsl-resource-guard/releases/latest)에서 확인합니다.

## English overview

WSL Resource Guard monitors memory pressure, swap, disks, and LLM/MCP process trees.
An optional private Tailscale dashboard controls explicitly registered systemd and Compose services.
Requires systemd-enabled Ubuntu on WSL2 and Python 3.11+. Designed for one Linux owner;
not an Internet-facing or multi-tenant administration service. Documentation is primarily Korean.

Licensed under [MIT](LICENSE).
