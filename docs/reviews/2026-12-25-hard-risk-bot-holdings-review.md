# live 하드 TP/SL 봇 보유분 한정 독립 검토 기록

> 검토일: 2026-12-25
> 기준 커밋: `c66f4e5` + 미커밋 변경
> 계약: [P1-009 신규 BUY 리스크 fail-closed](../plans/p1-009-risk-buy-fail-closed.md), `docs/ARCHITECTURE.md`의 live 하드 TP/SL 문단

## 1. 바꾼 이유와 내용

live 하드 TP/SL이 업비트 계좌의 모든 코인을 평가하고 팔았다. 직접 산 코인도 매도 대상이었고, 평균 매입가가 0인 에어드랍 코인 하나로 신규 BUY가 모두 막혔다. 평가 전에 계좌를 live `Position`(봇 주문의 체결만 기록)의 수량으로 좁히고, 손익률은 봇의 평균 매입가로 계산한다. paper 동작과 전량청산은 바꾸지 않았다. AI SELL은 이 검토 뒤에 같은 방식으로 제한했다(§7).

## 2. 수행한 사람과 모델

| 단계 | 역할 | 요청 모델 | 관측 모델 |
|---|---|---|---|
| 구현·보완·기록 | lead | claude-opus-5-5 (기본값) | Opus 5.6 (세션 정보 기준) |
| 계약 기준 독립 테스트 | qa | claude-opus-5-5 / high | claude-opus-5-5 (자체 보고), effort unknown |
| 독립 검토 | reviewer | claude-opus-5-5 / xhigh | claude-opus-5-5 (자체 보고), effort unknown |

## 3. qa

- `tests/test_hard_risk_bot_holdings_contract.py` 51건, `tests/test_hard_risk_bot_holdings_contract_postgres.py` 11건(postgres 마커)
- 발견한 결함: 보유 기록의 수량이 음수면 `UNKNOWN`이 아니라 "산 적 없음"으로 처리됐다. 조회 조건을 `quantity != 0`으로 바꿔 고쳤다.
- lead가 qa 파일에서 테스트 DB 이름 규칙(`_test`만 허용)과 docstring 한 줄을 고쳤다. 단언은 바꾸지 않았다.

## 4. reviewer 발견과 처리

| ID | 심각도 | 내용 | 처리 |
|---|---|---|---|
| M1 | Medium | 손절 범위가 live 보유 기록의 정확성에 묶인다. 기록에서 빠진 봇 코인은 손절되지 않고, 기록이 실제보다 많으면 직접 산 코인이 그만큼 팔릴 수 있다. 티커가 바뀌어도 어긋난다 | 실거래 전 대조 절차를 `OPERATIONS.md`에 추가. 기록이 계좌보다 많으면(계좌에 없는 경우 포함) 경고 로그를 남긴다. **기록 누락은 로그로 잡히지 않고 대조로만 확인된다** |
| L1 | Low | 보유 기록 조회가 DB 오류로 실패하면 같은 세션을 쓰는 그 주기의 AI 분석과 AI SELL을 포함한 집행이 건너뛰어진다. 기존 임계값 조회와 같은 부류지만, live 주기마다 조회가 하나 늘었다. 권장 완화책은 savepoint(`begin_nested`) | 그대로 둠 |
| L2 | Low | 보유 기록 조회와 주문 제출 사이에 같은 종목의 앞선 매도가 반영되면 그 체결량만큼 더 팔 수 있다. 기존보다 범위는 좁다. 권장 완화책은 제출 직전 재조회 | 그대로 둠 |
| L3 | Low | 툴팁의 단정적 표현, 문서의 비정상 기록 처리 누락 | 고침 |

판단: **조건부 승인**(1차, 재검토). 1차 조건은 실거래 전 대조 절차였고 문서에 반영했다. 재검토 조건은 최종 상태의 검증 통과였다(§5). 재검토에서 지적한 이 문서와 계약 문서의 표현을 고치고, KRW만 있는 계좌의 조회 실패 테스트 1건을 추가했다. 이 마지막 수정은 reviewer가 다시 보지 않았다.

## 5. 검증

- `.harness/runs/20261225-214916-b5257303`(전체, `postgres_scope: all`): ruff 통과, pytest 980 통과 1 실패. run의 status는 `failed`다.
  - 실패는 `tests/test_harness_scripts.py::test_codex_skill_directory_links_to_claude_skills`다. Windows에서 심볼릭 링크 권한 없이 체크아웃한 환경 문제이고 이번 변경과 무관하다.
- `.harness/runs/20261225-214916-947ef0bd`(`--fast --frontend`): ruff, 앱 기동, render --check, frontend lint·test(125건)·build 통과. 위 run이 pytest에서 멈춰 돌지 못한 단계를 따로 실행했다.
- 두 run 이후 바뀐 파일은 이 문서뿐이다.

## 6. 확인하지 못한 것

- 실제 업비트 주문. 거래소와 주문 서비스는 대역이다.
- 이 변경 이전에 만들어진 운영 DB의 live `Position` 행이 실제 보유와 맞는지

## 7. 추가 변경: AI SELL도 봇이 산 수량으로 제한

live AI SELL이 계좌 전체 수량에 추천 비중을 곱해, 직접 산 코인까지 팔 수 있었다. §1과 같은 방식으로 좁힌 수량에 비중을 곱하도록 바꿨다. 기록이 없거나, 조회가 실패하거나, 기록 수량이 비정상이면 주문하지 않는다. paper SELL, live BUY, 전량청산은 바꾸지 않았다.

- 요청·관측 모델: qa와 reviewer는 §2와 같다(자체 보고). 구현은 lead(Opus 5.6)가 했다.
- qa: `tests/test_ai_sell_bot_holdings_contract.py` 27건, `tests/test_ai_sell_bot_holdings_contract_postgres.py` 17건(postgres 마커)
- qa가 찾은 결함: paper로 잔고를 읽은 직후 거래 모드가 live로 바뀌면 paper 수량이 실주문으로 나갔다. 정식 전환은 봇 정지와 `BLOCK_ALL`을 요구하고 제출 때 live·`ARMED`·봇 가동을 다시 확인하므로, 실주문이 되려면 그 사이에 재무장과 재시작까지 있어야 한다. 그래도 실행기 수준의 계약은 깨진다. AI SELL은 주문을 건너뛰고, 같은 구조였던 하드 TP/SL은 매도 없이 `UNKNOWN(TRADING_MODE_CHANGED)`로 끝나게 고쳤다.

reviewer 판단: **조건부 승인**. 필수 코드 수정은 없고, 조건은 전체 pytest 확인과 `ARCHITECTURE.md`의 AI SELL 서술 모순(매입가 규칙이 AI SELL에도 적용되는 것처럼 읽힘) 수정이었다. 둘 다 처리했다. 아래는 모두 Low이고 고치지 않았다.

| 내용 | 비고 |
|---|---|
| live BUY에도 paper 잔고를 읽은 뒤 모드가 바뀌는 같은 구조가 있다 | 기존 문제. 이번 범위 밖 |
| 5,000원 미만 잔량이 익절·손절 기준을 넘으면 신규 BUY가 막힌다. 직접 산 코인과 섞인 계좌에서도 생기게 됐다 | `OPERATIONS.md`에 적음 |
| AI SELL을 건너뛴 이유(기록 없음, 비정상 수량, 잔고 없음)가 로그에서 구분되지 않는다 | |
| §4의 L1·L2는 AI SELL에도 해당한다 | 악화는 없음 |

검증:

- `.harness/runs/20261225-222718-7e157cc5`(전체, `postgres_scope: all`): ruff 통과, pytest 1034 통과 1 실패. status는 `failed`이고, 실패는 §5와 같은 심볼릭 링크 테스트다.
- `.harness/runs/20261225-222718-9ea4c6ed`(`--fast --frontend`): 통과(frontend test 125건).
- 두 run 이후 바뀐 파일은 `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`와 이 문서뿐이고, 이 문서 수정은 reviewer가 다시 보지 않았다.
