"""Render the Korean report: nine tables, per-task operating conditions and a closing summary.

Empty cells are shown as 미공개 or 자료 부족. Nothing is filled in by guessing."""
from ..catalogs import model_family
from .compare import blended_prices, comparable
from .research import empty

NONE='미공개'
LACK='자료 부족'
LEVELS=('low', 'medium', 'high', 'xhigh', 'max')
VENDORS={'claude':'Anthropic', 'codex':'OpenAI', 'gemini':'Google', 'antigravity':'Google'}
BLOCKED={'user_pinned':'사용자 고정 정책', 'insufficient_data':'자료 부족', 'already_best':'현재가 최선', 'gain_too_small':'개선 폭 작음',
         'low_confidence':'신뢰도 낮음', 'model_not_verified_here':'이 PC에서 실행 미확인', 'quality_first':'품질 우선 업무: 비용만으로 낮추지 않음'}
RATING={'strong':'강점', 'adequate':'보통', 'weak':'약점', 'mixed':'엇갈림', 'unknown':LACK}
DIMENSIONS=(('지시 준수', 'instruction_following'), ('문맥 유지', 'context_retention'), ('코드 이해', 'code_understanding'),
            ('자율 수행', 'autonomy'), ('자체 검증', 'self_verification'))

def cell(value):
    if value is None or value=='': return NONE
    return str(value).replace('|', '\\|').replace('\n', ' ')

def table(header, rows, empty_note=LACK):
    out=['| '+' | '.join(header)+' |', '|'+'---|'*len(header)]
    out+=['| '+' | '.join(cell(c) for c in row)+' |' for row in rows]
    if not rows: out.append('| '+' | '.join([empty_note]+['']*(len(header)-1))+' |')
    return '\n'.join(out)

def _money(v): return NONE if v is None else '$%g'%v

def _environment(discovery):
    rows=[]
    for a in (discovery or {}).get('agents', ()):
        usable=[m['id'] for m in a['models'] if m['status']=='AVAILABLE' and not m.get('superseded')]
        ran=[m['id'] for m in a['models'] if m.get('ran_recently')]
        rows.append([a['vendor'], a['name'], a['version'] or '-', '설치' if a['installed'] else '미설치',
                     '%s (%s)'%(a['auth'], a['billing']) if a['installed'] else '-',
                     ', '.join(usable) if usable else '%d개 확인 불가'%len(a['models']) if a['models'] else '-',
                     '최근 실행 기록: '+', '.join(ran) if ran else 'UNVERIFIED'])
    return table(['공급사', '에이전트', '버전', '설치', '인증', '사용 가능 모델', '실제 적용 검증'], rows, '탐색 안 함')

def _pricing(research, evaluation):
    prices=blended_prices(research, evaluation['blended_price'])
    base=min((v for v in prices.values() if v), default=None)
    provider={m['model_id']:m.get('provider') for m in research['models']}
    rows=[]
    for p in sorted(research['pricing'], key=lambda p: (str(provider.get(p['model_id'])), str(p['model_id']))):
        long=p.get('long_context') or {}
        surcharge=NONE if not long.get('input') else '>%s: %s/%s'%(long.get('threshold_tokens'), _money(long.get('input')), _money(long.get('output')))
        relative=NONE if not base or p['model_id'] not in prices else '%.1fx'%(prices[p['model_id']]/base)
        rows.append([provider.get(p['model_id']), p['model_id'], _money(p.get('input')), _money(p.get('cache_read')),
                     _money(p.get('cache_write')), _money(p.get('output')), surcharge, relative])
    note='API 단가(100만 토큰, USD). 상대 비용은 입력:출력 %d:%d 가중 평균 기준이며 캐시 할인과 구독 차감은 반영하지 않는다.'%(
        evaluation['blended_price']['input'], evaluation['blended_price']['output'])
    return note+'\n\n'+table(['공급사', '모델', '입력', '캐시 읽기', '캐시 쓰기', '출력', '장문 할증', '상대 비용'], rows)

def _column(research, metric_ids):
    """The single comparison group (metric, version, harness) with the most entries, so one column never mixes scales."""
    groups={}
    for b in research['benchmarks']:
        if b['metric'] in metric_ids:
            harness='에이전트 조합' if b['metric'] in AGENT_LEVEL else str(b.get('harness'))
            groups.setdefault((b['metric'], str(b.get('version')), harness), {})[(b['model_id'], b.get('effort'))]=b['value']
    if not groups: return None, {}
    # A column prefers the order of metric_ids, then the group with the most entries.
    key=max(groups, key=lambda k: (-metric_ids.index(k[0]), len(groups[k]), k))
    return key, groups[key]

AGENT_LEVEL=('artificial_analysis_coding_agent',)
COLUMNS=(('종합 지능', ('artificial_analysis_intelligence',)), ('터미널 코딩', ('terminal_bench',)),
         ('코드 개발', ('artificial_analysis_coding_agent', 'artificial_analysis_coding', 'swe_bench_pro', 'swe_bench_verified', 'frontiercode')),
         ('업무 자동화', ('automation_bench_aa', 'automation_bench', 'tool_use')))

def _ranking(research, evaluation):
    research=dict(research, benchmarks=[b for b in research['benchmarks'] if comparable(b, evaluation)])
    columns=[(name,)+_column(research, ids) for name, ids in COLUMNS]
    _, costs=_column(research, ('cost_per_task',))
    keys=sorted({k for _, _, values in columns for k in values}, key=lambda k: (-(columns[0][2].get(k) or 0), -(columns[2][2].get(k) or 0), str(k)))
    rows=[[i+1, k[0], k[1] or '미표기']+[values.get(k, LACK) for _, _, values in columns]+[costs.get(k, LACK)] for i, k in enumerate(keys)]
    legend=', '.join('%s = %s %s (%s)'%(name, key[0], key[1], key[2]) for name, key, _ in columns if key)
    return ('열마다 같은 지표·버전·환경의 값만 담는다. '+(legend or '비교 가능한 측정값 없음.')+' 순위는 종합 지능, 코드 개발 순.\n\n'
            +table(['순위', '모델', '추론', '종합 지능', '터미널 코딩', '코드 개발', '업무 자동화', '과제당 비용'], rows))

def _by_effort(research):
    key, values=_column(research, ('artificial_analysis_intelligence',))
    if len(values)<2: key, values=_column(research, ('artificial_analysis_coding', 'terminal_bench'))
    models=sorted({m for m, _ in values})
    rows=[[m]+[values.get((m, e), LACK) for e in LEVELS] for m in models]
    note='지표: %s %s (%s). 강도가 표기되지 않은 측정값은 넣지 않는다.'%key if key else '강도별 측정값 없음.'
    return note+'\n\n'+table(['모델', 'Low', 'Medium', 'High', 'XHigh', 'Max'], rows)

def _reliability(research):
    grouped={}
    for r in research['reliability']: grouped.setdefault((r['model_id'], r.get('effort')), []).append(r)
    urls={s['id']:s['url'] for s in research['sources']}
    rows=[]
    for (model, effort), items in sorted(grouped.items(), key=str):
        by={r['dimension']:r for r in items}
        refs=sorted({urls[s] for r in items for s in r.get('sources', ()) if s in urls})
        lowest=min((r['confidence'] for r in items), key=('low', 'medium', 'high').index)
        rows.append([('공통(실행 환경)' if model=='*' else model)+(' (%s)'%effort if effort else '')]+[RATING[by[d]['rating']] if d in by else LACK for _, d in DIMENSIONS]
                    +[' '.join(refs[:3]), lowest])
    concerns=[]
    for (model, _), items in sorted(grouped.items(), key=str):
        for r in [r for r in items if r['rating'] in ('weak', 'mixed') and r.get('summary')][:3]:
            tag='[실행 환경] ' if r.get('harness_issue') else ''
            text=str(r['summary']).replace('\n', ' ')
            concerns.append('- %s · %s%s: %s'%('공통' if model=='*' else model, tag, r['dimension'], text if len(text)<=240 else text[:237]+'...'))
    out=table(['모델']+[n for n, _ in DIMENSIONS]+['근거', '신뢰도'], rows)
    return out+('\n\n주의할 관찰(근거 URL은 위 표와 출처 목록):\n\n'+'\n'.join(concerns) if concerns else '')

def _pick(candidate): return (candidate['model'], candidate['effort']) if candidate else (LACK, '-')

def _recommendations(comparison):
    rows=[]
    for r in comparison['rows']:
        if r.get('error'): rows.append([r['task'], '-', '-', '-', '-', r['error']]); continue
        best, second=r['recommended'], r['second']
        current=r['current']
        first=_pick(best) if best else (current['model']+' (현재 정책)', current['effort'])
        if best: other=_pick(second)
        else:
            alt=(r['policy_alternatives'] or [[None, None]])[0]
            other=((comparison['models'][alt[0]]['id']+' (현재 정책)') if alt[0] else '-', alt[1] or '-')
        reason='측정 점수 %.3f, 범위 %d%%, 신뢰도 %s'%(best['score'], best['coverage']*100, best['confidence']) if best else '비교할 측정값이 부족해 현재 정책 유지'
        option=r.get('quality_option')
        if option:
            times='비용 비교 불가' if option['cost_ratio'] is None else '현재 대비 비용 %.1f배'%option['cost_ratio']
            reason+='. 품질 대안: %s %s (점수 %.3f, %s, 자동 제안 안 함)'%(option['model'], option['effort'], option['score'], times)
        rows.append([r['task'], first[0], first[1], other[0], other[1], reason])
    return table(['업무', '1순위', '추론 강도', '2순위', '추론 강도', '선정 근거'], rows)

def _conditions(comparison, config, evaluation, research):
    prices=blended_prices(research, evaluation['blended_price'])
    base=min((v for v in prices.values() if v), default=None)
    review=set(config.get('cross_family_review', {}).get('task_types', ()))
    rows=[]
    for r in comparison['rows']:
        if r.get('error'): continue
        chosen=r['current']
        price=prices.get(chosen['model'])
        value=r.get('task_type')
        restrict=[]
        if value in review: restrict.append('구현과 다른 계열')
        if value in config.get('high_risk_types', ()) or value=='security_review': restrict.append('읽기 전용·사람 확인')
        if r['profile']=='root_orchestrator': restrict.append('코드 수정 안 함')
        third=_pick(r.get('third'))
        rows.append([r['task'], '%s %s'%third if r.get('third') else '-', '%.1fx'%(price/base) if price and base else NONE,
                     chosen['confidence'], ', '.join(restrict) or '-',
                     '같은 원인 %d회 실패 시 한 단계 상향'%config['escalation']['reasoning_failures_before_escalation'],
                     '최상위(exceptional) 모델을 시작 모델로 사용, 승인 없는 유료 API'])
    return table(['업무', '3순위', '예상 상대 비용', '신뢰도(현재 배정)', '사용 제한', '상향 조건', '금지 조건'], rows)

def _changes(comparison, ops, config):
    def name(entry): return '%s %s'%(comparison['models'][entry[0]]['id'], entry[1] or '')
    rows=[]
    for op in ops:
        entry=op.get('entry') or op['entries'][0]
        key=op.get('task_type') or op.get('role') or 'level %s'%op.get('level')
        match=next((r for r in comparison['rows'] if not r.get('error') and r.get('change_blocked') is None
                    and str(r.get('task_type') or r.get('role') or 'level %s'%r.get('level'))==str(key)), None)
        before=name([match['current']['alias'], match['current']['effort']]) if match else LACK
        effect=LACK
        if match:
            ratio=match['recommended'].get('cost_ratio')
            effect='점수 +%.3f, 비용 %s'%(match['recommended']['score']-match['current']['score'], '미측정' if ratio is None else '%.1f배'%ratio)
        rows.append([key, before, name(entry), op.get('why'), effect, op.get('risk')])
    return table(['업무', '기존 모델', '변경 모델', '변경 이유', '예상 효과', '위험도'], rows, '변경 제안 없음')

def _lifecycle(comparison, research, scan_changes):
    local={m['id'] for m in comparison['models'].values()}|{s['id'] for s in comparison['states'].values()}
    vendor={m['model_id']:m.get('provider') for m in research['models']}
    kinds={'new':'신규', 'deprecated':'사용 중단 예정', 'retired':'종료', 'price_changed':'요금 변경', 'changed':'변경'}
    rows=[]
    families={(tool, model_family(tool, s['id'])) for s in comparison['states'].values() for tool in ('claude', 'codex') if model_family(tool, s['id'])}
    for c in research['changes']:
        mid=c.get('model_id')
        usable='이 PC에서 확인됨' if mid in local else '확인 안 됨'
        action={'new':'시범 운영(EXPERIMENTAL) 후 승인받아 반영', 'deprecated':'대체 모델 검토', 'retired':'정책에서 제거 검토'}.get(c.get('change'), '보고서 확인')
        # Versions of a family the policy already uses are resolved by the router; only other models wait for approval.
        if c.get('change')=='new' and mid and any(model_family(t, mid) and (t, model_family(t, mid)) in families for t in ('claude', 'codex')):
            action='같은 계열: 이 PC 목록에 있으면 라우터가 자동 해석 (막으려면 버전 고정)'
        rows.append([c.get('provider') or vendor.get(mid), mid, '%s %s'%(kinds.get(c.get('change'), c.get('change')), c.get('date') or ''), usable, action])
    for line in scan_changes or ():
        kind, _, rest=line.partition(':')
        if kind in ('model_added', 'model_removed'):
            rows.append(['-', rest, '이 PC 목록에 추가' if kind=='model_added' else '이 PC 목록에서 사라짐', '-', '호환성 확인'])
    return table(['공급사', '모델', '변경 유형', '적용 가능 여부', '대응 방안'], rows, '변경 없음')

def _excluded(comparison, discovery, research, notes):
    rows=[[g.get('item'), g.get('reason'), g.get('action')] for g in research['gaps']]
    for a in (discovery or {}).get('agents', ()):
        if not a['installed']: rows.append([a['name'], 'UNAVAILABLE: 설치되지 않음', '필요할 때 설치 후 다시 탐색'])
        elif a['status']!='AVAILABLE': rows.append([a['name'], '%s: 로그인·실행 상태를 확인할 수 없음'%a['status'], '로그인 상태 확인'])
    for item in (discovery or {}).get('not_checked', ()):
        rows.append(['Paseo 실행 검증: '+item, 'UNVERIFIED: 모델 실행이 필요', '토큰 사용 승인 후 --verify'])
    blocked={}
    for r in comparison['rows']:
        if r.get('change_blocked') and r['change_blocked']!='already_best': blocked.setdefault(r['change_blocked'], []).append(r['task'])
    for reason, names in sorted(blocked.items()):
        rows.append(['업무 %d건 변경 보류'%len(names), BLOCKED.get(reason, reason), ', '.join(names[:8])+(' 외' if len(names)>8 else '')])
    for n in notes or ():
        rows.append(['운영 이력: '+str(n.get('subject', '')), str(n.get('note', '')), str(n.get('action', '평가 시 참고, 사용자 고정 정책은 유지'))])
    return table(['항목', '사유', '필요한 조치'], rows, '없음')

def _summary(comparison, ops, conflicts, research, evaluation, research_status):
    states=comparison['states']
    new=[c.get('model_id') for c in research['changes'] if c.get('change')=='new']
    pilot=sorted(k for k, s in states.items() if s['state']=='EXPERIMENTAL')
    # Newly announced models outside the families the policy already uses are pilot candidates even before they are installed here.
    families={(tool, model_family(tool, s['id'])) for s in states.values() for tool in ('claude', 'codex') if model_family(tool, s['id'])}
    outside=[m for m in new if m and not any(model_family(t, m) and (t, model_family(t, m)) in families for t in ('claude', 'codex'))]
    pilot=sorted(set(pilot)|set(outside))
    replace=sorted(s['id'] for s in states.values() if s['state']=='DEPRECATED')
    ratios=[]
    for op in ops:
        key=op.get('task_type') or op.get('role') or op.get('level')
        match=next((r for r in comparison['rows'] if not r.get('error') and r.get('change_blocked') is None
                    and (r.get('task_type') or r.get('role') or r.get('level'))==key), None)
        if match and match['recommended'].get('cost_ratio') is not None: ratios.append(match['recommended']['cost_ratio'])
    span='%.1f'%min(ratios) if ratios and round(min(ratios), 1)==round(max(ratios), 1) else '%.1f~%.1f'%(min(ratios), max(ratios)) if ratios else ''
    cost='제안 %d건의 과제당 비용은 현재의 %s배 (벤치마크 기준, 실제 사용량은 미측정)'%(len(ratios), span) if ratios else '변경 제안이 없거나 비용을 비교할 수 없음'
    options=sum(1 for r in comparison['rows'] if not r.get('error') and r.get('quality_option'))
    if options: cost+='. 비용 상한을 넘는 품질 대안이 있는 업무 %d건(6번 표)'%options
    kept=sum(1 for r in comparison['rows'] if not r.get('error'))-len(ops)
    lines=['- 가장 중요한 변화: '+(', '.join('신규 '+m for m in new[:6]) if new else '새로 확인된 모델 없음'),
           '- 유지할 정책: 업무 %d건은 현재 배정 유지. 상향·재시도·교차 검토·권한 규칙은 이 도구가 바꾸지 않음.'%kept,
           '- 변경할 정책: '+('%d건 (7번 표). 승인 전에는 적용하지 않음.'%len(ops) if ops else '없음'),
           '- 시범 운영 대상: '+(', '.join(pilot) or '없음'),
           '- 제거·대체 대상: '+(', '.join(replace) or '없음'),
           '- 비용 영향: '+cost,
           '- 추가 검증 필요: 9번 표 참고'+(', 갱신 필요한 조사 구간: '+', '.join(research_status['stale_sections']) if research_status and research_status['stale_sections'] else '')]
    if conflicts: lines.append('- 업무끼리 선택이 갈려 제안하지 않은 정책 항목: '+', '.join('%s %s'%(c['selector'], c['value']) for c in conflicts))
    return '\n'.join(lines)

def _sources(research):
    rows=sorted(research['sources'], key=lambda s: (s.get('priority') or 9, s['url']))
    return table(['ID', '종류', 'URL', '게시일', '조사일'], [[s['id'], s.get('kind'), s['url'], s.get('published'), s.get('accessed')] for s in rows])

def render(*, config, evaluation, comparison, research, discovery=None, ops=(), conflicts=(), scan_changes=(), research_status=None,
           notes=(), generated_at=None):
    research=research or empty()
    states=', '.join('%s=%s'%(k, s['state']) for k, s in sorted(comparison['states'].items()))
    sections=[
        '# 모델 정책 조사 보고서',
        '- 작성: %s\n- 마지막 조사: %s\n- 현재 정책 버전: %s\n- 기준 호스트: %s\n- 모델 상태: %s'%(
            generated_at or '-', (research.get('collected_at') or '조사 자료 없음'), config['version'], comparison['host'], states),
        '## 1. 설치 환경과 가용 모델', _environment(discovery),
        '## 2. 요금표', _pricing(research, evaluation),
        '## 3. 종합 성능 순위', _ranking(research, evaluation),
        '## 4. 추론 강도별 성능', _by_effort(research),
        '## 5. 실무 신뢰성', _reliability(research),
        '## 6. 업무별 추천', _recommendations(comparison),
        '### 업무별 운영 조건', _conditions(comparison, config, evaluation, research),
        '## 7. 기존 정책 대비 변경', _changes(comparison, list(ops), config),
        '## 8. 신규·종료 모델', _lifecycle(comparison, research, scan_changes),
        '## 9. 제외하거나 확인이 필요한 항목', _excluded(comparison, discovery, research, notes),
        '## 요약', _summary(comparison, list(ops), list(conflicts), research, evaluation, research_status),
        '## 출처', _sources(research)]
    return '\n\n'.join(sections)+'\n'
