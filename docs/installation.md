# 설치·업데이트·제거

## 사전 조건

- Ubuntu on WSL2, systemd 및 cgroup v2 활성화, Python 3.11 이상
- 사용자 guard: 사용자 systemd 세션과 `~/.local/bin` PATH
- 관리 웹: sudo, 시스템 Python 3.11–3.14, 로그인된 Tailscale, HTTPS Serve 사용 가능. 0.5.2부터 공식 릴리스에는 빌드한 대시보드가 들어 있어 설치할 때 Node가 필요하지 않습니다. Git 체크아웃에서 직접 빌드할 때는 Node 20.19 이상과 pnpm을 사용하세요. 검증 환경은 Node 24와 pnpm 9.15.9입니다.
- Windows 관측: 선택적 Windows 동반 Go 에이전트(`windows-agent/install-windows.ps1`) 또는 WSL Windows interop·PowerShell. Docker는 선택 사항
- Web Push: **시스템 Python**의 cryptography (`sudo apt install python3-cryptography`). 웹 가상환경에만 설치해서는 충분하지 않음

배포본의 SHA256SUMS를 확인하고 프로젝트 전용 tar.gz를 풉니다. 체크섬은 파일 손상 확인이며 별도의 배포자 서명은 아닙니다.
GitHub 자동 생성 Source code 압축파일에는 프로젝트 릴리스 메타데이터가 없을 수 있습니다.
공식 압축본은 새 디렉터리에 풀고 그대로 설치하세요. 설치기가 `SOURCE.json`과 대시보드를 포함한 전체 파일 목록을 대조합니다. 압축을 푼 디렉터리에서 별도로 패키지를 설치하거나 파일을 추가하면 검증에 실패합니다.
Git 체크아웃에서 업데이트할 때는 `(cd frontend && pnpm install --frozen-lockfile && pnpm build)`로 같은 커밋의 화면을 먼저 빌드하세요. 기존 `web/dist/index.html`이 있으면 설치기가 자동으로 다시 빌드하지 않습니다.

## 설치 유형

```bash
bash install-user.sh  # 현재 사용자 guard를 설치하고 시작
wrg doctor
wrg status
```

부팅 수준 감시는 일반 사용자 터미널에서 수행합니다. 필요한 시스템 변경만 sudo로 실행합니다.

```bash
bash install-root.sh
systemctl status wsl-resource-guard.service
```

사용자 guard가 실행 중이면 시스템 guard로 전환하며 실패 시 이전 상태를 복구합니다.
역방향 전환은 시스템 guard를 명시적으로 제거한 뒤 수행합니다. 두 guard를 동시에 설치·실행하지 마세요.

설치기는 owner 잠금을 얻은 뒤 충돌을 검사합니다. 시스템 guard는 설정된 상태 디렉터리를 소유자 권한으로 준비하고 유닛의 쓰기 허용 경로에 반영합니다. 경로의 제어문자와 링크 이탈은 거부하며, systemd 실행 파일 경로 제약 때문에 HOME에 따옴표·역슬래시 또는 끝 공백이 있는 경우 설치 전에 거부합니다. 공백·`%`·`$`는 해당 systemd 구문에 맞춰 리터럴로 처리합니다.

서비스 시작 뒤 최대 180초 동안 새 PID·시작 토큰과 일치하는 첫 상태 기록을 확인합니다. 단순 active 상태만으로 성공하지 않으며 수집 실패 시 코드·유닛·실행/자동 실행 상태와 기존 데이터를 복구합니다. 실패한 실행의 새 기록도 복구 자료 안에 보존합니다.

웹과 서비스 관리 설치:

```bash
bash install-services.sh
wrg web
wrg services
```

관리자 직접 실행 시 `--owner <linux-user>`로 대상을 지정합니다. 기존 설치와 owner/origin이 다르면 변경 전에 실패합니다.
9443의 다른 Serve 설정이나 Funnel, 태그가 지정된 장치는 사전 검사에서 거부합니다.
설치 성공 후 loopback `/healthz`와 소유자 기기의 실제 Tailscale 웹 접근을 각각 확인하세요.
loopback은 관리 API에 접근할 수 없습니다.

### Windows 동반 에이전트 설치 (선택)

Windows 호스트 상태를 PowerShell 없이 1ms 미만으로 수집하고 WSL VM 정지를 감시(N6)하려면 Windows PowerShell에서 다음을 실행합니다.

```powershell
# 릴리스의 Windows x64 실행 파일도 SHA256SUMS로 확인한 뒤 소스 디렉터리에서 실행합니다.
powershell -ExecutionPolicy Bypass -File windows-agent\install-windows.ps1 -BinaryPath ..\wrg-host-agent.exe
```

직접 빌드할 때는 WSL에서 `python3 scripts/build_all.py --windows-agent --output dist`를 실행하고 `-BinaryPath`에 해당 실행 파일을 지정합니다.

제거할 때는 `windows-agent\uninstall-windows.ps1`을 실행합니다. 에이전트가 없어도 WSL Guard는 기존 PowerShell 브리지로 자동 폴백합니다.

## 업데이트

같은 공개 커밋 또는 릴리스에서 웹·컨트롤러와 CLI reader를 먼저 업데이트하고 guard를 마지막에 재시작합니다.
웹이 설치된 경우 `install-services.sh` → 시스템 guard의 `install-root.sh` 순서입니다.
사용자 guard만 있다면 `install-user.sh`를 다시 실행합니다.

웹 설치기는 uv 0.12.23 공식 Linux glibc 바이너리(x86_64/aarch64)를 다운로드하고
코드에 고정된 SHA-256을 검증한 뒤 root 소유의 임시 디렉터리에서만 실행합니다.
GitHub Releases와 PyPI에 직접 HTTPS 접근할 수 있어야 하며 Ubuntu의 시스템 CA 번들을 사용합니다.
사용자 PATH·홈의 uv, 프록시·사설 인덱스·uv 설정을 상속하지 않습니다. Python 자동 다운로드도 하지 않습니다.
지원 아키텍처, 다운로드, 해시 또는 의존성 검증이 실패하면 서비스 전환 전에 중단합니다.
설치용 uv와 캐시는 작업 후 제거하며 서비스 실행 자체에는 uv가 필요하지 않습니다.
가상환경은 `pyproject.toml`과 `uv.lock`의 `web` extra에서 `uv sync --locked --no-dev`로 준비합니다.
선언과 잠금이 다르면 실패하며 잠금을 자동 갱신하지 않습니다. 잠금에 기록된 PyPI wheel과 해시만 사용하고
소스 빌드·로컬/VCS 소스·workspace·별도 인덱스는 허용하지 않습니다. 개발 검사 도구는 운영 웹 환경에 설치하지 않습니다.
시스템 Python으로 동작하는 guard/컨트롤러의 선택적 암호화 의존성 검사는 웹 환경과 별개입니다.

새 의존성 환경은 고정 경로 `.venvs/<install-id>`에 준비하고 서비스 유닛을 전환합니다.
기존 `.venv`와 복구 백업을 이동하거나 임의 삭제하지 마세요.
`wrg doctor`에서 설치본 커밋 일치와 서비스 상태를 확인합니다.
실행 중인 guard는 웹 설치만으로 새 코드로 재시작되지 않습니다.
Guard 유닛이 systemd에 준비 완료와 생존 신호를 보내는 방식(`Type=notify`)이 된 뒤로는, 웹만 이전 버전으로 되돌리면 Guard 코드도 이전 것으로 바뀌어 다음 시작이 준비 신호를 기다리다 실패합니다. 되돌릴 때는 같은 버전의 `install-root.sh`도 함께 실행하세요.

## 수동 제거

별도 제거 프로그램은 없습니다. 설치 유형과 소유한 파일을 확인하고 다음 순서로 제거합니다.

1. 사용자 guard는 `systemctl --user disable --now wsl-resource-guard.service` 후 해당 사용자 유닛만 제거합니다.
2. 시스템 guard는 `sudo systemctl disable --now wsl-resource-guard.service` 후 해당 시스템 유닛만 제거합니다.
3. 웹 전체를 제거할 때는 `wrg-web`, `wrg-service-control`, `wrg-services-restore`를 중지·비활성화합니다. 부팅 복구가 중단됨을 확인합니다.
4. `tailscale serve status`로 Resource Guard 소유 handler인지 확인한 뒤 해당 9443 Serve만 해제합니다. 전체 Serve reset을 사용하지 않습니다.
5. 해당 유닛을 제거하고 `sudo systemctl daemon-reload`를 수행합니다. 사용자 유닛은 `--user` 범위에서 수행합니다.
6. 참조하는 프로세스·유닛이 없음을 확인한 뒤 프로그램 사본만 제거합니다.

등록된 외부 앱·Docker 컨테이너/볼륨, 사용자 config/secrets/state/history, registry, 복구 백업은 기본 보존합니다.
시작 절차 unit에 넣은 `wrg-launch.conf` drop-in은 그대로 두면 해당 unit이 시작되지 않으므로, 제거 후 앱을 직접 운영할 때 함께 지웁니다.
외부 부팅 진입점이 `wrg-services-restore.service`를 호출한다면 그 진입점도 정리합니다. 관련 없는 앱을 중지하지 않습니다.
