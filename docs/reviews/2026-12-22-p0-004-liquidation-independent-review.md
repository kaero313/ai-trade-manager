# ATM-P0-004 전량 청산 소급 독립 검토 기록

> 검토일: 2026-12-22
> 기준 커밋: `4a0e1c7` (main, origin/main과 같음) + 이 문서에 적은 미커밋 변경
> 계약: [P0-004 전량청산 증거 기반 종결](../plans/p0-004-liquidation-proof.md)
> 판단: **조건부 승인**(2차, 3차) — 1차는 보류였고 H1·M1·M2·L2를 고친 뒤 2차, R1을 고친 뒤 3차로 다시 검토했다. 승인 조건과 충족 여부는 §6에 적었다.
> 범위: 청산 묶음만. 거래 모드 전환, 실주문 실행 경계, 메신저 제어는 별도 묶음으로 검토한다.

청산 코드는 2026-07에 작성돼 2026-10-04~10-09에 커밋됐다. `AGENTS.md` §3은 실주문·청산 경로 변경에 qa의 독립 테스트와 reviewer의 검토를 요구하지만, 이 커밋들이 두 역할을 거친 기록은 없었다. 이 문서는 그 절차를 소급해 수행한 기록이다.

## 1. 수행한 사람과 모델

| 단계 | 역할 | 요청 모델 | 관측 모델 |
|---|---|---|---|
| 범위 확정·D1·D2 수정·기록 | lead | claude-opus-5-5 (기본값) | Fable 5.2 (세션 정보 기준) |
| 계약 기준 독립 테스트(1차), 재현 테스트(2차) | qa | claude-opus-5-5 / high | unknown |
| H1·M1·M2·L2 수정 | backend | claude-opus-5-5 / high | unknown |
| 독립 검토 1차 | reviewer | claude-opus-5-5 / xhigh | unknown |
| 독립 검토 2차 | reviewer | claude-opus-5-5 / xhigh | claude-opus-5-5 (자체 보고), effort unknown |

| R1 오탐 방지 테스트(12-23) | qa | claude-opus-5-5 / high | claude-opus-5-5 (자체 보고), effort unknown |
| R1 상수화·기록(12-23) | lead | claude-opus-5-5 (기본값) | Opus 5.6 (세션 정보 기준) |
| 독립 검토 3차(R1만, 12-23) | reviewer | claude-opus-5-5 / xhigh | claude-opus-5-5 (자체 보고), effort unknown |

D1·D2는 lead가, H1·M1·M2·L2는 backend가 고쳤고 reviewer가 각 diff를 검토했다. qa와 reviewer는 서로의 결과를 보지 않고 시작했으며, reviewer는 qa의 테스트 파일과 실행 기록을 검토 대상으로 받았다. 2차의 qa는 수정 전에 재현 테스트를 썼고, backend는 그 테스트 파일을 고치지 않았다(lead가 파일 수정 시각으로 확인).

## 2. qa: 계약 기준 테스트

- `tests/test_liquidation_contract_rest.py` 45건: PostgreSQL 없이 HTTP 경계(멱등 키, 409, 202/200, 422, GET 읽기 전용)
- `tests/test_liquidation_contract_worker_postgres.py` 78건(postgres 마커): 실제 PostgreSQL과 대본형 Upbit 대역으로 worker를 끝까지 실행

단언은 대역이 받은 DELETE·POST, 저장된 status·phase·verification_status·result_code, Gate와 rollout 상태로 한다.

### 발견해 수정한 결함

둘 다 `app/services/trading/liquidation_v2.py`의 `_phase_canceling_orders`, 취소 DELETE 직후 UUID 조회 분기에 있었다.

| ID | 내용 | 어긴 계약 |
|---|---|---|
| D1 | DELETE 성공 뒤 조회가 401/403/418이면 실패 종결과 `BLOCK_ALL`까지만 하고 rollout 퓨즈를 끄지 않음 | §4 "인증·권한·허용 IP·HTTP 418은 rollout 퓨즈 OFF" |
| D2 | DELETE가 timeout 등 비인증 오류로 끝난 뒤 조회가 401이면 인증 오류를 버리고 매도까지 진행해 `COMPLETED`로 종결 | 같은 조항 |

수정: 조회의 인증 실패를 DELETE 오류와 따로 잡아, 관측하면 퓨즈를 끄고 실패 종결한다(11줄 추가, 4줄 삭제).

- 수정 전: 3 failed, 850 passed — `.harness/runs/20261222-120849-8b5f72a4`
- 수정 후: 853 passed — `.harness/runs/20261222-123016-ee81167a` (PostgreSQL 16 임시 컨테이너, `postgres_scope: all`)

두 실행 사이에 테스트 단언은 바뀌지 않았다. 수정 후 실행 직전에 `tests/test_liquidation_contract_worker_postgres.py`의 줄바꿈만 CRLF에서 LF로 바꿨다.

## 3. reviewer 1차: 판단과 발견

D1·D2 수정은 맞다고 판단했다. 같은 종류의 누락이 다른 phase에 남아 있어 보류했다. 아래 항목은 reviewer가 코드를 읽어 판단한 것이고 실행으로 재현하지 않았다. H1·M1·M2는 lead가 해당 코드를 읽어 같은 내용을 확인했다.

| ID | 심각도 | 위치 | 내용 | 수정 |
|---|---|---|---|---|
| H1 | High | `liquidation_v2.py` RECONCILING(647~660행), WAITING_FILLS(914~934행) / `live_order_execution.py` `_reconcile_claimed`(801~812행) | 주문 서비스가 identifier 조회에서 401/403/418을 받으면 퓨즈만 끄고 예외 없이 돌아온다. 청산은 이를 알지 못하고 15초마다 재예약만 반복한다. operation이 무기한 진행 중으로 남아 새 청산을 막고, 운영자가 rollout을 다시 켜면 오래된 operation이 새 확인 없이 재개된다 | 필수 |
| M1 | Medium | `liquidation_v2.py` SUBMITTING(859~899행) | 매도 POST가 인증 실패로 거부되면 주문 서비스가 퓨즈를 끄지만, 청산은 `PARTIAL + VERIFIED`로 닫는다. 계약은 실패 종결을 요구한다 | 필수 |
| M2 | Medium | `live_order_control.py` `_assert_arm_preconditions`(831~851행), `bot_service.py` `start_bot` | 청산이 진행 중이어도 재무장과 봇 시작을 코드가 막지 않는다. 운영 절차(`OPERATIONS.md` §6.4)에만 적혀 있다 | 권장 |
| L1 | Low | `liquidation_v2.py` `_assert_operation_lease`, `_transition_phase` | REST 경로의 쓰기가 lease 토큰 없이 통과하고 phase 전환에 이전 phase 확인이 없다 | 선택 |
| L2 | Low | `domain.py` `next_retry_at` server_default | DB 시계와 앱 시계를 섞어 써서 첫 취소가 한 주기 늦어질 수 있다 | 선택 |
| L3 | Low | `_phase_canceling_orders` | 퓨즈 차단이 DB 기록 뒤에 실행됨, DELETE 418 뒤에도 조회를 최대 20건 보냄, 뒤 행의 오류 문구가 인증 오류로 덮임 | 선택 |
| L4 | Low | SNAPSHOTTING 복구 경로 | 오래된 계좌 snapshot 재사용. 거짓 성공으로 이어지지 않고 `PARTIAL`로 수렴 | 선택 |

코드 읽기로 문제 없다고 본 것: `balance - locked` 사용 없음, 취소 확인 전 대상 snapshot 진입 불가, 대상 밖 2차 매도 차단, `COMPLETED`는 모든 항목이 청산됐을 때만, terminal 종결과 권한 닫기가 같은 트랜잭션.

### qa 테스트에 대한 지적

- 인증 매트릭스에 매도 POST 401, 체결 대기 중 조회 401, 관리 주문 reconcile 401이 없다(H1·M1에 해당).
- 공통 단언 `_assert_closed_and_blocked`가 권한 상태를 `ACTIVE`가 아님으로만 확인한다.
- 테스트 구동 함수가 due 시각을 건너뛰어, 운영 진입점 `refresh_in_progress_operations`와 취소 재시도 backoff를 검증하지 않는다.
- 두 REST 라우트의 관리자 인증 연결을 확인하는 테스트가 없다.

### 계약이 답하지 않는 곳

| 항목 | reviewer 의견 |
|---|---|
| UUID v4가 아닌 멱등 키는 400, 헤더 누락은 422 | 문제 없음. 계약에 두 코드를 명시 |
| 취소 재시도 소진은 `FAILED`, 추가 발견 초과는 `PARTIAL` | 결함 아님. 한 규칙으로 통일하도록 계약 보완 |
| `PARTIAL` 종결의 `verification_status`가 `VERIFIED` | 문제 없음. "최종 증거를 확보함"이라는 뜻임을 계약에 명시 |
| `next_retry_at` 시계 불일치 | 결함(Low, L2) |

## 4. H1·M1·M2·L2 수정

수정 방향은 주문 서비스의 반환 계약을 그대로 두고, 청산이 "operation 생성 뒤 인증 실패 차단이 있었는지"를 확인해 실패 종결하는 것이다. M2는 재무장만 막고 봇 시작은 막지 않는다.

### qa: 재현 테스트(수정 전 작성)

- `tests/test_liquidation_contract_auth_postgres.py` 24건: H1 12건(취소 뒤 reconcile·체결 대기 조회의 401/403/418), M1 12건(매도 POST 인증 거부)
- `tests/test_liquidation_contract_rearm_postgres.py` 8건: 청산 진행 중 재무장

수정 전에는 32건 가운데 30건이 실패했다(H1 12, M1 12, M2 6). 통과한 2건은 `EXIT_ONLY` 단계의 재무장으로, 수정 전에도 다른 검사로 거부되던 경로다.

### backend: 수정

| ID | 파일 | 내용 |
|---|---|---|
| H1·M1 | `app/services/trading/liquidation_v2.py` | `_fail_if_auth_fuse_tripped` 추가. rollout 퓨즈가 꺼졌거나, 이 operation의 준비 차단 event보다 뒤에 기록된 `AUTH_FAILURE` 제어 event가 있으면 `FAILED`/`ERROR`로 종결한다(`UPBIT_AUTH_FAILURE` 또는 `LIVE_ORDER_V2_DISABLED`). claim 직후, 각 phase 직후, 매도 POST 결과 병합 직후에 확인한다. 시각이 아니라 event id로 비교한다 |
| M2 | `app/services/trading/live_order_control.py` | `_assert_arm_preconditions`가 미종결 청산이 있으면 `ACTIVE_LIQUIDATION_EXISTS`로 재무장을 거부한다 |
| L2 | `app/db/liquidation_repository.py` | `discover_cancellations`가 `next_retry_at`을 앱 시계로 기록한다. 앱 시계를 DB보다 5초 늦춰 간헐 실패를 재현했다(실패 당시의 실제 시계 차는 확인하지 못했다) |

함께 바뀐 테스트: `tests/test_live_order_control_service.py`(가짜 저장소에 `has_active_liquidation_operation` 추가, 단위 테스트 1건 추가, 기존 단언 변경 없음), `tests/test_liquidation_fuse_regression_postgres.py` 3건 신규(backend 작성).

- 수정 전: 30 failed, 855 passed — `.harness/runs/20261222-134035-4687da23`
- 수정 후: 889 passed, skipped 0 — `.harness/runs/20261222-140928-8ffab17e` (backend 실행, `postgres_scope: all`)

### reviewer 2차: 조건부 승인

H1·M1·M2·L2가 모두 해소됐고 필수 수정은 없다고 판단했다. 코드를 읽어 판단한 것이며 실행으로 확인한 것은 아니다.

- 이 operation과 무관한 인증 실패로 종결하는 것은 계약에 맞다. 키와 허용 IP는 계정 전체에 걸리고, 인증 실패 차단이 이미 `BLOCK_ALL`을 걸고 `EXIT_ONLY` 권한을 회수한다.
- 준비 차단 event는 operation 생성과 같은 트랜잭션에서 커밋되므로 정상 흐름에 기준 event가 없는 operation은 없다.
- rollout OFF만으로 실패 종결하는 것도 계약에 맞다. 청산 생성과 승인이 이미 rollout ON을 요구하고, 수정 전에도 SNAPSHOTTING에서 같은 코드로 실패했으므로 실패 시점이 앞당겨진 것이다.
- lease 재획득과 종결은 둘 다 행 잠금 아래에서 다시 검증하므로 이중 종결이나 lease 탈취가 없다. 확인이 예외로 끝나도 lease 만료 뒤 다시 claim된다.
- 매도 POST는 제출 배리어와 Gate로 직렬화돼 남는 창이 없다. 취소 DELETE는 claim 직후 확인과 호출 사이에 퓨즈가 꺼지면 한 번 나갈 수 있고 다음 확인에서 잡힌다.

| ID | 심각도 | 내용 | 구분 | 처리 |
|---|---|---|---|---|
| R1 | Medium | `"liquidation-v2-block"` 문자열이 세 곳(`liquidation_v2.py` 321·357·410행)에 따로 적혀 있다. 한 곳만 바뀌면 기준 event를 못 찾아 기준이 0이 되고, 과거 인증 실패 기록 하나로 이후 모든 새 청산이 첫 claim에서 실패한다. 현재 코드는 맞다. 이 오탐을 막는 테스트(인증 실패 차단 → rollout 재활성화 → 새 청산이 `COMPLETED + VERIFIED`)가 없다 | 권장 | 수정(§5) |
| R2 | Low | 같은 Gate 세대에서 인증 실패가 재생되면 event가 새로 남지 않는다. rollout OFF로는 잡히지만 오류 코드가 `LIVE_ORDER_V2_DISABLED`로 남고, operation이 due가 되기 전에 운영자가 DB에서 퓨즈를 다시 켜면 재개될 수 있다 | 선택 | 미처리 |
| R3 | Low | rollout OFF만으로 실패 종결하는 동작과 M2의 재무장 차단이 운영 문서에 없다 | 권장 | `docs/OPERATIONS.md` §6.4·§6.5에 반영 |
| R4 | Low | M1 종결 시 아직 POST하지 않은 대상의 결과 항목이 `result_code` 없이 남는다. 권한 실패 경로는 같은 상황에서 `ABANDONED`로 표시한다. 거짓 성공은 아니다 | 권장 | 미처리 |
| R5 | Low | RECONCILING·WAITING_FILLS의 intent별 루프가 첫 인증 실패 뒤에도 남은 조회를 보낸다(1차 L3과 같은 종류) | 선택 | 미처리 |
| R6 | Low | 종결되지 않는 operation이 있으면 M2가 재무장을 무기한 막는다. 관리자용 중단 API가 없다. live 전환은 이미 같은 판정을 쓴다 | 정보 | `docs/OPERATIONS.md` §6.4에 반영 |

테스트에 대한 지적: 접수 직후 조회(`_follow_up_accepted_once`)의 인증 실패 테스트가 없다(코드상 POST 결과 병합 직후 확인이 잡는다). 치명 로그 단언이 없다. 다른 worker가 lease를 쥔 분기와 기준 event가 없는 분기는 실행되지 않는다. `verification_status != "VERIFIED"`와 재무장 REST의 409/423 허용은 느슨하지만 바로 옆에서 `status == "FAILED"`와 `error_code`를 정확히 단언한다. 단언은 계약 기준이고 Upbit·LLM 실호출 경로는 없다.

## 5. R1 수정과 3차 검토 (2026-12-23)

- 수정(lead): 세 곳의 문자열을 상수 `PREPARE_BLOCK_UUID_SCOPE`로 묶었다. 값은 그대로라서 진행 중이던 operation도 같은 기준 event를 찾는다.
- 테스트(qa): `tests/test_liquidation_contract_recovery_postgres.py` 7건. 과거 인증 실패 뒤 퓨즈를 다시 켠 새 청산(다른 경로의 실패, 앞선 청산 자신의 실패, 이전 POST를 기다리는 `BLOCKING` 단계)이 `COMPLETED + VERIFIED`로 끝나는지 본다. operation 생성 뒤의 인증 실패는 여전히 실패 종결하는지 보는 대조 테스트를 포함한다.

사용처를 하나씩 다른 문자열로 바꾼 사본에서 새 테스트를 돌렸다(lead 실행, 사본과 DB는 삭제).

| 바꾼 곳 | 결과 |
|---|---|
| 없음(대조군) | 7 passed |
| 준비 event 생성(`_create_or_get_v2_operation`) | 5 failed, 2 passed |
| `BLOCKING` 재시도(`_ensure_v2_blocked`) | 7 passed. 최초 준비 event가 기준으로 남아 오탐이 생기지 않는다 |
| 기준 event 조회(`_fail_if_auth_fuse_tripped`) | 7 failed |

reviewer 3차는 코드상 R1이 해소됐다고 보고 조건부 승인했다. 조건은 새 테스트를 포함한 게이트 실행 기록이다.

| 심각도 | 내용 | 처리 |
|---|---|---|
| Low | 새 테스트의 단언 하나(과거 event id 비교)가 항상 참이었다 | lead가 수정. 청산 시작 뒤 새 제어 event가 기록됐는지를 단언한다 |
| Low | `BLOCKING`에서 기다리는 청산은 더 새로운 제어 event(정지, 차단, 인증 실패)가 들어오면 `FAILED`가 된다. 안전한 방향이라 결함은 아니다. 다만 오류 코드가 `ORDER_GATE_REQUEST_SUPERSEDED`가 아니라 클래스 이름(`LIVEORDERCONTROLREQUESTSUPERSEDEDERROR`)으로 남고 운영 문서에 없다 | 미처리 |

## 6. 승인 조건과 남은 일

승인 조건(reviewer 2차):

1. 이 문서에 수정과 재검토 결과 반영 — 반영함
2. 현재 워킹트리로 PostgreSQL 포함 게이트 재실행 — 889 passed, skipped 0 — `.harness/runs/20261222-143710-eaa8af88` (lead 실행, `postgres_scope: all`). 2차 시점의 기록이다

승인 조건(reviewer 3차): 새 테스트를 포함한 PostgreSQL 게이트 실행 기록 — 충족. 896 passed, skipped 0 — `.harness/runs/20261223-112757-e20c9cfe` (lead 실행, `postgres_scope: all`). 이 실행 뒤에 바뀐 것은 이 줄뿐이다

남은 일:

1. R4와 3차의 superseded 오류 코드 처리 여부 결정. 청산 경로 변경이므로 고치면 qa·reviewer를 다시 거친다
2. 1차의 계약 보완 세 건과 M2의 재무장 차단을 `docs/plans/p0-004-liquidation-proof.md`에 반영
3. 1차의 L1·L3·L4, 2차의 R2·R5는 선택 항목으로 남김
4. 미확인: Upbit 실제 동작(취소된 주문 조회의 404 여부, 418 중 요청 시 차단 연장), 마이그레이션 `f6b2c9d4e8a1` 재검토, 메신저 `/status`의 `PARTIAL + VERIFIED` 표시, 레거시 경로(`scope=None`), 관리자 인증 연결 테스트
