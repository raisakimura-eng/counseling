"""KOS rows -> the data constants embedded in the 着地予想ダッシュボード.

Definitions follow the page's own explanations; see README.md 「集計ルール」 for the list and
for what the API can and cannot reproduce.
"""
import collections
import datetime as dt

import config
from config import TYPES, rate
from data import (dlabel, excluded, menu_label, money, paid, reserved_at, resv, start, vtype, wd)


def yen(v):
    return f'{round(v):,}'


def pct1(v):
    return f'{v * 100:.1f}%'


def div(a, b, default=0):
    """a / b, or DEFAULT when b is 0 (a day or month without visits / reservations)."""
    return a / b if b else default


def _avg(xs):
    xs = [x for x in xs if x > 0]
    return sum(xs) / len(xs) if xs else 0


def forecast(rows, avg, d):
    """予約金額 × 来院率 of visit day D (config.rate: 初診90%・再診95% up to 10/14, 100% from 10/15);
    メニュー未入力 (予約金額0) is filled with AVG (0円 from config.NOMENU_ZERO_FROM)."""
    R = rate(d)
    fill = 0 if config.nomenu_zero(d) else avg
    return sum(R[vtype(r)] * (resv(r) or fill) for r in rows)


def proc_tasks(raw, d):
    """施術 (procedure tasks) completed on D, without 診察・麻酔・指名料; keyed by (visitorId)."""
    out = collections.defaultdict(list)
    for t in raw.proc.get(d, []):
        if config.PROC_EXCLUDE.search((t.get('procedureName') or '') + (t.get('title') or '')):
            continue
        out[t['visitorId']].append(t)
    return out


def prod_name(t):
    """Product title without campaign tags and medal emojis: 【ポイント5倍還元】オンダプロ / 🥈オンダプロ -> オンダプロ."""
    import re
    k = t.get('productTitle') or t.get('title') or ''
    return re.sub(r'【[^】]*】|[🥇🥈🥉]', '', k).strip()


def act_label(tasks):
    """Treatments actually done, largest 施術実施額 first: 'オンダプロ ＋ リジュラン'."""
    amt = collections.Counter()
    for t in tasks:
        amt[prod_name(t)] += money(t.get('ticketPriceV2'))
    return ' ＋ '.join(k for k, _ in sorted(amt.items(), key=lambda x: -x[1]))


def cancel_timing(r, d):
    """'same' / 'prev' / 'old' / 'unk' for a cancelled reservation of day D, from status and 予約メモ.

    The API has no cancellation time. NO_SHOW is same-day; otherwise the memo's staff log is read:
    the date stamp (「9/3山﨑」) of the entry that mentions the cancellation, or same-day words
    (当日キャンセル, 来院なく, 無キャン...). Without either the timing is unknown ('unk').
    """
    import re
    if r['reservationStatus'] == 'NO_SHOW':
        return 'same'
    stamp = re.compile(r'^\s*[・☆★◎]?\s*(\d{1,2})/(\d{1,2})(?![\d/])')
    anyd = re.compile(r'(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])')

    def mk(mo, da):
        try:
            x = dt.date(d.year, int(mo), int(da))
        except ValueError:
            return None
        return x if x <= d else None
    cur = None
    for line in (r.get('reservationMemo') or '').split('\n'):
        m = stamp.match(line)
        if m:
            cur = mk(*m.groups())
        if config.CANCEL_LINE.search(line):
            if config.SAME_DAY_WORDS.search(line):
                return 'same'
            x = cur
            if x is None:
                m2 = anyd.search(line)
                x = mk(*m2.groups()) if m2 else None
            if x is None:
                return 'unk'
            n = (d - x).days
            return 'same' if n == 0 else 'prev' if n == 1 else 'old'
    return 'unk'


class Day:
    """Everything about one visit day D, computed once and shared by the outputs."""

    def __init__(self, raw, d, snap=None):
        self.d = d
        rows = raw.sched.get(d, [])
        self.excl = [r for r in rows if excluded(r)]
        rs = [r for r in rows if not excluded(r)]
        self.visited = [r for r in rs if r['reservationStatus'] in config.VISITED]
        live_visitors = {r['visitorId'] for r in rs if r['reservationStatus'] in config.ACTIVE}
        cancelled = [r for r in rs if r['reservationStatus'] in config.CANCELLED]
        # 同じ日の別時間への振替: a cancelled reservation of someone who still has one that day counts once
        self.rebook = [r for r in cancelled if r['visitorId'] in live_visitors]
        self.cancelled = [r for r in cancelled if r['visitorId'] not in live_visitors]
        self.snap = snap
        day0 = dt.datetime.combine(d, dt.time(), raw_tz())
        cut = config.morning_cut(d)  # the reservation list the forecast is made from (0:00, from 11/21 8:00)
        if snap is not None:
            # 0:00 snapshot of the previous run: a reservation active at 0:00 and cancelled later was
            # cancelled on the day; one booked on the day and cancelled is also a same-day cancellation
            ids = set(snap)
            self.timing = {}
            for r in self.cancelled:
                if r['scheduleId'][:8] in ids or reserved_at(r) >= cut or r['reservationStatus'] == 'NO_SHOW':
                    self.timing[r['scheduleId']] = 'same'
                else:
                    t = cancel_timing(r, d)
                    self.timing[r['scheduleId']] = 'unk' if t == 'same' else t
        else:
            self.timing = {r['scheduleId']: cancel_timing(r, d) for r in self.cancelled}
        self.same = [r for r in self.cancelled if self.timing[r['scheduleId']] == 'same']
        self.plan = self.visited + self.same
        self.full = self.visited + self.cancelled
        self.day0 = day0
        self.cut = cut
        self.tasks = proc_tasks(raw, d)
        self.raw = raw

    def who(self, r):
        a = self.raw.age_band(r['visitorId'], self.d)
        return vtype(r) + (' ' + a if a else '')


def raw_tz():
    from data import JST
    return JST


def day_record(raw, d, snap=None, morning=None, pay_based=True, fetched_hhmm=None):
    """One element of DAYS_<month>. MORNING = the forecast published at 0:00 for D (if any)."""
    x = Day(raw, d, snap)
    vis, plan, full = x.visited, x.plan, x.full
    by_t = lambda rows, t: [r for r in rows if vtype(r) == t]  # noqa: E731
    avg = _avg(resv(r) for r in plan)
    R = rate(d)
    A = forecast(plan, avg, d)
    low = sum(R[vtype(r)] * resv(r) for r in plan)
    Aold = forecast(full, _avg(resv(r) for r in full), d)
    morning_rows = [r for r in plan if reserved_at(r) < x.cut]
    Am = forecast(morning_rows, avg, d)
    C = sum(paid(r) for r in vis)
    resvV = sum(resv(r) for r in vis)
    nomenu = [r for r in vis if resv(r) == 0]
    zeros = [r for r in vis if resv(r) > 0 and paid(r) == 0]
    ups = [r for r in vis if 0 < resv(r) < paid(r)]
    dns = [r for r in vis if 0 < paid(r) < resv(r)]
    upS = sum(paid(r) - resv(r) for r in ups)
    dnS = sum(paid(r) - resv(r) for r in dns)
    zsum = sum(resv(r) for r in zeros)
    zero = config.nomenu_zero(d)
    fa = 0 if zero else avg  # what the forecast put in for a reservation without a menu
    rate_gap = sum(resv(r) or fa for r in vis) - A
    fill = sum(paid(r) - fa for r in nomenu)  # 未入力の補完: actual payment instead of the filled average (未入力の決済 when 0円)
    typ = []
    for t in TYPES:
        p, v = by_t(plan, t), by_t(vis, t)
        rs_, pd_ = sum(resv(r) for r in v), sum(paid(r) for r in v)
        typ.append({'t': t, 'n': len(p), 'vis': len(v), 'vr': len(v) / len(p) if p else 0, 'assume': R[t],
                    'resv': rs_, 'paid': pd_, 'ratio': pd_ / rs_ if rs_ else None})

    def swing(r):
        return {'who': x.who(r), 'menu': menu_label(r), 'act': act_label(x.tasks.get(r['visitorId'], [])),
                'resv': resv(r), 'paid': paid(r), 'diff': paid(r) - resv(r)}
    cand = [r for r in vis if resv(r) > 0 and paid(r) > 0 and paid(r) != resv(r)]
    pos = sorted([r for r in cand if paid(r) > resv(r)], key=lambda r: -(paid(r) - resv(r)))[:4]
    neg = sorted([r for r in cand if paid(r) < resv(r)], key=lambda r: paid(r) - resv(r))[:2]
    sd_all = [r for r in plan if reserved_at(r) >= x.cut]
    sd = [r for r in sd_all if r['reservationStatus'] in config.VISITED]
    lead = collections.Counter()
    for r in vis:
        ra = reserved_at(r)
        if ra is None:
            lead['不明'] += 1
            continue
        n = (d - ra.date()).days
        lead['当日' if n <= 0 else '前日' if n == 1 else '2〜7日前' if n <= 7 else '8〜30日前' if n <= 30 else '31日以上前'] += 1

    def groups(key, names=None):
        g = collections.OrderedDict((n, [n, 0, 0, 0]) for n in names or [])
        for r in vis:
            k = key(r)
            e = g.setdefault(k, [k, 0, 0, 0])
            e[1] += 1
            e[2] += paid(r)
            e[3] += vtype(r) == '初診'
        return list(g.values())
    ages = groups(lambda r: raw.age_band(r['visitorId'], d) or '不明', config.AGE_BANDS)
    ages = [a for a in ages if a[0] != '不明' or a[1]]
    ch = sorted(groups(lambda r: r.get('reservationFunnelName') or '未設定'), key=lambda a: -a[2])
    # 売れた施術: every procedure task of the day (staff included, as on the page), by product title
    tr = collections.defaultdict(lambda: [set(), 0])
    ntask, pts = 0, set()
    for vid, ts in x.tasks.items():
        for t in ts:
            k = prod_name(t)
            tr[k][0].add(vid)
            tr[k][1] += money(t.get('ticketPriceV2'))
            ntask += 1
            pts.add(vid)
    trl = [[k, len(v[0]), round(v[1])] for k, v in tr.items()]
    trTop = sorted(trl, key=lambda a: (-a[2], -a[1]))[:5]
    trCnt = sorted(trl, key=lambda a: (-a[1], -a[2]))[:1]
    # 客単価の内訳
    payers = [r for r in vis if paid(r) > 0]
    nkinds = [len({t.get('productTitle') for t in x.tasks.get(r['visitorId'], [])}) for r in payers]  # kinds as titled in KOS
    single = sum(1 for n in nkinds if n == 1)
    multi = sum(1 for n in nkinds if n >= 2)
    kpi = {'aov': round(C / len(vis)) if vis else 0,
           'aovT': {t: round(sum(paid(r) for r in by_t(vis, t)) / len(by_t(vis, t))) if by_t(vis, t) else 0 for t in TYPES},
           'payAov': round(C / len(payers)) if payers else 0,
           'tpp': round(sum(nkinds) / len(payers), 2) if payers else None,
           'multi': round(multi / len(payers), 3) if payers else 0, 'single': single,
           'nomenu': round(len(nomenu) / len(vis), 3) if vis else 0, 'nomenuN': len(nomenu),
           'nomenuAvg': round(sum(paid(r) for r in nomenu) / len(nomenu)) if nomenu else 0,
           'course': sum(1 for r in vis if paid(r) == 0 and x.tasks.get(r['visitorId']))}
    # プリペイド (現金残高 BALANCE のみ。ポイントは含めない)
    pp = [e for e in raw.prepaid.get(d, []) if e.get('chargingAmountType') == 'BALANCE']
    buys = [e for e in pp if e['chargingType'] == 'CHARGE']
    uses = [e for e in pp if e['chargingType'] == 'PAYMENT']
    cards = collections.Counter((e.get('prepaidCardTitle') or '').replace('NaA Rewards - ', '') for e in buys)
    prep = {'buyN': len(buys), 'buyAmt': sum(money(e.get('chargingAmountV2')) for e in buys),
            'cards': [[k, n] for k, n in cards.most_common()], 'useN': len(uses),
            'useAmt': -sum(money(e.get('chargingAmountV2')) for e in uses)}
    sameT = collections.Counter(vtype(r) for r in x.same)
    vr = {t['t']: t['vr'] for t in typ}
    rec = {
        'date': dlabel(d), 'wd': wd(d), 'label': f'{d.year}年{d.month}月{d.day}日（{wd(d)}）',
        'bookN': len(plan), 'Aold': round(Aold), 'fullN': len(full),
        'bookT': {t: len(by_t(plan, t)) for t in TYPES}, 'visN': len(vis), 'cancN': len(x.cancelled),
        'rebook': len({r['visitorId'] for r in x.rebook}), 'A': round(A), 'low': round(low), 'cal': None, 'C': C, 'resvV': resvV,
        'missN': sum(1 for r in plan if resv(r) == 0), 'avg': round(avg),
        'wf': [['着地予想', round(A)], ['来院率の差' if d < config.NO_RATE_FROM else '当日キャンセル', round(rate_gap)], ['未入力の決済' if zero else '未入力の補完', round(fill)],
               ['決済0円', -zsum], ['減額', dnS], ['増額', upS], ['着地結果', C]],
        'wfnotes': ['当日基準の来院予定', f'当日キャンセル{len(x.same)}件', f'未入力{len(nomenu)}件（予想は0円）' if zero else f'未入力{len(nomenu)}件（平均単価{yen(avg)}円で補完）',
                    f'予約金額ありで0円の{len(zeros)}件', f'予約金額より少ない{len(dns)}件', f'予約金額より多い{len(ups)}件', '決済総額'],
        'typ': typ,
        'zeros': [{'who': x.who(r), 'menu': menu_label(r), 'amt': resv(r)} for r in sorted(zeros, key=lambda r: -resv(r))],
        'zsum': zsum, 'swings': [swing(r) for r in pos + neg],
        'upN': len(ups), 'upS': upS, 'dnN': len(dns), 'dnS': dnS,
        'plan': {t: len(by_t(plan, t)) for t in TYPES}, 'visT': {t: len(by_t(vis, t)) for t in TYPES},
        'same': [{'who': vtype(r), 'time': start(r).strftime('%H:%M'), 'menu': menu_label(r), 'amt': resv(r),
                  'noshow': r['reservationStatus'] == 'NO_SHOW'} for r in sorted(x.same, key=start)],
        'sameN': len(x.same),
        'prevN': sum(1 for v in x.timing.values() if v == 'prev'),
        'oldN': sum(1 for v in x.timing.values() if v == 'old'),
        'unkN': sum(1 for v in x.timing.values() if v == 'unk'),
        'sd': {'n': len(sd), 'T': {t: len(by_t(sd, t)) for t in TYPES}, 'paid': sum(paid(r) for r in sd),
               'resv': sum(resv(r) for r in sd), 'zero': sum(1 for r in sd if paid(r) == 0),
               'canc': len(sd_all) - len(sd), 'share': len(sd) / len(vis) if vis else 0,
               'pshare': sum(paid(r) for r in sd) / C if C else 0},
        'Am': round(Am),
        'lead': [[b, lead[b]] for b in config.LEAD_BUCKETS],
        'ages': ages, 'ch': ch, 'hasTr': True, 'hasPrep': True, 'sdPartial': False,
        'trTop': trTop, 'factors': [], 'kpi': kpi, 'trCnt': trCnt,
        'trTot': {'n': ntask, 'amt': round(sum(v[1] for v in tr.values())), 'pts': len(pts)},
        'prep': prep,
        'Amorning': round(morning) if morning is not None else round(Am),
        'AmSrc': 'snapshot' if morning is not None else 'recon',
        **({'Am0': round(morning) if morning is not None else round(Am), 'AmSrc': 'visitors',
            'Am0Src': 'snapshot' if morning is not None else 'recon',
            'Amorning': round(forecast([r for r in vis if reserved_at(r) < x.cut], avg, d))}
           if d >= config.MORNING_VISITORS_FROM else {}),
        'sameSrc': 'snapshot' if snap is not None else 'memo',
    }
    rec['factors'] = factors(rec, x, vis, nomenu, zeros, ups, dns, sameT, vr)
    exv = [r for r in x.excl if r['reservationStatus'] in config.VISITED]
    add_excluded(rec, sum(paid(r) for r in exv), len(exv), sum(1 for r in exv if paid(r) > 0))
    rec['push'] = hpb_sold(raw, d, fetched_hhmm)
    if pay_based:
        pb = pay_bridge(raw, d)
        rec['payC'] = pb['total']
        if d >= config.MORNING_VISITORS_FROM:
            rec['byT'] = by_type(raw, d)
        rec['payNote'] = pay_note(pb, prep, C)
    return rec


def by_type(raw, d):
    """再診・初診別の想定と実績 of a closed day (owner's request 2026-12-02). 想定 (m) = the 朝の予想 (Amorning) split by
    初診/再診: the reservations booked before config.morning_cut(d) that came. 実績 (pay) = what that day's visitors of
    the type paid that day (same rules as 決済ベース: prepaid purchases in, payments from prepaid out, cancellations and
    refunds subtracted; same-day bookings included). other = 決済ベース − both (スタッフ・インフルエンサー, payments
    without a visit that day, later refunds), so 再診 + 初診 + other = payC."""
    x = Day(raw, d)
    rows = [r for r in x.visited if reserved_at(r) is not None and reserved_at(r) < x.cut]
    avg = _avg(resv(r) for r in x.plan)
    owner = {}
    for r in x.visited:
        owner.setdefault(r['visitorId'], vtype(r))
    pay = collections.Counter()
    for t in raw.tx.get(d, []):
        if t['paymentType'] != 'PREPAID_CARD' and t['status'] in ('APPROVED', 'CANCELED', 'SPENT') and t.get('visitorId') in owner:
            pay[owner[t['visitorId']]] += money(t['cost']['totalAmount'])
    out = {t: {'m': round(forecast([r for r in rows if vtype(r) == t], avg, d)), 'pay': pay[t],
               'vis': sum(1 for v, ty in owner.items() if ty == t)} for t in TYPES}
    # 再診 booked by the clinic staff (owner's request 2026-12-04): reservations without a reservation funnel
    # (no app / LINE / KOS Connect / coupon), i.e. entered in KOS by the clinic. Included in 再診 above.
    first = {}
    for r in x.visited:
        first.setdefault(r['visitorId'], r)
    rc = {v for v, r in first.items() if vtype(r) == '再診' and r.get('reservationFunnelCategoryName') is None}
    out['rc'] = {'m': round(forecast([r for r in rows if vtype(r) == '再診' and r['visitorId'] in rc], avg, d)),
                 'pay': sum(money(t['cost']['totalAmount']) for t in raw.tx.get(d, [])
                            if t['paymentType'] != 'PREPAID_CARD' and t['status'] in ('APPROVED', 'CANCELED', 'SPENT') and t.get('visitorId') in rc),
                 'vis': len(rc)}
    out['other'] = pay_day(raw, d) - sum(pay.values())
    return out


def add_excluded(rec, amount, n, n_paid, step=None):
    """スタッフ・インフルエンサー等の来院: 来院数・予約数・客単価からは除いたまま、その来院で実際に支払われた
    金額（自費分）を着地結果（来院ベース, C）に足す。差の内訳に「除外来院の決済」の段を1つ加える。
    STEP: amount actually added to C (restating a published day whose C already held part of it)."""
    step = amount if step is None else step
    rec['Cex'] = amount
    rec['exN'] = n
    rec['C'] += step
    if step:
        i = len(rec['wf']) - 1
        rec['wf'].insert(i, ['除外来院の決済', step])
        rec['wf'][-1][1] = rec['C']
        rec['wfnotes'].insert(i, f'スタッフ・PR枠{n}件のうち支払い{n_paid}件')
        rec['factors'].append({'k': '除外来院の決済', 'v': step, 'text':
                               f'スタッフ・インフルエンサー・PR枠の来院{n}件は来院数・客単価から除いていますが、そのうち{n_paid}件で実際に支払われた'
                               f'{yen(amount)}円は売上なので着地結果に含めています（予想には含めていません）。'})
        rec['factors'].sort(key=lambda f: -abs(f['v']))
    return rec


def factors(rec, x, vis, nomenu, zeros, ups, dns, sameT, vr):
    out = []
    if ups:
        r = max(ups, key=lambda r: paid(r) - resv(r) if resv(r) else -1)
        act = act_label(x.tasks.get(r['visitorId'], []))
        out.append({'k': '増額', 'v': rec['upS'], 'text': f"予約金額より多い決済が{len(ups)}件。最大は{x.who(r)}で、{menu_label(r)}の予約（{yen(resv(r))}円）に対して"
                    + (f'実際は{act}を受け、' if act else '') + f'{yen(paid(r))}円の決済でした。'})
    if dns:
        r = min(dns, key=lambda r: paid(r) - resv(r))
        act = act_label(x.tasks.get(r['visitorId'], []))
        out.append({'k': '減額', 'v': rec['dnS'], 'text': f"予約金額より少ない決済が{len(dns)}件。最大は{x.who(r)}で、{menu_label(r)}の予約（{yen(resv(r))}円）が"
                    + (f'実際は{act}（{yen(paid(r))}円）でした。' if act else f'{yen(paid(r))}円の決済でした。')})
    nz = sum(1 for r in nomenu if paid(r) == 0)
    out.append({'k': 'メニュー未入力', 'v': rec['wf'][2][1], 'text': (
        (f"メニュー未入力の来院{len(nomenu)}件は予想に含めず（0円）、実際の決済は計{yen(sum(paid(r) for r in nomenu))}円でした（うち{nz}件は決済0円）。"
         if config.nomenu_zero(x.d) else
         f"メニュー未入力の来院{len(nomenu)}件を平均予約単価{yen(rec['avg'])}円で見込みましたが、実際の決済は計{yen(sum(paid(r) for r in nomenu))}円でした（うち{nz}件は決済0円）。")
        if nomenu else 'メニュー未入力の来院はありませんでした。')})
    g = rec['wf'][1][1]
    if x.d < config.NO_RATE_FROM:
        out.append({'k': '来院率', 'v': g, 'text': f"当日キャンセル{rec['sameN']}件（初診{sameT['初診']}件、再診{sameT['再診']}件）。来院率は初診{pct1(vr['初診'])}（想定90%）・再診{pct1(vr['再診'])}（想定95%）で、全体では予想を{'押し上げ' if g >= 0 else '押し下げ'}ました。"})
    else:  # from 10/15 the forecast has no 来院率: this step is exactly the reservations cancelled on the day
        out.append({'k': '当日キャンセル', 'v': g, 'text': f"当日キャンセル{rec['sameN']}件（初診{sameT['初診']}件、再診{sameT['再診']}件）。予想は予約金額をそのまま見込んでいるため、キャンセルの分だけ予想を押し下げました。" if rec['sameN'] else '当日キャンセルはありませんでした。'})
    if zeros:
        top = max(zeros, key=resv)
        with_tr = sum(1 for r in zeros if x.tasks.get(r['visitorId']))
        no_tr = len(zeros) - with_tr
        t = f"予約金額があるのに決済0円の来院が{len(zeros)}件（予約金額 計{yen(rec['zsum'])}円）。最大は{x.who(top)}の{menu_label(top)}（{yen(resv(top))}円）です。"
        if with_tr:
            t += f'このうち{with_tr}件は施術を受けており、コースやプリペイドの消化など事前の支払い分と考えられます。'
        if no_tr:
            t += f'{no_tr}件は施術記録がなく、カウンセリングのみで終わった可能性があります。'
        out.append({'k': '決済0円', 'v': -rec['zsum'], 'text': t})
    return sorted(out, key=lambda f: -abs(f['v']))


def hpb_sold(raw, d, asof=None):
    """高単価施術（HPB掲載メニュー）: purchases of the day. 件数 = people, 金額 = 会計金額."""
    rows = []
    for label, rx in config.HPB_MENUS:
        ppl, amt = set(), 0
        for p in raw.purchase.get(d, []):
            if p.get('purchaseItemType') != 'PRODUCT_OPTION' or p.get('purchaseStatus') == 'REFUNDED':
                continue
            if rx.search((p.get('productTitle') or '') + ' ' + (p.get('productOptionTitle') or '')):
                ppl.add(p['visitorId'])
                amt += money((p.get('cost') or {}).get('totalAmount'))
        rows.append([label, len(ppl), amt])
    return {'rows': rows, 'n': sum(r[1] for r in rows), 'amt': sum(r[2] for r in rows), 'asof': asof or '閉院後', 'note': None}


def pay_day(raw, d):
    """決済ベースの売上 of D (whole clinic): 決済履歴 created on D, prepaid payments excluded
    (the money was received when the card was charged), cancellations and refunds subtracted."""
    return sum(money(t['cost']['totalAmount']) for t in raw.tx.get(d, [])
               if t['paymentType'] != 'PREPAID_CARD' and t['status'] in ('APPROVED', 'CANCELED', 'SPENT'))


def pay_bridge(raw, d):
    tx = [t for t in raw.tx.get(d, []) if t['paymentType'] != 'PREPAID_CARD']
    by = lambda st: [t for t in tx if t['status'] == st]  # noqa: E731
    s = lambda ts: sum(money(t['cost']['totalAmount']) for t in ts)  # noqa: E731
    goods = sum(money((p.get('cost') or {}).get('totalAmount')) for p in raw.purchase.get(d, [])
                if p.get('purchaseItemType') == 'ETCETRA_PRODUCT' and p.get('purchaseStatus') != 'REFUNDED')
    return {'total': s(by('APPROVED')) + s(by('CANCELED')) + s(by('SPENT')), 'card': s(t for t in by('APPROVED') if t['paymentType'] == 'CARD'),
            'cash': s(t for t in by('APPROVED') if t['paymentType'] == 'CASH'), 'pre': s(t for t in by('APPROVED') if t['paymentType'] == 'PLATFORM'),
            'cancel': s(by('CANCELED')), 'cancelN': len(by('CANCELED')), 'refund': s(by('SPENT')), 'goods': goods}


def pay_note(pb, prep, C):
    parts = []
    if prep['buyN']:
        parts.append(f"プリペイドの購入{prep['buyN']}件（+{yen(prep['buyAmt'])}円）")
    if prep['useN']:
        parts.append(f"プリペイドでの支払い{prep['useN']}件（−{yen(prep['useAmt'])}円。お金はチャージしたときに受け取り済み）")
    if pb['goods']:
        parts.append(f"物販など（+{yen(pb['goods'])}円）")
    if pb['cancel'] or pb['refund']:
        parts.append(f"決済のキャンセル・返金（−{yen(-(pb['cancel'] + pb['refund']))}円）")
    return ('、'.join(parts) + 'など') if parts else '物販など施術以外の品目と、決済のタイミングのずれ'


# ---------------------------------------------------------------- month-level ----

def visit_total_all(raw, d):
    """来院ベースの売上 of the whole clinic (staff included): 施術決済総額 of all visits of D."""
    return sum(paid(r) for r in raw.sched.get(d, []) if r['reservationStatus'] in config.VISITED)


def month_chart(raw, days):
    """MONTH: [MM.DD, 来院数, 予約金額, 決済額] of every visit (staff included) of the base month."""
    out = []
    for d in days:
        v = [r for r in raw.sched.get(d, []) if r['reservationStatus'] in config.VISITED]
        out.append([d.strftime('%m.%d'), len(v), sum(resv(r) for r in v), sum(paid(r) for r in v)])
    return out


def base_stats(raw, base_days, base_records):
    """Model parameters taken from the base (previous, closed) month."""
    import statistics
    X = [Day(raw, d) for d in base_days]

    def coef_of(keep):
        """vrate = 来院 ÷ 来院予定, upsell = 決済 ÷ 予約金額 (メニュー入力済みの来院), fill = 未入力の来院の平均決済;
        初診・再診別, over the reservations KEEP selects."""
        c = {'vrate': {}, 'upsell': {}, 'fill': {}}
        for t in TYPES:
            vis = [r for x in X for r in x.visited if vtype(r) == t and keep(x, r)]
            plan = [r for x in X for r in x.plan if vtype(r) == t and keep(x, r)]
            pr = [r for r in vis if resv(r) > 0]
            nm = [r for r in vis if resv(r) == 0]
            c['vrate'][t] = round(len(vis) / len(plan), 4) if plan else config.RATE[t]
            c['upsell'][t] = round(sum(map(paid, pr)) / sum(map(resv, pr)), 3) if pr else 1
            c['fill'][t] = round(sum(map(paid, nm)) / len(nm)) if nm else 0
        return c
    # 予約時点（0:00）系: reservations already booked when the day started — used for TODAY (the 0:00 forecast)
    coef = coef_of(lambda x, r: reserved_at(r) < x.cut)
    # 当日全体系: every reservation of the day, same-day bookings included — used for the day's 補正ロジックの予想 (cal)
    coef_all = coef_of(lambda x, r: True)
    high = [r for x in X for r in x.visited if vtype(r) == '初診' and resv(r) > 60000 and paid(r) == 0]
    coef_all['high'] = [len(high), sum(map(resv, high))]
    allv = {d: visit_total_all(raw, d) for d in base_days}
    wk = collections.defaultdict(list)
    for d in base_days:
        wk[wd(d)].append(allv[d])
    wavg = {w: round(statistics.mean(v)) for w, v in wk.items()}

    def loo(d, same_wd):
        o = [allv[e] for e in base_days if e != d and (wd(e) == wd(d) or not same_wd)]
        return statistics.mean(o)
    peers = [d for d in base_days if sum(1 for e in base_days if wd(e) == wd(d)) > 1]  # a weekday seen once has no peer
    acc = {'wk': round(statistics.mean(div(abs(allv[d] - loo(d, True)), allv[d]) for d in peers), 3) if peers else None,
           'flat': round(statistics.mean(div(abs(allv[d] - loo(d, False)), allv[d]) for d in base_days), 3)}
    R = base_records
    band = statistics.mean(div(abs(r['C'] - r['Amorning']), r['Amorning']) for r in R)
    bias = div(sum(r['C'] for r in R), sum(r['Amorning'] for r in R), 1) - 1
    sd = {'allN': round(statistics.mean(r['sd']['n'] for r in R), 1), 'allPaid': round(sum(r['sd']['paid'] for r in R) / len(R))}
    sd_wd = {}
    for w in '月火水木金土日':
        rr = [r for r in R if r['wd'] == w]
        if rr:
            sd_wd[w] = {'n': round(statistics.mean(r['sd']['n'] for r in rr), 1),
                        'paid': round(statistics.mean(r['sd']['paid'] for r in rr)), 'days': len(rr)}
    return {'coef': coef, 'coefAll': coef_all, 'wavg': wavg, 'acc': acc, 'band': round(band, 3), 'bias': round(bias, 3), 'sd': sd, 'sd_wd': sd_wd}


def extra(raw, days):
    """EXTRA: 売れた施術 / プリペイド of the base month."""
    tr = collections.defaultdict(lambda: [set(), 0])
    rows = 0
    for d in days:
        for vid, ts in proc_tasks(raw, d).items():
            for t in ts:
                k = prod_name(t)
                tr[k][0].add((vid, d))
                tr[k][1] += money(t.get('ticketPriceV2'))
                rows += 1
    trl = [[k, len(v[0]), round(v[1])] for k, v in tr.items()]
    buys = [(d, e) for d in days for e in raw.prepaid.get(d, []) if e.get('chargingAmountType') == 'BALANCE' and e['chargingType'] == 'CHARGE']
    cards = collections.Counter((e.get('prepaidCardTitle') or '').replace('NaA Rewards - ', '') for _, e in buys)
    amt = collections.Counter()
    for _, e in buys:
        amt[(e.get('prepaidCardTitle') or '').replace('NaA Rewards - ', '')] += money(e.get('chargingAmountV2'))
    ages = collections.Counter(raw.age_band(e.get('visitorId') or e.get('ownerId'), d) or '不明' for d, e in buys)
    used = {(d, u.get('prepaidCardId')) for d in days for u in raw.prepaid.get(d, [])
            if u.get('chargingAmountType') == 'BALANCE' and u['chargingType'] == 'PAYMENT'}
    same = sum(1 for d, e in buys if (d, e.get('prepaidCardId')) in used)
    return {'trTop': sorted(trl, key=lambda a: -a[2])[:10], 'trCnt': sorted(trl, key=lambda a: (-a[1], -a[2]))[:5],
            'trTot': {'amt': round(sum(v[1] for v in tr.values())), 'rows': rows},
            'prepCards': [[k, n, amt[k]] for k, n in cards.most_common()],
            'prepAges': dict(ages.most_common()), 'prepSame': same}


def hpb_booked(rows):
    out = []
    for label, rx in config.HPB_MENUS:
        hits = []
        for r in sorted(rows, key=start):
            titles = [t for t in (r.get('requestedOptionTitles') or []) if rx.search(t)]
            if not titles and any(rx.search(t) for t in r.get('requestedProductTitles') or []):
                titles = r.get('requestedOptionTitles') or r.get('requestedProductTitles')
            if titles:
                import re
                hits.append({'time': start(r).strftime('%H:%M'), 'type': vtype(r),
                             'menu': re.sub(r'\s+', ' ', re.sub(r'【[^】]*価格】', ' ', titles[0])).strip(), 'resv': resv(r), '_id': r['scheduleId']})
        out.append([label, len(hits), hits])
    ids = {h['_id'] for row in out for h in row[2]}
    for row in out:
        for h in row[2]:
            del h['_id']
    by_id = {r['scheduleId']: r for r in rows}
    return {'rows': out, 'n': sum(r[1] for r in out), 'bookings': len(ids), 'resvSum': sum(resv(by_id[i]) for i in ids)}


def today_record(raw, d, base, now_label='0:00時点', cut=None):
    """TODAY: the forecast for D from the reservations known at run time (0:00 JST). CUT (aware datetime, the 8:00
    run): only the reservations booked before it (those booked while the data was fetched are left out)."""
    import re
    rows = raw.sched.get(d, [])
    if cut is not None:
        rows = [r for r in rows if reserved_at(r) is not None and reserved_at(r) < cut]
    pool = [r for r in rows if not excluded(r)]
    active = [r for r in pool if r['reservationStatus'] in config.ACTIVE]
    cancelled = [r for r in pool if r['reservationStatus'] in config.CANCELLED]
    exN = sum(1 for r in rows if excluded(r) and r['reservationStatus'] in config.ACTIVE)
    by_t = lambda rs, t: [r for r in rs if vtype(r) == t]  # noqa: E731
    coef = base['coef']
    R = rate(d)
    zero = config.nomenu_zero(d)
    fz = {t: 0 for t in TYPES} if zero else coef['fill']  # 補完単価 of a reservation without a menu
    byType, cur, cal = {}, 0, 0
    for t in TYPES:
        a = by_t(active, t)
        amt = sum(resv(r) for r in a)
        none = sum(1 for r in a if resv(r) == 0)
        c_raw = R[t] * (amt + none * fz[t])
        c_cal = R[t] * (amt * coef['upsell'][t] + none * fz[t])
        byType[t] = {'n': len(a), 'amt': amt, 'cal': round(c_cal)}
        cur += c_raw
        cal += c_cal
    done = [r for r in active if r['reservationStatus'] in config.VISITED]
    hours = collections.Counter()
    for r in active:
        hours[(start(r).hour, r['reservationStatus'] in config.VISITED)] += 1
    hs = [h for h, _ in hours] or [10]
    hrs = [[f'{h:02d}', hours[(h, True)], hours[(h, False)]] for h in range(min(min(hs), 10), max(max(hs), 18) + 1)]
    cnt = collections.Counter()
    for r in active:  # 予約の多いメニュー: each requested menu (希望施術) counted once per reservation
        for t in set(r.get('requestedOptionTitles') or []):
            if t.startswith('指名料'):
                continue
            t = re.sub(r'\s+', ' ', re.sub(r'【[^】]*】', ' ', t)).strip()
            cnt[t if len(t) <= 30 else t[:29] + '…'] += 1

    def grp(key, order=None):
        g = {}
        for r in active:
            k = key(r)
            e = g.setdefault(k, [k, 0, 0, 0])
            e[1] += 1
            e[2] += resv(r)
            e[3] += vtype(r) == '初診'
        v = list(g.values())
        return sorted(v, key=lambda a: order.index(a[0]) if order and a[0] in order else 99) if order else sorted(v, key=lambda a: -a[2])
    priced = [r for r in active if resv(r) > 0]
    none = len(active) - len(priced)
    wdn = wd(d)
    sdr = base['sd_wd'].get(wdn, {'n': 0, 'paid': 0, 'days': 0})
    fill = coef['fill']
    return {
        'date': dlabel(d), 'label': f'{d.year}年{d.month}月{d.day}日（{wdn}）', 'asof': now_label,
        'active': len(active), 'T': {t: len(by_t(active, t)) for t in TYPES}, 'done': len(done), 'wait': len(active) - len(done),
        'doneT': {t: len(by_t(done, t)) for t in TYPES}, 'cancN': len(cancelled),
        'noshow': sum(1 for r in cancelled if r['reservationStatus'] == 'NO_SHOW'), 'sameN': 0,
        'est': sum(resv(r) for r in priced), 'pricedN': len(priced), 'partN': 0, 'noneN': none,
        'avg': round(_avg(resv(r) for r in active)), 'cur': round(cur), 'cal': round(cal),
        # 総予約数基準: the same forecast on every reservation of the day, cancelled ones included
        'full': round(forecast(active + cancelled, _avg(resv(r) for r in active + cancelled), d)), 'fullN': len(active) + len(cancelled),
        'exact': True, 'estN': 0, 'band': base['band'], 'fullBias': base.get('fullBias', 0), 'vrate': coef['vrate'], 'byType': byType,
        'hours': hrs, 'topCnt': [{'name': k, 'n': n} for k, n in cnt.most_common(8)],
        'ch': grp(lambda r: r.get('reservationFunnelName') or '未設定'),
        'ages': grp(lambda r: raw.age_band(r['visitorId'], d) or '不明', config.AGE_BANDS + ['不明']),
        'sdRef': {'wd': wdn, 'n': sdr['n'], 'paid': sdr['paid'], 'days': sdr['days'], 'allN': base['sd']['allN'], 'allPaid': base['sd']['allPaid']},
        'resvBase': None, 'calNote': 'upsell', 'bias': base['bias'], 'live': None, 'final': None, 'basis': 'morning',
        'raw': round(cur), 'R1': None, 'prevDay': None, 'morningN': len(active), 'poolN': len(rows), 'activeN': len(active) + exN,
        'scaleNote': (f'{now_label}の予約（{len(active) + len(cancelled) + exN}件。うちキャンセル済み{len(cancelled)}件と、'
                      f'スタッフ・インフルエンサー枠{exN}件を除いて{len(active)}件）を使い、予約金額は予約・来院データの実額を当てています。'
                      f'このあと入る当日予約と、当日のキャンセルは含まれていません。'),
        'finalNote': None, 'hasHistory': True, 'pushBook': hpb_booked(active),
        'fillNote': (f"メニュー未入力の{none}件は0円で見込んでいます。" if zero else
                     f"メニュー未入力の{none}件は、前月の未入力の方の実績（初診{yen(fill['初診'])}円・再診{yen(fill['再診'])}円）で補完しています。"),
        'nomenuZero': zero,
        'coef': coef,
        # 0:00 snapshot: which reservations were active when this forecast was made (first 8 chars of the
        # scheduleId). The next run uses it to find the cancellations made during the day.
        'snap': sorted(r['scheduleId'][:8] for r in active),
    }


def resv_month(raw, d, act, rest_days, base_days, wavg):
    """月末の着地金額（予約者ベース）: reservations already booked for the rest of the month, × 来院率,
    corrected by how the base month's 'booked by the same day' reservations turned into results."""
    cut = d  # reservations booked before D 0:00 (as known at the run)
    from data import JST
    t0 = dt.datetime.combine(cut, dt.time(), JST)
    rows = [r for e in rest_days for r in raw.sched.get(e, []) if not excluded(r) and reserved_at(r) < t0]
    R = rate(d)  # the base month is weighted the same way, so the correction ratio stays consistent
    P = sum(R[vtype(r)] * resv(r) for r in rows)
    k = cut.day  # same position in the base month
    b_rest = [e for e in base_days if e.day >= k]
    if b_rest:
        b0 = dt.datetime.combine(b_rest[0], dt.time(), JST)
        b_rows = [r for e in b_rest for r in raw.sched.get(e, []) if not excluded(r) and reserved_at(r) < b0]
        bP = sum(R[vtype(r)] * resv(r) for r in b_rows)
        bC = sum(visit_total_all(raw, e) for e in b_rest)
        ratio = bC / bP if bP else 1
    else:
        b_rows, ratio = [], 1
    return {'act': act, 'Pnow': round(P), 'n': len(rows), 'resv': sum(resv(r) for r in rows), 'ratio': round(ratio, 3),
            'floor': round(act + P), 'land': round(act + P * ratio), 'wk': round(act + sum(wavg[wd(e)] for e in rest_days)),
            'asof': dlabel(d - dt.timedelta(days=1)), 'days': len(rest_days), 'sepN': len(b_rows)}


def target(raw, ym, today, today_cur, goal, base_stats_, morning, prev_total, prev_label, base_days):
    from data import month_days
    days = month_days(ym)
    rows = []
    for e in days:
        if e < today:
            rows.append([dlabel(e), wd(e), pay_day(raw, e), 'actual'])
        elif e == today:
            rows.append([dlabel(e), wd(e), today_cur, 'today'])
        else:
            rows.append([dlabel(e), wd(e), base_stats_['wavg'][wd(e)], 'proj'])
    act = sum(r[2] for r in rows if r[3] == 'actual')
    rest = [e for e in days if e >= today]
    return {'target': goal, 'days': len(days), 'rows': rows, 'wavg': base_stats_['wavg'], 'acc': base_stats_['acc'],
            'month': f'{int(ym[5:])}月', 'prev': {'month': prev_label, 'total': prev_total}, 'morning': morning,
            'resvMonth': resv_month(raw, today, act, rest, base_days, base_stats_['wavg']) if rest else None}


# ---------------------------------------------------------------- 月まとめ ----

def month_metrics(raw, days, label):
    """One column of 「前2か月との比較」 (スタッフ・インフルエンサー除く), from the API."""
    X = [Day(raw, d) for d in days]
    vis = [r for x in X for r in x.visited]
    n = len(days)
    core = sum(paid(r) for r in vis)
    payers, kinds, ups, dns, nm, course = 0, [], 0, 0, 0, 0
    for x in X:
        for r in x.visited:
            k = len({t.get('productTitle') for t in x.tasks.get(r['visitorId'], [])})
            if paid(r) > 0:
                payers += 1
                kinds.append(k)
            elif k:
                course += 1
            if 0 < resv(r) < paid(r):
                ups += paid(r) - resv(r)
            if 0 < paid(r) < resv(r):
                dns += paid(r) - resv(r)
            nm += resv(r) == 0
    buys = [e for d in days for e in raw.prepaid.get(d, []) if e.get('chargingAmountType') == 'BALANCE' and e['chargingType'] == 'CHARGE']
    return {'m': label, 'perday': round(core / n), 'vday': round(len(vis) / n, 1), 'aov': round(core / len(vis)) if vis else 0,
            'first': round(sum(1 for r in vis if vtype(r) == '初診') / n, 1), 'rep': round(sum(1 for r in vis if vtype(r) == '再診') / n, 1),
            'single': round(sum(1 for k in kinds if k == 1) / payers, 3) if payers else 0,
            'tpp': round(sum(kinds) / payers, 2) if payers else 0, 'up': round(ups / n), 'dn': round(dns / n),
            'nm': round(nm / len(vis), 3) if vis else 0, 'course': round(course / n, 1),
            'prep': [len(buys), sum(money(e.get('chargingAmountV2')) for e in buys)]}


def month_summary(raw, ym, recs, target, nxt):
    """Numbers of the 「◯月まとめ」 tab for month YM. RECS = the page's day records of that month
    (朝の予想 is only in them). NXT = {'label', 'target', 'days'} of the following month (OKR)."""
    from data import month_days
    import statistics
    days = month_days(ym)
    y, m = map(int, ym.split('-'))

    def prev(k):
        mm = (y * 12 + m - 1 - k)
        return f'{mm // 12}-{mm % 12 + 1:02d}'
    months = [month_metrics(raw, month_days(prev(k)), f'{int(prev(k)[5:])}月') for k in (2, 1, 0)]
    core = lambda r: r['C'] - r.get('Cex', 0)  # noqa: E731
    pb = collections.Counter()
    for d in days:
        for k, v in pay_bridge(raw, d).items():
            pb[k] += v
    pp = [e for d in days for e in raw.prepaid.get(d, []) if e.get('chargingAmountType') == 'BALANCE']
    charges = [e for e in pp if e['chargingType'] == 'CHARGE']
    use = -sum(money(e.get('chargingAmountV2')) for e in pp if e['chargingType'] == 'PAYMENT') \
        - sum(money(e.get('chargingAmountV2')) for e in pp if e['chargingType'] == 'PAYMENT_CANCEL')
    allv = {d: visit_total_all(raw, d) for d in days}
    week = []
    for w in '月火水木金土日':
        rr = [r for r in recs if r['wd'] == w]
        dd = [d for d in days if wd(d) == w]
        if rr:
            week.append([w, round(statistics.mean(allv[d] for d in dd)), round(div(sum(map(core, rr)), sum(r['Amorning'] for r in rr), 1) - 1, 3)])

    def agg(key, order=None):
        g = {}
        for r in recs:
            for a in r[key]:
                e = g.setdefault(a[0], [a[0], 0, 0, 0])
                for i in (1, 2, 3):
                    e[i] += a[i]
        v = [e for e in g.values() if e[1] >= 20]
        return sorted(v, key=lambda e: order.index(e[0]) if order and e[0] in order else 99) if order else sorted(v, key=lambda e: -e[2])
    total = pb['total']
    M = sum(r['Amorning'] for r in recs)
    C = sum(r['C'] for r in recs)
    n = len(days)
    S = {'key': ym, 'y': y, 'm': m, 'label': f'{m}月', 'total': total, 'target': target, 'days': n,
         'perdayAll': round(total / n), 'M': M, 'C': C, 'plusDays': sum(1 for r in recs if r['C'] > r['Amorning']),
         'sd': {'n': round(statistics.mean(r['sd']['n'] for r in recs), 1), 'paid': sum(r['sd']['paid'] for r in recs)},
         'same': round(div(sum(r['sameN'] for r in recs), sum(r['bookN'] for r in recs)), 3),
         'canc': round(div(sum(r['cancN'] for r in recs), sum(r['fullN'] for r in recs)), 3),
         'months': months, 'week': week, 'ch': agg('ch'), 'ages': agg('ages', config.AGE_BANDS),
         'top': extra(raw, days)['trTop'][:5], 'morningPerDay': round(M / n), 'totalVisit': sum(allv.values()),
         'pay': {k: pb[k] for k in ('card', 'cash', 'pre', 'cancel', 'refund', 'cancelN')},
         'bridge': {'prepCharge': sum(money(e.get('chargingAmountV2')) for e in charges), 'prepChargeN': len(charges),
                    'prepUse': use, 'goods': pb['goods']},
         'next': nxt}
    S['pay']['approved'] = pb['card'] + pb['cash'] + pb['pre']
    return S


def summary_facts(S):
    """Plain facts for the person / Claude who writes the まとめ sentences (all derived from S)."""
    cur, prv = S['months'][2], S['months'][1]
    per_t = S['target'] / S['days'] if S['target'] else None
    keys = {'perday': '1日あたりの売上', 'vday': '1日あたりの来院', 'aov': '客単価', 'first': '1日あたりの初診', 'rep': '1日あたりの再診',
            'single': '1施術だけの方の割合', 'tpp': '1人あたりの施術数', 'up': '増額（1日あたり）', 'dn': '減額（1日あたり）',
            'nm': 'メニュー未入力の割合', 'course': 'コース消化の0円来院（1日あたり）'}
    return {
        '目標達成率': round(S['total'] / S['target'], 3) if S['target'] else None,
        '日割り目標（1日あたり）': round(per_t) if per_t else None,
        '実決済÷朝の予想−1': round(div(S['C'], S['M'], 1) - 1, 3),
        '前2か月との比較（古い順）': {keys[k]: [m[k] for m in S['months']] for k in keys},
        '前月からの変化': {keys[k]: round(cur[k] - prv[k], 3) for k in keys},
        '曜日別（売上の1日平均、日割り目標との差、上乗せ率）': [[w[0], w[1], (w[1] - round(per_t)) if per_t else None, w[2]] for w in S['week']],
        '経路別（来院20件以上: 名前, 来院, 決済額, うち初診, 客単価）': [[c[0], c[1], c[2], c[3], round(c[2] / c[1])] for c in S['ch']],
        '年代別（来院20件以上: 年代, 来院, 決済額, うち初診, 客単価）': [[c[0], c[1], c[2], c[3], round(c[2] / c[1])] for c in S['ages']],
        '売れた施術（上位5: 名前, 人数, 金額）': S['top'],
        '当日キャンセル率': S['same'], 'キャンセル率（全予約）': S['canc'],
        '翌月': S['next'],
    }


# ---------------------------------------------------------------- 施術データの価格チェック ----

def treatment_price_problem(raw, d, min_tasks=10, min_priced=0.3):
    """None, or why the 施術 (procedure task) data of D looks incomplete: tasks without 施術実施額.
    Normally about 70% of the tasks of a day carry a ticket price (2026-09/10); a day whose tasks are all
    (or nearly all) at 0 円 has prices not reflected yet, and must not be closed with them."""
    ts = [t for v in proc_tasks(raw, d).values() for t in v]
    if len(ts) < min_tasks:
        return None
    priced = sum(1 for t in ts if money(t.get('ticketPriceV2')) > 0)
    amt = sum(money(t.get('ticketPriceV2')) for t in ts)
    if amt == 0 or priced / len(ts) < min_priced:
        return f'{d}: 施術{len(ts)}件のうち施術実施額があるのは{priced}件（合計{round(amt):,}円）'
    return None


def record_price_problem(rec):
    """The same check on a published day record (trTot = 施術 rows, amount, people)."""
    t = rec.get('trTot') or {}
    if t.get('n', 0) >= 10 and not t.get('amt'):
        return f"{rec['date']}: 売れた施術 {t['n']}件・{t.get('pts')}人なのに金額0円"
    return None
