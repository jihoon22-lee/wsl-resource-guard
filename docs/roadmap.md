# 예정 작업과 미해결 항목

아직 고치지 않은 결함, 구조 개선, 확장 계획을 한곳에 둡니다. v0.4.0·v0.4.2·v0.5.0에서 완료된 항목(S4 이벤트 구동 `DeliveryWorker` 포함)은 제거했으며 변경 내용은 [변경 기록](../CHANGELOG.md)에 기록했습니다.

## 향후 검토 항목

| ID | 내용 | 상태 |
|---|---|---|
| D6 | 컨트롤러/소유자 worker의 Go 전환 필요성 평가 (v0.5.0의 5분 SQLite 롤업·배치 `systemctl show`·raw `/proc` 최적화 운영 실측 이후 판단) | 보류 |
| M1 | 실제 장기 관찰에서 세션·MCP·FD 증가 및 잔존 후보의 오탐과 표본 누락을 점검한 뒤 알림 도입 여부 판단 | 관찰 전용 |
| S5 | 운영 환경의 세션 수·MCP 그룹 수·보존 기간별 DB 성장과 조회 부하를 확인해 일반 이력의 추가 용량 제한 또는 장기 롤업 필요성 판단 | 운영 관찰 |
| W1 | `wrg-host-agent.exe` Windows 코드 서명 및 자동 업데이트 절차 | 검토 예정 |
| W2 | 실제 Windows 환경에서 `wrg-host-agent.exe` 0.5.0(`NtQuerySystemInformation` vmmem·`toast-queue/` 릴레이) 및 전체 PC 재부팅 시나리오의 종단간 실증 | 운영 관찰 |

구성요소 사이의 계약 기준은 [저장 형식과 컨트롤러 요청](data-formats.md)입니다.
