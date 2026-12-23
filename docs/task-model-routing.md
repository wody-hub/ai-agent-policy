# 공통 작업 유형별 모델 라우팅

이 저장소는 작업 유형과 레벨, 모델을 고르는 조건만 가진다. 어떤 모델을 쓸지는 PC마다 다르며 `~/.config/ai-agent-policy/model-policy/assignments.json`의 `task_routes`에 있다. Orca와 Paseo는 같은 후보 순서를 쓰고, 호스트별 도구 가용성·고위험 우선 경로·실패 승격·리뷰 제한은 라우터와 운영 정책이 결정한다.

이 PC의 실제 후보와 대체 경로는 `python3 -B -m ai_policy.routing --host <orca|paseo> --task-type <유형>`으로 확인한다. 고위험 기준은 [Paseo 라우팅](paseo-model-routing.md)과 [Orca 라우팅](orca-model-routing.md)을 참조한다.

## 등급

첫 배정안은 PC에서 쓸 수 있는 모델 계열을 도구별로 가격순으로 놓고 등급을 나눈다.

| 등급 | 쓰는 곳 |
| --- | --- |
| economy | 단순·일반 작업의 기본 |
| standard | 복잡한 작업, 설계, 검토, 총괄 |
| premium | LEVEL 4: 고위험 작업과 승격 |
| exceptional | LEVEL 5: LEVEL 4가 같은 문제에서 두 번 실패한 뒤 |

측정한 성능 차이로 후보가 바뀌는 범위는 economy와 standard 사이이고, 비용 한도를 넘지 않을 때만이다. 정확한 조건은 [`policy/model-rules.json`](../policy/model-rules.json)의 `selection`에 있다.

## 유형별 조건

아래에 없는 유형은 자기 레벨의 배정을 따른다. 유형별 레벨은 `model-rules.json`의 `task_types`에 있다.

| 유형 | 먼저 보는 등급 | 추론 수준 | 조건 |
| --- | --- | --- | --- |
| `requirements`, `decomposition`, `architecture` | standard | high | 총괄 관점의 점수 |
| `refactor_design`, `db_design`, `test_design` | standard | high | 개발 관점의 점수 |
| `log_summary` | economy | low | |
| `review` | standard | medium | |
| `security_review` | standard | high | Claude 우선(쓰기 차단이 되는 검토 모드) |
| `release_validation` | standard | high | |
| `code_review_codex`, `important_review_codex`, `diagnose_codex_failure` | standard | medium 또는 high | Claude만 |
| `code_review_claude`, `diagnose_claude_failure` | standard | high | Codex만 |
