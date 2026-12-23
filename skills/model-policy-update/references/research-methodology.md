# 최신 모델 조사 방법

조사는 웹 검색·열람이 가능한 에이전트가 하고, 결과는 아래 JSON 한 파일(여러 파일로 나눠 `--research --merge`로 합칠 수 있다)로 남긴다. 코드(`research`)가 형식과 근거를 검사하며 출처 없는 수치는 거부한다.

## 순서

1. `--scan` 결과에서 설치·사용 가능 모델을 확인한다.
2. `--research`가 알려주는 **갱신 대상**(새로 보인 모델, 오래된 항목, CLI·데몬 버전 변화)만 조사한다. `--full`이면 전부 다시 조사한다.
3. 기존 정책에 있는 모델뿐 아니라 같은 공급사의 신규·경량·플래그십·후속 모델도 찾는다. 모델 이름은 미리 고정하지 않는다. 지시에 적힌 이름이 실제로 없으면 `gaps`에 "존재 확인 불가"로 남긴다.
4. 공식 가격, 컨텍스트 한도, 추론 강도, 서비스 종료 일정, 구독 사용량 정책을 확인한다. API 단가를 구독 차감률로 환산하지 않는다. 공개되지 않은 값은 `null`(미공개)이다. 한시 프로모션은 `promo`에 종료일과 함께 따로 적고 상시 단가로 쓰지 않는다.
5. 벤치마크는 지표 버전·추론 강도·실행 환경까지 함께 적는다. 조건이 다른 점수는 같은 평가로 합치지 않는다. 동일한 추론 강도 이름을 공급사 간 같은 연산량으로 가정하지 않는다.
6. 실사용 평가는 긍정·부정을 모두 찾고, 공급사 자체 평가·독립 평가·운영 데이터·개인 후기를 `origin`으로 구분한다. 개별 후기를 전체 의견으로 일반화하지 않는다. CLI·하네스·연동 문제는 `harness_issue: true`로 모델 문제와 구분한다.
7. 실사용 평가가 부족한 최신 모델은 `changes`에 `new`로 남기고 시범 운영 후보로 둔다.
8. 검색이 불가능하면 마지막 검증 데이터를 유지하고 새 날짜를 붙이지 않는다.

## 데이터 형식

```json
{
  "schema": 1,
  "collected_at": "YYYY-MM-DDTHH:MM:SS+09:00",
  "sources": [{"id": "s1", "url": "https://...", "title": "...", "published": "YYYY-MM-DD|unknown", "accessed": "YYYY-MM-DD", "kind": "official", "priority": 1, "verified": "fetched"}],
  "models": [{"provider": "anthropic", "model_id": "...", "name": "...", "family": "...", "release_date": "YYYY-MM-DD|null", "status": "ga|preview|deprecated|retiring|unknown", "retirement_date": null, "context_window": null, "max_output_tokens": null, "efforts": ["low"], "default_effort": null, "output_tokens_per_sec": null, "tool_use": null, "structured_output": null, "subagents": null, "unknown": ["max_output_tokens"], "sources": ["s1"]}],
  "pricing": [{"model_id": "...", "input": null, "output": null, "cache_read": null, "cache_write": null, "long_context": {"threshold_tokens": null, "input": null, "output": null}, "reasoning_billing": null, "fast_mode": null, "promo": null, "sources": ["s2"]}],
  "subscriptions": [{"provider": "anthropic", "plan": "...", "limits": "공개된 문구 요약", "model_weighting": null, "sources": ["s3"]}],
  "benchmarks": [{"model_id": "...", "effort": "high|null", "metric": "artificial_analysis_intelligence", "version": "지표 버전", "harness": "실행 환경", "value": 0, "unit": "index|percent|usd|seconds", "reported_by": "vendor|independent", "confidence": "high|medium|low", "sources": ["s4"]}],
  "reliability": [{"model_id": "...", "effort": null, "dimension": "instruction_following", "rating": "strong|adequate|weak|mixed|unknown", "polarity": "positive|negative|mixed", "summary": "한국어 한두 문장", "origin": "vendor|independent|operations|individual", "harness_issue": false, "confidence": "low", "sources": ["s5"]}],
  "changes": [{"provider": "openai", "model_id": "...", "change": "new|retiring|deprecated|price_change|alias_change", "date": "YYYY-MM-DD|null", "note": "...", "sources": ["s1"]}],
  "gaps": [{"item": "...", "reason": "...", "action": "..."}]
}
```

- 가격 단위는 USD / 100만 토큰이다.
- `metric` 권장 식별자: `artificial_analysis_intelligence`, `artificial_analysis_coding_agent`, `terminal_bench`, `swe_bench_verified`, `swe_bench_pro`, `frontiercode`, `code_review_recall`, `automation_bench`, `tool_use`, `long_context`, `cost_per_task`, `time_per_task`. 다른 지표는 새 식별자를 쓰되 버전을 적고, 점수에 반영하려면 `config/evaluation.json`의 `metrics`에도 넣어야 한다.
- 벤치마크는 `version`과 `harness`가 같은 값끼리만 비교한다. 공급사 자체 보고값은 `harness`에 `-reported`를 붙여 독립 측정과 섞지 않는다. `effort`는 `none`·`minimal`·`low`·`medium`·`high`·`xhigh`·`max`·`ultra`·`persistent` 또는 `null`(미표기)이다.
- `reliability`는 (모델, 추론 강도, 항목)마다 한 행이다. 긍정·부정 근거는 한 행의 `summary`에 함께 적는다. 모델과 무관한 실행 환경 문제는 `model_id`를 `*`로 두고 `harness_issue: true`로 표시한다.
- `dimension`: `instruction_following`, `requirement_retention`, `context_retention`, `code_understanding`, `architecture_preservation`, `scope_discipline`, `honest_completion`, `loop_avoidance`, `tool_recovery`, `autonomy`, `user_intervention`, `orchestration`, `collaboration`, `self_verification`, `code_quality`, `long_run_stability`.
- 조사 파일에는 계정·이메일·로컬 경로·사용량 수치를 넣지 않는다.
