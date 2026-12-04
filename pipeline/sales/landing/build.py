"""Rebuild the 着地予想ダッシュボード from the published page + KOS data.

    python3 -I pipeline/sales/landing/build.py --html CURRENT.html --work $WORK --out NEW.html
        [--today YYYY-MM-DD] [--targets pipeline/sales/targets.json]

--today is the new day (JST) whose forecast is made; default = today in JST. The job runs at 0:00,
so "today" has just started and "yesterday" has just closed.

What changes (everything else on the page is kept):
  * yesterday's day record is computed and added to DAYS_CUR (着地結果 = 決済; 予約時点の予想 = the
    forecast this page published at 0:00 yesterday, TODAY.cur; 当日キャンセル = reservations that were
    active at that 0:00 snapshot (TODAY.snap) and are cancelled now). Missing earlier days of the month
    are filled in too (without a snapshot: cancellation timing from the 予約メモ, see aggregate.py).
  * TODAY = forecast for --today from the reservations known now; TARGET = 売上目標の進捗.
  * On the 1st of a month the finished month moves to DAYS_BASE (the reference month), MONTH / EXTRA and
    the model coefficients (TODAY.coef) are recomputed from it, and the new month starts empty.
  * 「9月まとめ」 (SUMMARY, written by hand) is kept as it is. When a month is closed, its 「◯月まとめ」 tab is
    added to SUMMARIES: the numbers are computed here, the sentences come from --summary. Without them
    the numbers are written to --summary-todo and the build stops (exit code 4).
The current month's sales target must be in --targets, otherwise the build stops (exit code 3).
"""
import argparse
import collections
import datetime as dt
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import aggregate  # noqa: E402
import config  # noqa: E402
import page  # noqa: E402
from data import JST, Raw, dlabel, month_days, wd  # noqa: E402

TARGETS = os.path.join(os.path.dirname(HERE), 'targets.json')
from config import LEGACY_SUMMARY  # noqa: E402
TEXT_TEMPLATE = {
    'cmpNote': '', 'weekNote': '',
    'issues': [{'tag': '', 'text': ''} for _ in range(5)],
    'okr': {'objective': '', 'targets': {'ratio': '', 'morning': '', 'multi': '', 'dn': '', 'course': '', 'same': ''}, 'note': ''},
}


class NeedSummary(Exception):
    pass


def missing_text(t, tpl=TEXT_TEMPLATE, path='text'):
    """Paths of the sentences that are still empty (or missing) in a まとめ text block."""
    out = []
    if isinstance(tpl, dict):
        if not isinstance(t, dict):
            return [path]
        for k, v in tpl.items():
            out += missing_text(t.get(k), v, f'{path}.{k}')
    elif isinstance(tpl, list):
        if not isinstance(t, list) or len(t) != len(tpl):
            return [f'{path} ({len(tpl)}件必要)']
        for i, (x, v) in enumerate(zip(t, tpl)):
            out += missing_text(x, v, f'{path}[{i}]')
    elif not (isinstance(t, str) and t.strip()):
        out.append(path)
    return out


def next_ym(ym):
    y, m = map(int, ym.split('-'))
    return f'{y + m // 12}-{m % 12 + 1:02d}'


def label_date(lbl, year):
    m, d = map(int, lbl.split('/'))
    return dt.date(year, m, d)


def ym_of(d):
    return d.strftime('%Y-%m')


def base_from_page(consts):
    """Parameters of the reference month, read from the page's own data (DAYS_BASE, MONTH)."""
    R = consts['DAYS_BASE']
    core = lambda r: r['C'] - r.get('Cex', 0)  # noqa: E731  (the forecast does not include excluded visits)
    div = aggregate.div
    band = statistics.mean(div(abs(core(r) - r['Amorning']), r['Amorning']) for r in R)
    bias = div(sum(core(r) for r in R), sum(r['Amorning'] for r in R), 1) - 1
    sd_wd = {}
    for w in '月火水木金土日':
        rr = [r for r in R if r['wd'] == w]
        if rr:
            sd_wd[w] = {'n': round(statistics.mean(r['sd']['n'] for r in rr), 1),
                        'paid': round(statistics.mean(r['sd']['paid'] for r in rr)), 'days': len(rr)}
    M = consts['MONTH']
    by = consts['MON']['by']
    wds = {m[0]: wd(dt.date(by, int(m[0][:2]), int(m[0][3:]))) for m in M}
    wk = {}
    for m in M:
        wk.setdefault(wds[m[0]], []).append(m[3])

    def loo(m, same):
        o = [x[3] for x in M if x is not m and (wds[x[0]] == wds[m[0]] or not same)]
        return statistics.mean(o)
    return {'coef': consts['TODAY']['coef'], 'band': round(band, 3), 'bias': round(bias, 3),
            'fullBias': round(statistics.mean(div(core(r) - r['Aold'], r['Aold']) for r in R), 3),
            'sd': {'allN': round(statistics.mean(r['sd']['n'] for r in R), 1), 'allPaid': round(sum(r['sd']['paid'] for r in R) / len(R))},
            'sd_wd': sd_wd, 'wavg': {w: round(statistics.mean(v)) for w, v in wk.items()},
            'acc': {'wk': round(statistics.mean(div(abs(m[3] - loo(m, True)), m[3]) for m in M if sum(1 for x in M if wds[x[0]] == wds[m[0]]) > 1), 3),
                    'flat': round(statistics.mean(div(abs(m[3] - loo(m, False)), m[3]) for m in M), 3)}}


def seed(consts):
    """First run on the page as published before automation: give it MON and TODAY.coef."""
    cur = consts['DAYS_CUR'][0]['date'] if consts['DAYS_CUR'] else consts['TARGET']['rows'][0][0]
    b = int(consts['DAYS_BASE'][0]['date'].split('/')[0])
    c = int(cur.split('/')[0])
    y = int(consts['TODAY']['label'][:4])
    mon = {'y': y, 'b': b, 'c': c, 'by': y if b <= c else y - 1, 'calib': '9/1〜9/26' if b == 9 else f'{b}/1〜{b}/{len(consts["DAYS_BASE"])}'}
    T = consts['TODAY']
    if 'coef' not in T:
        # the values the published page used (TODAY.vrate, fillNote, 「初診 ×1.227、再診 ×1.101」)
        T['coef'] = {'vrate': T['vrate'], 'upsell': {'初診': 1.227, '再診': 1.101}, 'fill': {'初診': 23470, '再診': 6369}}
    if 'coefAll' not in T:
        # 補正ロジックの予想 of the day records (「予約金額から決済への倍率 初診 1.01、再診 1.08」「補完単価 23,376円・7,349円」)
        T['coefAll'] = {'vrate': T['vrate'], 'upsell': {'初診': 1.01, '再診': 1.08}, 'fill': {'初診': 23376, '再診': 7349}}
    return mon


def rate_note(mon):
    """How the forecast of the current month's days was made (来院率 up to 10/14, the 予約金額 itself from 10/15)."""
    first = dt.date(mon['y'], mon['c'], 1)
    last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    nr = config.NO_RATE_FROM
    if last < nr:
        return '来院率 初診90%・再診95%'
    if first >= nr:
        return '来院率は掛けず予約金額そのまま'
    prev = nr - dt.timedelta(days=1)
    return f'{prev.month}/{prev.day}までは来院率 初診90%・再診95%、{nr.month}/{nr.day}からは来院率を掛けず予約金額そのまま'


def nomenu_note(mon):
    """How the forecast of the current month's days counted メニュー未入力 (補完 up to 10/31, 0円 from 11/1)."""
    first = dt.date(mon['y'], mon['c'], 1)
    last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    z = config.NOMENU_ZERO_FROM
    if last < z:
        return f"メニュー未入力は{mon['b']}月の未入力の方の実績で補完"
    if first >= z:
        return 'メニュー未入力は0円で見込み'
    prev = z - dt.timedelta(days=1)
    return f'メニュー未入力は{prev.month}/{prev.day}までは補完、{z.month}/{z.day}からは0円で見込み'


def gen_texts(consts, base_days_n, today, at='0:00'):
    """AT: the time of the reservation list TODAY's forecast was made from ('0:00' at 0:30, '8:00' after daily.py --morning)."""
    mon = consts['MON']
    b, c = mon['b'], mon['c']
    cur = consts['DAYS_CUR']
    snap = [d['date'] for d in cur if d['AmSrc'] == 'snapshot']
    recon = [d['date'] for d in cur if d['AmSrc'] == 'recon']
    vis = [d['date'] for d in cur if d['AmSrc'] == 'visitors']
    ex = consts['TODAY'].get('_excl', {})
    parts = []
    if snap:
        parts.append(f'{snap[0]}〜{snap[-1]}は実際に朝お出しした予想' if len(snap) > 1 else f'{snap[0]}は実際に朝お出しした予想')
    by_at = {}
    for d in cur:
        if d['AmSrc'] == 'visitors':
            by_at.setdefault(config.morning_label(label_date(d['date'], mon['y'])), []).append(d['date'])
    for h, vis in sorted(by_at.items(), key=lambda kv: label_date(kv[1][0], mon['y'])):
        parts.append(f'{vis[0]}〜{vis[-1]}' if len(vis) > 1 else vis[0])
        parts[-1] += f'は{h}時点の予約のうち実際に来院した方の予想（当日キャンセルを除く）'
    if recon:
        parts.append(f'{recon[0]}〜{recon[-1]}は予約登録日から朝の時点の予約を再現しています' if len(recon) > 1 else f'{recon[0]}は予約登録日から朝の時点の予約を再現しています')
    g = consts['TARGET']
    ca = consts['TODAY']['coefAll']
    return {
        'sub': (f'（予想＝朝の時点の予約の希望施術メニューの金額。{rate_note(mon)}。{nomenu_note(mon)}（カウンセリングのみの予約を含む）。'
                'スタッフ・インフルエンサーの予約は0円。実決済＝その日に作成された決済の合計。スタッフ・インフルエンサーが実際に払った分と'
                'プリペイドの購入を含み、プリペイドからの支払いは含まない。差額＝実決済 − 予約時点の予想）'),
        'goalFoot': f'予約データのない日は、{b}月の同じ曜日の平均で見込んでいます。日割り目標は、{g["days"]}日すべて営業する前提で等分しています。',
        'cmpFoot': ('、'.join(parts) + '。') if parts else f'{c}月はまだ実績がありません。',
        'tbaseSub': f'{mon["calib"]}の実績から算出',
        'monthHead': f'{b}月の予約金額と決済額（来院者のみ）',
        'fixFill': f"初診 {ca['fill']['初診']:,}円、再診 {ca['fill']['再診']:,}円",
        'fixMult': f"初診 {ca['upsell']['初診']}、再診 {ca['upsell']['再診']}",
        'fixMultNote': f'メニュー入力済みの来院者の{b}月平均です。',
        **({'fixHigh': f"（{b}月は{ca['high'][0]}件、計{ca['high'][1]:,}円が決済0円）"} if ca.get('high') else {}),
        'footPast': (f'データ：KOS OpenAPI（予約・決済・購入・施術・プリペイドの統計）から自動で集計しています（{today.month}/{today.day} {at}更新）。'
                     f'スタッフ（患者カテゴリ「NaA+HPMS」）と、インフルエンサー・PR枠（カテゴリ「インフルエンサー」ほか）の来院は、予想・客単価などの分析から除いています'
                     + (f'（{c}月：スタッフ{ex.get("staff", [0, 0])[0]}件・決済{ex.get("staff", [0, 0])[1]:,}円、インフルエンサー・PR{ex.get("influencer", [0, 0])[0]}件・決済{ex.get("influencer", [0, 0])[1]:,}円）' if ex else '')
                     + '。着地結果（実決済）は、その日に作成された決済の合計です。これらの方が実際に支払った金額（スタッフは社割後の金額、インフルエンサーは追加施術など）と'
                     'プリペイドの購入を含み、プリペイドからの支払いは含みません（購入したときに計上済み）。取消・返金は処理した日に引いています。売上目標の進捗も同じ金額で計算しています。'
                     + (f'予約時点の予想は、毎日8:00時点の予約から出した予想です（0:30に0:00時点の予約で仮の予想を出し、8:00時点の予約で確定します。'
                        f'{dlabel(config.MORNING_CUT_FROM - dt.timedelta(days=1))}までは0:00時点、それより前の日は予約登録日から再現）。'
                        '当日キャンセルは、8:00時点で有効だった予約のうち、その日にキャンセル・ノーショーになったものです'
                        f'（{dlabel(config.MORNING_CUT_FROM - dt.timedelta(days=1))}までは0:00時点。記録がない日は、予約状態「ノーショー」と予約メモの記載から判定）。'
                        if today >= config.MORNING_CUT_FROM else
                        '予約時点の予想は、毎日0:00時点の予約から出した予想です（それより前の日は予約登録日から再現）。当日キャンセルは、0:00時点で有効だった予約のうち、その日にキャンセル・ノーショーになったものです（0:00時点の記録がない日は、予約状態「ノーショー」と予約メモの記載から判定）。')
                     + '同じ日の別時間への振替は来院として数えています。売れた施術は施術実施額（施術チケット決済金額）で集計し、診察・麻酔・指名料は除いています。患者名は表示していません。'),
        'footToday': ('データ：予想・客単価・要因の分析は、スタッフとインフルエンサー・PR枠の来院を除いた数字です。着地結果（実決済）と売上目標の進捗は、これらの方が実際に払った分も含む、その日に作成された決済の合計です（プリペイドの購入を含み、プリペイドからの支払いは含みません）。'
                      f'KOS OpenAPI の予約データ（{today.month}/{today.day} {at}時点）。来院予定は、予約・来院・完了の予約（同じ日の振替は1件として数える）です。患者名は表示していません。'),
    }


def excl_counts(raw, days):
    out = {}
    from data import excluded, paid
    for d in days:
        for r in raw.sched.get(d, []):
            k = excluded(r)
            if k and r['reservationStatus'] in ('COMPLETED', 'IN_PROGRESS'):
                e = out.setdefault(k, [0, 0])
                e[0] += 1
                e[1] += paid(r)
    return out


def build(html, raw, today, targets, summary_text=None):
    consts = page.get_consts(html)
    if not page.is_migrated(html):
        mon = seed(consts)
        html = page.migrate(html, mon)
        consts['MON'] = mon
    html = page.migrate_rc(page.migrate_definitions(page.migrate_nomenu_zero(page.migrate_norate(page.migrate_live(page.migrate_summaries(html))))))
    consts.setdefault('SUMMARIES', [])
    mon = consts['MON']
    T0 = consts['TODAY']
    yday = today - dt.timedelta(days=1)
    cur_ym = f'{mon["y"]}-{mon["c"]:02d}'
    # 1. close the days of the current month up to yesterday (append-only; yesterday is always recomputed)
    have = {d['date'] for d in consts['DAYS_CUR']}
    days_cur = [e for e in month_days(cur_ym) if e <= yday]
    recs = {d['date']: d for d in consts['DAYS_CUR']}
    morning = dict(consts['TARGET'].get('morning') or {})
    for e in days_cur:
        if dlabel(e) in have and e != yday:
            continue
        if not raw.sched.get(e):
            raise SystemExit(f'STOP: no KOS reservation data for {e} in $WORK/raw; fetch it first')
        bad = aggregate.treatment_price_problem(raw, e)
        if bad:
            raise SystemExit(f'STOP: 施術データの価格がまだ反映されていないようです（{bad}）。時間をおいて再実行してください')
        snap = T0.get('snap') if T0.get('date') == dlabel(e) else None
        m = T0['cur'] if T0.get('date') == dlabel(e) else morning.get(dlabel(e))
        recs[dlabel(e)] = aggregate.day_record(raw, e, snap=snap, morning=m, pay_based=True)
        recs[dlabel(e)]['cal'] = round(cal_of(raw, e, T0['coefAll']))
    consts['DAYS_CUR'] = [recs[k] for k in sorted(recs, key=lambda s: tuple(map(int, s.split('/'))))]
    # published days from config.NOMENU_ZERO_FROM made with メニュー未入力 filled: restate them once to the 0円 rule
    for key, year in (('DAYS_BASE', mon['by']), ('DAYS_CUR', mon['y'])):
        for rec in consts[key]:
            restate_nomenu(raw, rec, label_date(rec['date'], year), T0['coefAll'])
    # 再診・初診別の想定と実績 (2026-12-02): published days from config.MORNING_VISITORS_FROM get it once
    for key, year in (('DAYS_BASE', mon['by']), ('DAYS_CUR', mon['y'])):
        for rec in consts[key]:
            e = label_date(rec['date'], year)
            if ('byT' not in rec or 'rc' not in rec['byT']) and 'payC' in rec and e >= config.MORNING_VISITORS_FROM:
                if not raw.sched.get(e):
                    raise SystemExit(f'STOP: no KOS reservation data for {e} in $WORK/raw (needed for 再診・初診別); fetch it first')
                rec['byT'] = aggregate.by_type(raw, e)
    # published days made before the excluded visits' own payments were counted: add them once
    for key, year in (('DAYS_BASE', mon['by']), ('DAYS_CUR', mon['y'])):
        for rec in consts[key]:
            if 'Cex' not in rec:
                restate(raw, rec, label_date(rec['date'], year))
    # 2. month rollover: today is in a new month -> the finished month becomes the reference month
    if ym_of(today) != cur_ym:
        if len(consts['DAYS_CUR']) != len(month_days(cur_ym)):
            raise SystemExit(f'STOP: {cur_ym} is not complete ({len(consts["DAYS_CUR"])} days); not rolling over')
        bdays = month_days(cur_ym)
        consts['DAYS_BASE'] = consts['DAYS_CUR']
        consts['DAYS_CUR'] = []
        consts['MONTH'] = aggregate.month_chart(raw, bdays)
        consts['EXTRA'] = aggregate.extra(raw, bdays)
        bs = aggregate.base_stats(raw, bdays, consts['DAYS_BASE'])
        T0['coef'], T0['coefAll'] = bs['coef'], bs['coefAll']
        mon = {'y': today.year, 'b': bdays[0].month, 'c': today.month, 'by': bdays[0].year,
               'calib': f'{bdays[0].month}/1〜{bdays[0].month}/{bdays[-1].day}'}
        consts['MON'] = mon
        morning = {}
        prev_total = sum(aggregate.pay_day(raw, e) for e in bdays)
    else:
        bdays = [label_date(d['date'], mon['by']) for d in consts['DAYS_BASE']]
        prev_total = consts['TARGET']['prev']['total']
    base = base_from_page(consts)
    # 3. today's forecast and the sales target
    ym = ym_of(today)
    goal = targets.get(ym)
    if not goal:
        sys.stderr.write(f'STOP: no sales target for {ym} in targets.json. Ask for it and add "{ym}": <yen>.\n')
        sys.exit(3)
    T = aggregate.today_record(raw, today, base)
    T['coefAll'] = T0['coefAll']
    T['_excl'] = {k: v for k, v in excl_counts(raw, [label_date(d['date'], mon['y']) for d in consts['DAYS_CUR']]).items()}
    morning[dlabel(today)] = T['cur']
    consts['TODAY'] = T
    consts['TARGET'] = aggregate.target(raw, ym, today, T['cur'], goal, base, morning, prev_total, f'{mon["b"]}月', bdays)
    # 4. 「◯月まとめ」 of the reference month, once it is closed (numbers here, sentences from SUMMARY_TEXT)
    base_ym = f"{mon['by']}-{mon['b']:02d}"
    if base_ym != LEGACY_SUMMARY and base_ym not in {s_['key'] for s_ in consts['SUMMARIES']}:
        nym = next_ym(base_ym)
        S = aggregate.month_summary(raw, base_ym, consts['DAYS_BASE'], targets.get(base_ym),
                                    {'label': f'{int(nym[5:])}月', 'target': targets.get(nym), 'days': len(month_days(nym))})
        st = summary_text if summary_text and summary_text.get('month') == base_ym else None
        if st is None or missing_text(st.get('text')):
            raise NeedSummary({'month': base_ym, 'label': S['label'], 'numbers': S, 'facts': aggregate.summary_facts(S),
                               'missing': missing_text((st or {}).get('text')),
                               'text': (st or {}).get('text') or json.loads(json.dumps(TEXT_TEMPLATE))})
        S['text'] = st['text']
        consts['SUMMARIES'].append(S)
    # 5. write
    texts = gen_texts(consts, len(bdays), today)
    del T['_excl']
    out = page.set_consts(html, {k: consts[k] for k in ['DAYS_BASE', 'DAYS_CUR', 'MON', 'MONTH', 'TODAY', 'EXTRA', 'TARGET', 'SUMMARIES']})
    out = page.set_gen(out, texts)
    out = page.set_month_svg_label(out, f'{mon["b"]}月1日から{len(consts["MONTH"])}日の日別、来院者の予約金額と決済額')
    return out, consts


def restate(raw, rec, d):
    """着地結果（来院ベース）を「除外来院の自費分を含む」定義にそろえる。足す額 = API の新しい定義の値 − 公開値
    (the published value already held part of it on days where the page had kept a paying influencer / staff visit)."""
    from data import excluded, paid
    if not raw.sched.get(d):
        raise SystemExit(f'STOP: no KOS reservation data for {d} in $WORK/raw (needed to restate {rec["date"]}); '
                         f'fetch that month first (daily.py does this)')
    x = aggregate.Day(raw, d)
    exv = [r for r in x.excl if r['reservationStatus'] in ('COMPLETED', 'IN_PROGRESS')]
    amount = sum(paid(r) for r in exv)
    new_c = sum(paid(r) for r in x.visited) + amount
    aggregate.add_excluded(rec, amount, len(exv), sum(1 for r in exv if paid(r) > 0), step=new_c - rec['C'])
    if 'payC' in rec:  # the published value stopped at the export time of that evening; use the closed day
        pb = aggregate.pay_bridge(raw, d)
        if pb['total'] != rec['payC']:
            rec['payC'] = pb['total']
            rec['payNote'] = aggregate.pay_note(pb, rec['prep'], rec['C'])


def restate_nomenu(raw, rec, d, coef_all):
    """Restate a closed day published with メニュー未入力 filled (wf step 「未入力の補完」) to the 0円 rule
    (config.NOMENU_ZERO_FROM). From the published values: A (当日基準: missN reservations × avg out), the waterfall
    (当日キャンセル / 未入力の決済), the 「メニュー未入力」 sentence. From the API (they do not depend on the 0:00
    snapshot): Amorning (visits booked before 0:00), Aold. cal: the fill of the reservations without a menu taken out.
    C, upS, dnS, zsum and everything else stay as published. Returns True if the record changed."""
    import re
    from data import paid, reserved_at, resv, vtype
    if not config.nomenu_zero(d) or rec['wf'][2][0] != '未入力の補完':
        return False
    if not raw.sched.get(d):
        raise SystemExit(f'STOP: no KOS reservation data for {d} in $WORK/raw (needed to restate {rec["date"]}); fetch it first')
    R = config.rate(d)
    n = int(re.match(r'未入力(\d+)件', rec['wfnotes'][2]).group(1))  # visits without a menu, as published
    # 来院予定 = 来院 + 当日キャンセル: its 予約金額 and the unrounded average the published forecast filled with
    plan_resv = rec['resvV'] + sum(s['amt'] for s in rec['same'])
    avg = plan_resv / (rec['bookN'] - rec['missN']) if rec['bookN'] > rec['missN'] else 0
    rec['A'] = round(sum(R[t['t']] * t['resv'] for t in rec['typ']) + sum(R[s['who']] * s['amt'] for s in rec['same']))
    rec['wf'][0][1] = rec['A']
    rec['wf'][1][1] = round(sum(t['resv'] for t in rec['typ']) - rec['A'])
    rec['wf'][2] = ['未入力の決済', round(rec['wf'][2][1] + n * avg)]
    rec['wfnotes'][2] = f'未入力{n}件（予想は0円）'
    x = aggregate.Day(raw, d)
    vis = x.visited
    rec['Amorning'] = round(aggregate.forecast([r for r in vis if reserved_at(r) < x.cut], 0, d))
    rec['Aold'] = round(aggregate.forecast(x.full, 0, d))
    if rec.get('cal') is not None:
        fill = coef_all['fill']
        out = sum(coef_all['vrate'][vtype(r)] * fill[vtype(r)] for r in vis if resv(r) == 0)
        out += sum(coef_all['vrate'][s['who']] * fill[s['who']] for s in rec['same'] if not s['amt'])
        rec['cal'] = round(rec['cal'] - out)
    for f in rec['factors']:
        if f['k'] == 'メニュー未入力' and n:
            m = re.search(r'うち(\d+)件は決済0円', f['text'])
            nz = m.group(1) if m else sum(1 for r in vis if resv(r) == 0 and paid(r) == 0)
            f['v'] = rec['wf'][2][1]
            f['text'] = f"メニュー未入力の来院{n}件は予想に含めず（0円）、実際の決済は計{aggregate.yen(rec['wf'][2][1])}円でした（うち{nz}件は決済0円）。"
        elif f['k'] in ('当日キャンセル', '来院率'):
            f['v'] = rec['wf'][1][1]
    return True


def restate_today_nomenu(raw, consts, today):
    """Restate TODAY (published at 0:00 with メニュー未入力 filled) to the 0円 rule: the forecast becomes the 予約金額
    of the 0:00 reservations (TODAY.byType amounts), 上乗せ補正 likewise; 総予約数基準 from the API (the 0:00
    reservations of TODAY.snap + those already cancelled before 0:00). TARGET's 本日 and morning entry follow.
    Returns True if TODAY changed."""
    from data import excluded, reserved_at, resv
    T = consts['TODAY']
    if T['date'] != dlabel(today) or not config.nomenu_zero(today) or T.get('nomenuZero') or T.get('final'):
        return False
    R = config.rate(today)
    coef = T['coef']
    for t in config.TYPES:
        T['byType'][t]['cal'] = round(R[t] * T['byType'][t]['amt'] * coef['upsell'][t])
    T['cur'] = round(sum(R[t] * T['byType'][t]['amt'] for t in config.TYPES))
    T['raw'] = T['cur']
    T['cal'] = sum(T['byType'][t]['cal'] for t in config.TYPES)
    snap = set(T.get('snap') or [])
    day0 = dt.datetime.combine(today, dt.time(), JST)
    rows = [r for r in raw.sched.get(today, []) if not excluded(r)]
    at0 = [r for r in rows if r['scheduleId'][:8] in snap]
    before = [r for r in rows if r['scheduleId'][:8] not in snap and r['reservationStatus'] in config.CANCELLED and reserved_at(r) < day0]
    if len(at0) != T['active'] or len(at0) + len(before) != T['fullN']:
        raise SystemExit(f"STOP: the KOS data of {today} does not match TODAY ({len(at0)}/{T['active']} reservations of the 0:00 snapshot, "
                         f"{len(at0) + len(before)}/{T['fullN']} with cancellations); not restating today's forecast")
    T['full'] = round(aggregate.forecast(at0 + before, 0, today))
    T['fillNote'] = f"メニュー未入力の{T['noneN']}件は0円で見込んでいます。"
    T['nomenuZero'] = True
    G = consts['TARGET']
    for r in G['rows']:
        if r[3] == 'today':
            r[2] = T['cur']
    G['morning'][dlabel(today)] = T['cur']
    return True


def restate_nomenu_page(html, raw, today):
    """--restate-nomenu: restate the closed days from config.NOMENU_ZERO_FROM and today's forecast (published before the
    0円 rule) without closing a day. Everything else stays as published."""
    html = page.migrate_rc(page.migrate_definitions(page.migrate_nomenu_zero(page.migrate_norate(page.migrate_live(page.migrate_summaries(html))))))
    consts = page.get_consts(html)
    mon = consts['MON']
    done = []
    for key, year in (('DAYS_BASE', mon['by']), ('DAYS_CUR', mon['y'])):
        for rec in consts[key]:
            if restate_nomenu(raw, rec, label_date(rec['date'], year), consts['TODAY']['coefAll']):
                done.append(rec['date'])
    if restate_today_nomenu(raw, consts, today):
        done.append(f"本日{consts['TODAY']['date']}")
    out = page.set_consts(html, {k: consts[k] for k in ['DAYS_BASE', 'DAYS_CUR', 'TODAY', 'TARGET']})
    out = page.set_gen(out, {'sub': gen_texts(consts, len(consts['DAYS_BASE']), today)['sub']})
    return out, done, consts


REPAIR_FIELDS = ('trTop', 'trCnt', 'trTot', 'kpi', 'swings', 'zeros', 'push', 'prep', 'hasTr', 'hasPrep')
REPAIR_FACTOR_TEXT = ('増額', '減額', '決済0円')  # their sentences name the treatments actually done


def repair(html, raw, labels):
    """Rebuild the 施術・購入・プリペイド-based items of closed days from the API (修理).
    Kept as published: everything from the 0:00 forecast and the snapshot (Amorning, A, Aold, sameN, plan,
    same, wf, …) and the amounts (C, payC). Replaced: REPAIR_FIELDS, and the sentences (not the amounts) of
    the 増額 / 減額 / 決済0円 factors."""
    consts = page.get_consts(html)
    mon = consts['MON']
    changed = {}
    for lbl in labels:
        for key, year in (('DAYS_BASE', mon['by']), ('DAYS_CUR', mon['y'])):
            rec = next((r for r in consts[key] if r['date'] == lbl), None)
            if rec is None:
                continue
            d = label_date(lbl, year)
            bad = aggregate.treatment_price_problem(raw, d)
            if bad:
                raise SystemExit(f'STOP: the API data is still incomplete: {bad}')
            new = aggregate.day_record(raw, d, morning=rec.get('Am0', rec['Amorning']), pay_based='payC' in rec)
            old = {f: rec.get(f) for f in REPAIR_FIELDS}
            for f in REPAIR_FIELDS:
                if f in new:
                    rec[f] = new[f]
            texts = {f['k']: f['text'] for f in new['factors']}
            for f in rec['factors']:
                if f['k'] in REPAIR_FACTOR_TEXT and f['k'] in texts:
                    f['text'] = texts[f['k']]
            changed[lbl] = (old, {f: rec.get(f) for f in REPAIR_FIELDS})
            break
        else:
            raise SystemExit(f'STOP: {lbl} is not on the page')
    return page.set_consts(html, {'DAYS_BASE': consts['DAYS_BASE'], 'DAYS_CUR': consts['DAYS_CUR']}), changed


def cal_of(raw, d, coef):
    """補正ロジックの予想: 来院予定 × 前月の来院率 × (予約金額 × 前月の上乗せ率, 未入力は前月の未入力の実績、
    config.NOMENU_ZERO_FROM からは0円)."""
    x = aggregate.Day(raw, d)
    from data import resv, vtype
    fill = {t: 0 for t in config.TYPES} if config.nomenu_zero(d) else coef['fill']
    return sum(coef['vrate'][vtype(r)] * (resv(r) * coef['upsell'][vtype(r)] if resv(r) else fill[vtype(r)]) for r in x.plan)


INTRADAY_FIELDS = ('done', 'wait', 'doneT', 'hours', 'live')


def intraday(html, raw, today, now, as_of=None):
    """日中の更新（12・14・16・18・20時）: the 0:30 forecast stays exactly as published. Refreshed:
    * TODAY.live — the page's own 「現時点の決済」 block: 決済ベース so far, 来院（来院ベース）, the remaining
      reservations and the 着地見込み (= 現時点の決済 + remaining reservations × the 0:30 forecast's rates and
      coefficients), 売れた施術, 高単価施術, プリペイド, all as of the KOS data time;
    * 来院済み / これから (done, wait, doneT, the hours chart) on the reservations of the 0:00 snapshot;
    * the 「…時点」 note of the footer.
    当日キャンセル (sameN) is left alone (the page shows 来院予定 = active + sameN; active must not change).
    Nothing else changes: DAYS_*, TARGET, TODAY's forecast, coefficients, snapshot.
    AS_OF (aware datetime): replay an earlier hour of a finished day — the data must have been fetched up to
    that time (fetch.py --until); a reservation counts as 来院 if it was received by then."""
    from data import JST, excluded, jst, money, paid, resv, start, vtype
    html = page.migrate_rc(page.migrate_definitions(page.migrate_nomenu_zero(page.migrate_norate(page.migrate_live(html)))))
    consts = page.get_consts(html)
    T = consts['TODAY']
    if T['date'] != dlabel(today):
        raise SystemExit(f"STOP: the page shows {T['date']}, not {dlabel(today)}; the 0:30 run has to make today's forecast first")
    allrows = raw.sched.get(today, [])
    if as_of is not None:
        payers = {t['visitorId'] for t in raw.tx.get(today, [])}

        def at(r):
            rec = jst(r.get('receptionDateTimeUtc'))
            if rec and rec <= as_of:
                st = 'COMPLETED' if (r['visitorId'] in payers or paid(r) == 0) else 'IN_PROGRESS'
            else:
                st = r['reservationStatus'] if r['reservationStatus'] in config.CANCELLED else 'RESERVED'
            return dict(r, reservationStatus=st)
        allrows = [at(r) for r in allrows]
        data_time = as_of
    else:
        stamps = [jst(t.get('lastUpdatedPaymentDateTimeUtc')) for t in raw.tx.get(today, [])]
        stamps += [jst(p.get('createdDateTimeUtc')) for p in raw.purchase.get(today, [])]
        stamps += [jst(p.get('completedDateTimeUtc')) for p in raw.proc.get(today, [])]
        stamps += [jst(r.get('receptionDateTimeUtc')) for r in allrows]
        nowdt = dt.datetime.now(JST)
        stamps = [x for x in stamps if x and x <= nowdt]
        data_time = max(stamps) if stamps else nowdt  # no result yet today: as of now
    cut = data_time.strftime('%H:%M')
    snap = set(T.get('snap') or [])
    core = [r for r in allrows if not excluded(r)]
    rows = [r for r in core if (r['scheduleId'][:8] in snap if snap else True)]
    if snap and as_of is None and len({r['scheduleId'][:8] for r in rows}) < len(snap) * 0.9:
        raise SystemExit(f'STOP: only {len(rows)} of the {len(snap)} reservations of the 0:00 snapshot are in the KOS data')
    done = [r for r in rows if r['reservationStatus'] in config.VISITED]
    wait = [r for r in rows if r['reservationStatus'] == 'RESERVED']
    hrs = {h[0]: [h[0], 0, 0] for h in T['hours']}
    for r in done + wait:
        h = f'{start(r).hour:02d}'
        e = hrs.setdefault(h, [h, 0, 0])
        e[1 if r in done else 2] += 1
    # 現時点の決済 and the rest of the day (every reservation of today, same-day bookings included)
    visited = [r for r in core if r['reservationStatus'] == 'COMPLETED']
    inprog = [r for r in core if r['reservationStatus'] == 'IN_PROGRESS']
    ex_paid = sum(paid(r) for r in allrows if excluded(r) and r['reservationStatus'] == 'COMPLETED')
    vbase = sum(paid(r) for r in visited)
    pay = aggregate.pay_day(raw, today)
    coef, rate = T['coef'], config.rate(today)
    future = [r for r in core if r['reservationStatus'] == 'RESERVED' and start(r).strftime('%H:%M') >= cut] + inprog
    past = [r for r in core if r['reservationStatus'] == 'RESERVED' and start(r).strftime('%H:%M') < cut]
    fill = {t: 0 for t in config.TYPES} if config.nomenu_zero(today) else coef['fill']
    base = sum(rate[vtype(r)] * (resv(r) or fill[vtype(r)]) for r in future)
    upb = sum(rate[vtype(r)] * (resv(r) * coef['upsell'][vtype(r)] if resv(r) else fill[vtype(r)]) for r in future)
    bad = aggregate.treatment_price_problem(raw, today)
    if bad:
        raise SystemExit(f'STOP: 施術データの価格がまだ反映されていないようです（{bad}）。この回は公開しません')
    tasks = aggregate.proc_tasks(raw, today)
    tr = collections.defaultdict(lambda: [set(), 0])
    for vid, ts in tasks.items():
        for t in ts:
            k = aggregate.prod_name(t)
            tr[k][0].add(vid)
            tr[k][1] += money(t.get('ticketPriceV2'))
    top = sorted(([k, len(v[0]), round(v[1])] for k, v in tr.items()), key=lambda a: -a[2])[:5]
    payers_ = [r for r in visited if paid(r) > 0]
    kinds = [len({t.get('productTitle') for t in tasks.get(r['visitorId'], [])}) for r in payers_]
    buys = [e for e in raw.prepaid.get(today, []) if e.get('chargingAmountType') == 'BALANCE' and e['chargingType'] == 'CHARGE']
    hp = aggregate.hpb_sold(raw, today, cut)
    live = {'asof': f'{cut}時点のデータ', 'cut': cut, 'noTime': False, 'basisLabel': T.get('asof') or '0:00時点',
            'paid': pay, 'paidVisit': vbase + ex_paid, 'vis': len(visited),
            'aov': round(vbase / len(visited)) if visited else 0,
            'fut': {'n': len(future), 'T': {t: sum(1 for r in future if vtype(r) == t) for t in ('初診', '再診')},
                    'resv': sum(resv(r) for r in future), 'base': round(base)},
            'land': round(pay + base), 'landUp': round(pay + upb), 'up': round(upb / base, 3) if base else 1.0,
            'top': top, 'multi': round(sum(1 for k in kinds if k >= 2) / len(kinds), 3) if kinds else 0,
            'hpSold': hp if hp['n'] else None, 'incN': len(inprog),
            'prepBuy': [len(buys), sum(money(e.get('chargingAmountV2')) for e in buys)], 'pastN': len(past)}
    new = {'done': len(done), 'wait': len(wait), 'doneT': {t: sum(1 for r in done if vtype(r) == t) for t in ('初診', '再診')},
           'hours': [hrs[k] for k in sorted(hrs)], 'live': live}
    T2 = dict(T, **new)
    now = cut
    out = page.set_consts(html, {'TODAY': T2})
    foot = (f'データ：予想・客単価・要因の分析は、スタッフとインフルエンサー・PR枠の来院を除いた数字です。着地結果（実決済）と売上目標の進捗は、これらの方が実際に払った分も含む、その日に作成された決済の合計です（プリペイドの購入を含み、プリペイドからの支払いは含みません）。'
            f'KOS OpenAPI の予約データ（{today.month}/{today.day} {T.get("asof") or "0:00時点"}。現時点の決済・来院済みの件数は{now}時点のデータ）。'
            f'来院予定は、予約・来院・完了の予約（同じ日の振替は1件として数える）です。患者名は表示していません。')
    out = page.set_gen(out, {'footToday': foot})
    # guard: nothing but the result fields may have changed
    c2 = page.get_consts(out)
    for k, v in consts.items():
        if k == 'TODAY':
            bad = [f for f in set(v) | set(c2[k]) if f not in INTRADAY_FIELDS and v.get(f) != c2[k].get(f)]
        else:
            bad = [k] if v != c2[k] else []
        if bad:
            raise SystemExit(f'STOP: intraday update would change {bad}')
    return out, T, T2


def morning(html, raw, today):
    """朝の更新（8:25 JST、config.MORNING_CUT_FROM から）: make today's forecast again from the reservations booked
    before 8:00 (config.morning_cut) and keep them as the snapshot for 当日キャンセル. Changed: TODAY (forecast,
    reservations, snapshot), TARGET's 本日 row and morning entry, the 「…時点」 of the footers. Nothing else:
    the closed days, coefficients and the month stay as the 0:30 run made them. Returns None when TODAY is already
    the 8:00 forecast."""
    html = page.migrate_rc(page.migrate_definitions(page.migrate_nomenu_zero(page.migrate_norate(page.migrate_live(html)))))
    consts = page.get_consts(html)
    T0 = consts['TODAY']
    if T0['date'] != dlabel(today):
        raise SystemExit(f"STOP: the page shows {T0['date']}, not {dlabel(today)}; the 0:30 run has to make today's forecast first")
    if today < config.MORNING_CUT_FROM:
        raise SystemExit(f'STOP: the 8:00 forecast starts on {config.MORNING_CUT_FROM} (config.MORNING_CUT_FROM)')
    at = config.morning_label(today)
    if T0.get('asof') == f'{at}時点':
        return None
    if T0.get('live') or T0.get('final'):
        raise SystemExit("STOP: today's results are already on the page (日中の更新); not changing the forecast now")
    rows = raw.sched.get(today, [])
    ids = {r['scheduleId'][:8] for r in rows}
    snap0 = set(T0.get('snap') or [])
    if not rows or len(snap0 & ids) < len(snap0) * 0.9:
        raise SystemExit(f'STOP: only {len(snap0 & ids)} of the {len(snap0)} reservations of the 0:00 snapshot are in the KOS data')
    T = aggregate.today_record(raw, today, base_from_page(consts), now_label=f'{at}時点', cut=config.morning_cut(today))
    T['coefAll'] = T0['coefAll']
    T = {**{k: v for k, v in T0.items() if k not in T}, **T}
    G = consts['TARGET']
    for r in G['rows']:
        if r[3] == 'today':
            r[2] = T['cur']
    G['morning'][dlabel(today)] = T['cur']
    out = page.set_consts(html, {'TODAY': T, 'TARGET': G})
    md = f'{today.month}/{today.day}'
    out = out.replace(f'（{md} 0:00更新）', f'（{md} {at}更新）').replace(f'（{md} 0:00時点）', f'（{md} {at}時点）')
    # guard: nothing but TODAY and TARGET's today entries may have changed
    c2 = page.get_consts(out)
    old = page.get_consts(html)
    for k in old:
        if k == 'TODAY':
            continue
        if k == 'TARGET':
            a_, b_ = json.loads(json.dumps(old[k])), json.loads(json.dumps(c2[k]))
            for g in (a_, b_):
                g['rows'] = [r for r in g['rows'] if r[3] != 'today']
                g['morning'].pop(dlabel(today), None)
            if a_ != b_:
                raise SystemExit('STOP: the 8:00 update would change TARGET beyond today')
        elif old[k] != c2[k]:
            raise SystemExit(f'STOP: the 8:00 update would change {k}')
    return out, T0, T


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--html', required=True)
    ap.add_argument('--work', default=os.environ.get('WORK', '/tmp/sales-work/landing'))
    ap.add_argument('--out', required=True)
    ap.add_argument('--today', help='JST date of the new day (default: today in JST)')
    ap.add_argument('--targets', default=TARGETS)
    ap.add_argument('--summary', help='summary_todo.json whose "text" has been written (makes the 月まとめ tab)')
    ap.add_argument('--summary-todo', help='where to write the numbers when a 月まとめ is needed (default $WORK/summary_todo.json)')
    ap.add_argument('--intraday', action='store_true', help='日中の更新: refresh only the results of today (see intraday())')
    ap.add_argument('--repair-day', nargs='+', metavar='M/D', help='修理: rebuild the 施術・購入-based items of these closed days from the API')
    ap.add_argument('--as-of', metavar='HH:MM', help='with --intraday: replay this time of a finished day (data fetched with --until)')
    ap.add_argument('--morning', action='store_true', help='朝の更新 (8:25): make today\'s forecast again from the reservations booked before 8:00')
    ap.add_argument('--restate-nomenu', action='store_true', help='restate the published days from config.NOMENU_ZERO_FROM and '
                    "today's forecast to メニュー未入力 = 0円 (no day is closed)")
    a = ap.parse_args()
    os.umask(0o077)
    today = dt.date.fromisoformat(a.today) if a.today else dt.datetime.now(JST).date()
    html = open(a.html, encoding='utf-8').read()
    if a.repair_day:
        out, changed = repair(html, Raw(a.work), a.repair_day)
        open(a.out, 'w', encoding='utf-8').write(out)
        for lbl, (old, new) in changed.items():
            print(f"repaired {lbl}: 売れた施術 {old['trTot']} → {new['trTot']}; 施術数/人 {old['kpi'].get('tpp')} → {new['kpi'].get('tpp')}, "
                  f"2施術以上 {old['kpi'].get('multi')} → {new['kpi'].get('multi')}")
        return
    if a.restate_nomenu:
        out, done, c = restate_nomenu_page(html, Raw(a.work), today)
        open(a.out, 'w', encoding='utf-8').write(out)
        print(f"restated (メニュー未入力 = 0円): {', '.join(done) or 'nothing'}; 本日{c['TODAY']['date']}の予想 {c['TODAY']['cur']:,}円")
        return
    if a.morning:
        res = morning(html, Raw(a.work), today)
        if res is None:
            open(a.out, 'w', encoding='utf-8').write(html)
            print(f'NOTHING TO DO: the page already shows the {config.morning_label(today)} forecast for {today}')
            return
        out, T0, T = res
        open(a.out, 'w', encoding='utf-8').write(out)
        print(f"built {a.out} (morning, {T['asof']}): {T['date']}の予想 {T0['cur']:,}円 → {T['cur']:,}円, "
              f"予約 {T0['active']}→{T['active']}件（キャンセル済み {T0['cancN']}→{T['cancN']}件）")
        return
    if a.intraday:
        now = dt.datetime.now(JST).strftime('%H:%M')
        as_of = dt.datetime.combine(today, dt.time(*map(int, a.as_of.split(':'))), JST) if a.as_of else None
        out, T, T2 = intraday(html, Raw(a.work), today, now, as_of)
        open(a.out, 'w', encoding='utf-8').write(out)
        L = T2['live']
        print(f"built {a.out} (intraday, {L['asof']}): 現時点の決済 {L['paid']:,}円（来院ベース {L['paidVisit']:,}円、来院{L['vis']}件）, "
              f"残り{L['fut']['n']}件, 着地見込み {L['land']:,}円; {T2['date']}の予想 {T2['cur']:,}円（変更なし）, "
              f"来院済み {T['done']}→{T2['done']}件, これから {T['wait']}→{T2['wait']}件")
        return
    targets = config.load_targets(a.targets)
    st = json.load(open(a.summary)) if a.summary else None
    try:
        out, c = build(html, Raw(a.work), today, targets, st)
    except NeedSummary as e:
        todo = a.summary or a.summary_todo or os.path.join(a.work, 'summary_todo.json')
        json.dump(e.args[0], open(todo, 'w'), ensure_ascii=False, indent=1)
        miss = e.args[0]['missing']
        sys.stderr.write(f"SUMMARY NEEDED: {e.args[0]['label']}まとめの文章を {todo} の \"text\" に書いてから --summary {todo} で作り直す"
                         + (f"（未記入: {', '.join(miss[:8])}{' ほか' if len(miss) > 8 else ''}）" if a.summary else '') + '\n')
        sys.exit(4)
    open(a.out, 'w', encoding='utf-8').write(out)
    t = c['TARGET']
    act = [r for r in t['rows'] if r[3] == 'actual']
    print(f"built {a.out}: {c['MON']['c']}月 {len(c['DAYS_CUR'])}日分, 本日{c['TODAY']['date']}の予想 {c['TODAY']['cur']:,}円"
          f"（予約{c['TODAY']['active']}件）, 月の実績 {sum(r[2] for r in act):,}円 / 目標 {t['target']:,}円")


if __name__ == '__main__':
    main()
