"""看護師ダッシュボードの HTML から `const EMBED = {...};` を読み書きし、ページの集計（JS の compute / build）を
Python でそのまま再現する（verify.py・build.py の照合用）。

画面は EMBED（施術・購入・満足度調査の行）とページ内の設定 DOCTORS・NON_STAFF・ALIAS・MENTION から
JS で描画される。build.py は EMBED の行だけを差し替え、CSS / JS / 設定には触れない。
compute() / board() は JS の compute() / build() / render() の数値部分を1行ずつ移したもの。
JS を変えたらここも合わせる（check_render.js が Chromium の表示とこの再現を突き合わせる）。
"""
import datetime as dt
import decimal
import math
import json
import re

EMBED_LINE = re.compile(r'^const EMBED = (\{.*\});[ \t]*$', re.M)
WRAP_HEAD = re.compile(r'^<!doctype html><html><head><meta charset=utf8>.*?</head><body>', re.S | re.I)
DATE_RE = re.compile(r'^\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}$')
TRIVIAL = re.compile(r'^(なし|特になし|無し|ない|없음\.?|특별히 없음|-|ー|特にありません|とくになし)$')


def read_html(path):
    t = open(path, encoding='utf-8').read()
    m = WRAP_HEAD.match(t)
    if m and '<title>NaA 看護師' not in t[:m.end()]:
        t = t[m.end():]
        t = t[:t.rindex('</body></html>')] if t.rstrip().endswith('</body></html>') else t
    return t


def get_embed(html):
    m = EMBED_LINE.search(html)
    if not m:
        raise ValueError('const EMBED = {...}; not found')
    return json.loads(m.group(1))


def set_embed(html, e):
    js = json.dumps(e, ensure_ascii=False).replace('</', '<\\/')
    out, n = EMBED_LINE.subn(lambda _: 'const EMBED = ' + js + ';', html, count=1)
    if n != 1:
        raise ValueError('const EMBED = {...}; not found')
    return out


def _js_literal(html, name, close):
    m = re.search(r'^const ' + name + r' = (.*?' + re.escape(close) + r');', html, re.M | re.S)
    if not m:
        raise ValueError(f'const {name} not found')
    body = re.sub(r'//[^\n]*', '', m.group(1))
    body = re.sub(r"'((?:[^'\\]|\\.)*)'", lambda x: json.dumps(x.group(1), ensure_ascii=False), body)
    body = re.sub(r',\s*([}\]])', r'\1', body)
    return json.loads(body)


def config(html):
    """ページ内の設定（医師・非個人名・表記ゆれ・輝き言及の追加語）。"""
    return dict(DOCTORS=_js_literal(html, 'DOCTORS', ']'), NON_STAFF=_js_literal(html, 'NON_STAFF', ']'),
                ALIAS=_js_literal(html, 'ALIAS', '}'), MENTION=_js_literal(html, 'MENTION', '}'))


def _js(v):
    return json.dumps(v, ensure_ascii=False, separators=(',', ':')).replace('"', "'")


def set_config(html, cfg):
    """DOCTORS・NON_STAFF・ALIAS・MENTION の定数の行を cfg の内容で書き直す（ほかの JS には触れない）。"""
    subs = [(r"^const DOCTORS = \[.*?\];", 'const DOCTORS = ' + _js(cfg['DOCTORS']) + ';'),
            (r"^const NON_STAFF = \[.*?\];", 'const NON_STAFF = ' + _js(cfg['NON_STAFF']) + ';'),
            (r"^const ALIAS = \{.*?\};", 'const ALIAS = ' + _js(cfg['ALIAS']) + ';'),
            (r"^const MENTION = \{.*?\n\};", 'const MENTION = { // extra tokens for 輝きスタッフ\n  '
             + ','.join(f'{_js(k)}:{_js(v)}' for k, v in cfg['MENTION'].items()) + '\n};')]
    for pat, rep in subs:
        html, n = re.subn(pat, lambda _: rep, html, count=1, flags=re.M | re.S)
        if n != 1:
            raise ValueError(f'constant not found: {pat[:20]}')
    return html


# ------------------------------------------------------------- JS の compute / build の再現

def norm(s):
    return '' if s is None else re.sub(r'[\s　﻿]', '', str(s))


def dstr(v):
    if v is None:
        return None
    m = re.search(r'(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})', str(v))
    return f'{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}' if m else None


class Calc:
    def __init__(self, cfg):
        self.cfg = cfg
        self.non_staff = {norm(x) for x in cfg['NON_STAFF']}

    def canon(self, s):
        n = norm(s)
        return self.cfg['ALIAS'].get(n) or n

    def is_doctor(self, n):
        return n in self.cfg['DOCTORS']

    def is_non_staff(self, n):
        return not n or n in self.non_staff

    def compute(self, D, day=None):
        path, leaves = [], []
        for r in D['T']:
            g, cat, item, tanto, couns = r[:5]
            dur = r[5] if len(r) > 5 and isinstance(r[5], (int, float)) and not isinstance(r[5], bool) else None
            std = (r[6] if len(r) > 6 else None) or None
            one = len(r) > 7 and r[7] == 1
            hm = (r[8] if len(r) > 8 else None) or ''
            if isinstance(g, str) and '->' in g:
                path = [s.strip() for s in g.split('->')[1:]]
                continue
            if cat is None and item is None and tanto is None and couns is None:
                continue
            di = next((i for i, s in enumerate(path) if DATE_RE.match(s)), -1)
            if di < 1:
                continue
            leaves.append(dict(perf=[x for x in map(self.canon, (path[di - 1] or '').split(',')) if x],
                               date=dstr(path[di]), pt=norm(path[di + 1] if di + 1 < len(path) else None),
                               cat=cat, item=item, tanto=self.canon(tanto), dur=dur, std=std, one=one, hm=hm))
        proc = [l for l in leaves if l['item'] is not None]
        dates = sorted({l['date'] for l in proc if l['date']})
        is_m = bool(day) and len(day) == 7   # 'YYYY-MM' = 月の表示

        def in_sel(d):
            return not day or ((d or '').startswith(day) if is_m else d == day)
        if day:
            proc = [l for l in proc if in_sel(l['date'])]
        roster = {}

        def get(n):
            if n not in roster:
                roster[n] = dict(name=n, cnt=0, visits=set(), assist=0, days={}, cats={}, nomFix=0, nomEst=0, inTreat=False,
                                 durs=[], idur={})
            return roster[n]
        for l in proc:
            for n in [p for p in l['perf'] if not self.is_doctor(p) and not self.is_non_staff(p)]:
                o = get(n)
                o['inTreat'] = True
                o['cnt'] += 1
                o['visits'].add(l['date'] + '|' + l['pt'])
                o['days'][l['date']] = o['days'].get(l['date'], 0) + 1
                c = (l['cat'] or '未分類').split(',')[-1]
                o['cats'][c] = o['cats'].get(c, 0) + 1
                if l['dur'] is not None:
                    o['durs'].append(l['dur'])
                    o['idur'].setdefault(l['item'], []).append(l['dur'])
        menu_dur = {}
        for l in proc:
            if l['dur'] is not None and any(p in roster for p in l['perf']):
                menu_dur.setdefault(l['item'], []).append(l['dur'])
        S = D.get('std') or {}
        std_recs = [dict(ns=[p for p in l['perf'] if p in roster], d=l['date'], s=l['std'], v=l['dur']) for l in proc
                    if l['std'] and l['dur'] is not None and S.get(l['std']) is not None]
        std_recs = [x for x in std_recs if x['ns']]
        okr_recs = [dict(ns=[p for p in l['perf'] if p in roster], d=l['date'],
                         s=l['std'] if l['std'] and S.get(l['std']) is not None else None, v=l['dur'], hm=l['hm'])
                    for l in proc if l['one']]
        okr_recs = [x for x in okr_recs if x['ns']]
        for l in proc:
            if l['tanto'] and l['tanto'] not in l['perf'] and any(map(self.is_doctor, l['perf'])) and l['tanto'] in roster:
                roster[l['tanto']]['assist'] += 1
        nurse_set = list(roster)

        def resolve_fee(s):
            c = self.canon(re.sub(r'^看護師_', '', norm(s)))
            if c in nurse_set:
                return c
            return next((n for n in nurse_set if n.startswith(c) or n.endswith(c)), c)
        visits = {}
        for dt_, p_, fee, fee_cat, cls, status in D['P']:
            d, p = dstr(dt_), norm(p_)
            v = visits.setdefault(d + '|' + p if d else 'null|' + p, dict(d=d, p=p, cls=cls or '', fees=[]))
            if cls:
                v['cls'] = cls
            if fee_cat == '指名料' and norm(fee).startswith('看護師') and status != '返金済み':
                v['fees'].append(resolve_fee(fee))
        est_unassigned = 0
        for v in visits.values():
            if day and not in_sel(v['d']):
                continue
            for n in v['fees']:
                get(n)['nomFix'] += 1
            if not v['fees'] and '看護師指名あり' in v['cls']:
                ls = [l for l in proc if l['date'] == v['d'] and l['pt'] == v['p']]
                cands = list(dict.fromkeys(n for l in ls for n in l['perf'] if n in nurse_set))
                if not cands:
                    cands = list(dict.fromkeys(l['tanto'] for l in ls if l['tanto'] in nurse_set))
                if cands:
                    for n in cands:
                        get(n)['nomEst'] += 1
                else:
                    est_unassigned += 1
        sel = [d for d in dates if in_sel(d)]
        p0 = (sel[0] if sel else None) if is_m else day or (dates[0] if dates else None)
        p1 = (sel[-1] if sel else None) if is_m else day or (dates[-1] if dates else None)
        resp, shine = {}, []
        for rd, _pt, typ, target, qtype, title, score, val, rid in D['S']:
            d = dstr(rd)
            if title and '輝いて' in str(title) and val:
                shine.append(dict(d=d, txt=str(val)))
            if typ != '施術者':
                continue
            n = self.canon(target)
            if not n or self.is_doctor(n) or self.is_non_staff(n):
                continue
            k = f'{rid}|{n}'
            resp.setdefault(k, dict(n=n, d=d))
            if qtype == '数値入力式' and score is not None:
                resp[k]['score'] = float(score)
            elif qtype != '数値入力式':
                resp[k]['text'] = val
        resp_list = [x for x in resp.values() if x.get('score') is not None or x.get('text')]
        return dict(proc=proc, dates=dates, roster=roster, resp=resp_list, shine=shine, p0=p0, p1=p1, day=day,
                    isM=is_m, ndays=len(sel) if is_m else None, menuDur=menu_dur, stdRecs=std_recs, okrRecs=okr_recs, std=S,
                    est_unassigned=est_unassigned, pDates={v['d'] for v in visits.values()},
                    sDates={dstr(r[0]) for r in D['S']})

    def board(self, C, voc_mode='same'):
        """JS の build(): 看護師ごとの行（スコアボード・散布図・ヒートマップ・VOC の元）。"""
        def in_p(d):
            return voc_mode == 'all' or (d and C['p0'] and C['p0'] <= d <= C['p1'])
        vocs = [r for r in C['resp'] if in_p(r['d'])]
        names = list(dict.fromkeys(list(C['roster']) + [r['n'] for r in vocs]))
        rows = []
        for n in names:
            o = C['roster'].get(n) or dict(cnt=0, visits=set(), assist=0, days={}, cats={}, nomFix=0, nomEst=0, inTreat=False,
                                           durs=[])
            mine = [v for v in vocs if v['n'] == n]
            sc = [v['score'] for v in mine if v.get('score') is not None]
            avg = sum(sc) / len(sc) if sc else None
            st = 'na'
            if sc:
                st = 'good'
                if avg < 4.5 or min(sc) <= 3:
                    st = 'warn'
                if avg < 4.0 or min(sc) <= 2:
                    st = 'crit'
            toks = [n] + self.cfg['MENTION'].get(n, [])
            ment = sum(1 for s in C['shine'] if in_p(s['d']) and any(t in norm(s['txt']) for t in toks))
            comments = [v for v in mine if v.get('text') and not TRIVIAL.match(re.sub(r'[。．.！!、]+$', '', norm(v['text'])))]
            nv, nom = len(o['visits']), o['nomFix'] + o['nomEst']
            rows.append(dict(name=n, cnt=o['cnt'], pts=nv, assist=o['assist'], days=dict(o['days']), cats=dict(o['cats']),
                             nomFix=o['nomFix'], nomEst=o['nomEst'], nom=nom, rate=nom / nv if nv else None, avg=avg,
                             n=len(sc), low=sum(1 for s in sc if s <= 3), st=st, ment=ment,
                             comments=sorted([(v.get('score'), v['d'] or '', str(v['text'])) for v in comments], key=str),
                             inTreat=o['inTreat'], dur=median(o.get('durs', [])), dn=len(o.get('durs', [])),
                             idur={k: (median(v) if len(v) >= MENU_MIN else None, len(v)) for k, v in o.get('idur', {}).items()}))
        return [r for r in rows if r['inTreat'] or r['n'] > 0]

    def tiles(self, C, rows, call):
        """ヘッダーとサマリーの数値（JS の render() の前半）。"""
        treat = [r for r in rows if r['inTreat']]
        fix, est = sum(r['nomFix'] for r in rows), sum(r['nomEst'] for r in rows)
        tot_pts = sum(r['pts'] for r in treat)
        all_n = sum(r['n'] for r in rows)
        all_sc = sum(r['avg'] * r['n'] for r in rows if r['avg'] is not None)
        one = bool(C['day']) and not C['isM']
        no_p = one and C['day'] not in C['pDates']
        no_s = one and C['day'] not in C['sDates']
        return dict(period=(C['p0'], C['p1'], C['ndays'] or len(C['dates'])), nurses=len(treat), cnt=sum(r['cnt'] for r in treat),
                    pts=tot_pts, nom=None if no_p else fix + est, nomFix=None if no_p else fix, nomEst=None if no_p else est,
                    rate=None if no_p or not tot_pts else (fix + est) / tot_pts,
                    voc=to_fixed2(all_sc / all_n) if all_n else None, voc_n=all_n,
                    flagged=sorted(r['name'] for r in rows if r['st'] in ('crit', 'warn')),
                    gapP=[d for d in call['dates'] if d not in call['pDates']],
                    gapS=[d for d in call['dates'] if d not in call['sDates']],
                    unassigned=C['est_unassigned'], noS=no_s, menus=menu_table(C, treat))


def median(xs):
    """JS の med() と同じ（偶数個は真ん中2つの平均。秒の整数なので丸めの差は出ない）。"""
    if not xs:
        return None
    s, k = sorted(xs), len(xs) // 2
    return s[k] if len(xs) % 2 else (s[k - 1] + s[k]) / 2


def minutes(sec):
    """画面の表示（JS の Math.round(sec/60)+'分'）。"""
    return '–' if sec is None else f'{math.floor(sec / 60 + 0.5)}分'


def menu_table(C, treat):
    """施術別の表（JS の menuTable()）: [(メニュー, 全体の中央値, 件数, {看護師: (中央値 or None, 件数)})]。"""
    M = C.get('menuDur', {})
    menus = sorted((k for k, v in M.items() if len(v) >= MENU_MIN), key=lambda k: (-len(M[k]), k))[:MENU_TOP]
    return [(m, median(M[m]), len(M[m]), {r['name']: r['idur'][m] for r in treat if m in r['idur']}) for m in menus]


def to_fixed2(v):
    """JS の toFixed(2) と同じ丸め（2進数の値そのままで四捨五入。4.625 -> '4.63'。Python の :.2f は '4.62'）。"""
    return str(decimal.Decimal(v).quantize(decimal.Decimal('0.01'), decimal.ROUND_HALF_UP))


def months(dates):
    """表示できる月（'YYYY-MM'）。"""
    return sorted({d[:7] for d in dates if d})


# 月の切り替え（2026-11-02、オーナーの依頼）: 9月からの全期間を1ページに持ち、全期間・月・日で切り替える。
# 公開中のページの JS をこの置き換えで直す（何度かけても同じ）。compute() / tiles() の Python 再現も同じ形にしてある。
MONTH_JS = [
    ("  if(day) proc=proc.filter(l=>l.date===day);",
     "  const isM=!!day&&day.length===7, inSel=d=>!day||(isM?String(d||'').startsWith(day):d===day);\n"
     "  if(day) proc=proc.filter(l=>inSel(l.date));"),
    ("    if(day && v.d!==day) continue;", "    if(day && !inSel(v.d)) continue;"),
    ("  const p0=day||dates[0], p1=day||dates[dates.length-1];",
     "  const sel=dates.filter(inSel);\n"
     "  const p0=isM?sel[0]:(day||dates[0]), p1=isM?sel[sel.length-1]:(day||dates[dates.length-1]);"),
    ("  return {proc,dates,roster,respList,shine,p0,p1,day,estUnassigned,nurseSet,pDates,sDates};",
     "  return {proc,dates,roster,respList,shine,p0,p1,day,isM,ndays:isM?sel.length:null,estUnassigned,nurseSet,pDates,sDates};"),
    ("  const noP=C.day&&!C.pDates.has(C.day), noS=C.day&&!C.sDates.has(C.day);",
     "  const one=C.day&&!C.isM; const noP=one&&!C.pDates.has(C.day), noS=one&&!C.sDates.has(C.day);"),
    ("施術・購入：${C.day?C.day.replaceAll", "施術・購入：${one?C.day.replaceAll"),
    ("+'（'+C.dates.length+'日間）'}", "+'（'+(C.ndays||C.dates.length)+'日間）'}"),
    ("(C.day?'同日の予約分':'施術と同期間の予約分')", "(one?'同日の予約分':'施術と同期間の予約分')"),
    ("  heat('daily',allTreat,CALL.dates,r=>d=>r.days[d]||0,d=>md(d)+'('+wd(d)+')',day);",
     "  heat('daily',allTreat,scopeDates(),r=>d=>r.days[d]||0,d=>md(d)+'('+wd(d)+')',C.isM?null:day);"),
    ("  const opts=[[null,'全期間'],...CALL.dates.map(d=>[d,md(d)])];",
     "  const months=[...new Set(CALL.dates.map(d=>d.slice(0,7)))];\n"
     "  const opts=[[null,'全期間'],...months.map(m=>[m,(+m.slice(5))+'月']),...scopeDates().map(d=>[d,md(d)])];"),
    ("function setDay(d){",
     "// 日のボタンと日別のヒートマップは、選んでいる月（全期間のときは最新の月）の日だけ\n"
     "function scopeDates(){ const ms=[...new Set(CALL.dates.map(d=>d.slice(0,7)))]; const m=day?day.slice(0,7):ms[ms.length-1];"
     " return CALL.dates.filter(d=>d.startsWith(m)); }\n"
     "function setDay(d){"),
]
MONTH_MARK = 'function scopeDates()'


# 月のボタンが増えても「全期間」「9月」が縦に潰れないように（ボタンは折り返さず、バーは横にスクロール）
MONTH_CSS = '#dayBar{overflow-x:auto;max-width:100%}#dayBar button{white-space:nowrap;flex:0 0 auto}'


def migrate_months(html):
    """公開中のページの JS を、全期間・月・日の切り替えに直す（済んでいれば何もしない）。"""
    if MONTH_CSS not in html:
        if html.count('</style>') < 1:
            raise SystemExit('STOP: the page has no </style>; cannot add the month-bar CSS')
        html = html.replace('</style>', MONTH_CSS + '\n</style>', 1)
    if MONTH_MARK in html:
        return html
    for old, new in MONTH_JS:
        if html.count(old) != 1:
            raise SystemExit(f'STOP: the page JS is not what migrate_months expects: {old[:60]!r}')
        html = html.replace(old, new)
    return html


# 施術時間の目安（2026-11-17、オーナーの依頼）: 看護師別の表に「施術時間（目安）」の列を足す。
# T の明細の6列目（秒。aggregate.durations）の中央値。Excel 版の行には無いので「–」。何度かけても同じ。
DUR_NOTE = ('        <p><b>施術時間（目安）</b>：1件あたりの所要時間の中央値。KOS に施術の開始時刻が無いため、'
            '「施術者の割当（同じ来院で前の施術があればその完了）」から「完了」までの時間で代用。'
            '入力の遅れなどで実際の施術時間とはずれるので、看護師間の比較の目安として見る。'
            '0分以下・120分超は除外。n は計算できた件数。施術別の表は「施術時間（目安）」のタブ（同じメニューどうしの比較、3件未満は「–」）。</p>\n')
MENU_TOP, MENU_MIN = 15, 3   # 施術別の表: 計算できた件数の多いメニュー上位15、マスは3件以上で表示
MENU_HTML = ('  <section class="panel" id="tabDur" hidden>\n'
             '    <div class="sec-head"><h2>施術別の施術時間（目安）</h2>'
             '<p>看護師が施術者のメニュー（計算できた件数の多い上位15）。各マスは中央値、3件未満は「–」。同じメニューの中で濃いほど長い</p></div>\n'
             '    <div class="scroll" id="mdur"></div>\n'
             '    <p class="sub" style="margin:10px 0 0">施術時間（目安）：KOS に施術の開始時刻が無いため、「施術者の割当（同じ来院で前の施術があればその完了）」'
             'から「完了」までの時間の中央値。0分以下・120分超は除外。入力の遅れで実際の時間とはずれるので、同じメニューの中での比較の目安として見る。'
             '期間は上の「全期間・月・日」のボタンと共通。スコアボードで看護師を選ぶと、その看護師の列が強調される。</p>\n'
             '  </section>\n')
# タブ（2026-11-18、オーナーの依頼）: 「スコアボード」と「施術時間（目安）」。施術別の表は「施術時間（目安）」のタブだけに出す。
# .wrap の直下の section を切り替える（id="tabDur" だけが施術時間のタブ、ほかはスコアボード）。期間・VOC のボタンは共通。
TAB_HTML = ('  <div class="seg tabs" role="tablist" aria-label="表示の切り替え" id="tabBar">'
            '<button type="button" role="tab" data-t="board" aria-selected="true" aria-pressed="true">スコアボード</button>'
            '<button type="button" role="tab" data-t="dur" aria-selected="false" aria-pressed="false">施術時間（目安）</button></div>\n')
TAB_CSS = '.seg.tabs{justify-self:start}.seg.tabs button{padding:8px 18px;font-size:13.5px}'
TAB_JS = ("// タブ: スコアボード／施術時間（目安）。期間のボタンは共通\n"
          "let tab='board';\n"
          "function setTab(t){ tab=t; document.querySelectorAll('#tabBar button').forEach(b=>{const on=b.dataset.t===t;"
          " b.setAttribute('aria-pressed',on); b.setAttribute('aria-selected',on);});"
          " document.querySelectorAll('.wrap > section').forEach(s=>s.hidden=(t==='dur')!==(s.id==='tabDur')); }\n"
          "document.querySelectorAll('#tabBar button').forEach(b=>b.onclick=()=>setTab(b.dataset.t));\n")
MENU_FN = (
    "// 施術別の施術時間（目安）: 行＝メニュー（全体の件数の多い順）、列＝全体と看護師（施術件数の多い順）\n"
    "function menuTable(rows){\n"
    "  const M=C.menuDur||{}, mins=s=>Math.round(s/60)+'分';\n"
    "  const menus=Object.keys(M).filter(k=>M[k].length>=3).sort((a,b)=>M[b].length-M[a].length||(a<b?-1:a>b?1:0)).slice(0,15);\n"
    "  const ns=[...rows].sort((a,b)=>b.cnt-a.cnt);\n"
    "  if(!menus.length){ $('mdur').innerHTML='<p class=\"sub\">この期間は計算できる施術がありません</p>'; return; }\n"
    "  $('mdur').innerHTML=`<table class=\"heat\"><thead><tr><th>施術メニュー</th><th>全体</th>${ns.map(r=>`<th${selected===r.name?' style=\"color:var(--accent);font-weight:700\"':''}>${esc(r.name)}</th>`).join('')}</tr></thead><tbody>${\n"
    "    menus.map(m=>{ const all=med(M[m]); const cells=ns.map(r=>{ const xs=(r.idur||{})[m]||[]; return xs.length>=3?med(xs):(xs.length?-1:null); });\n"
    "      const hi=Math.max(all,...cells.filter(v=>v>0)), lo=Math.min(all,...cells.filter(v=>v>0)), a=v=>hi>lo?(v-lo)/(hi-lo):0;\n"
    "      return `<tr><td class=\"name\" title=\"${esc(m)}\" style=\"max-width:240px;overflow:hidden;text-overflow:ellipsis\">${esc(m)}</td><td class=\"num\" style=\"background:var(--surface-2)\"><b>${mins(all)}</b> <span class=\"sub\">n=${M[m].length}</span></td>${cells.map((v,i)=>{ const dim=selected&&selected!==ns[i].name?'opacity:.35;':''; const n=((ns[i].idur||{})[m]||[]).length;\n"
    "        return v==null?`<td style=\"${dim}\"></td>`:v<0?`<td class=\"num sub\" style=\"${dim}\" title=\"n=${n}\">–</td>`:`<td class=\"num\" title=\"n=${n}\" style=\"${dim}background:color-mix(in srgb, var(--bar) ${Math.round(10+a(v)*70)}%, var(--surface-2))\">${mins(v)}</td>`; }).join('')}</tr>`; }).join('')\n"
    "  }</tbody></table>`;\n"
    "}\n")
DUR_JS = [
    ("    const [g,cat,item,tanto,couns]=r;", "    const [g,cat,item,tanto,couns,dur]=r;"),
    ("cat, item, tanto:canon(tanto)});", "cat, item, tanto:canon(tanto), dur:typeof dur==='number'?dur:null});"),
    ("nomFix:0,nomEst:0,scores:[],comments:[],mentions:0,inTreat:false}); return roster.get(n); };",
     "nomFix:0,nomEst:0,scores:[],comments:[],mentions:0,inTreat:false,durs:[],idur:{}}); return roster.get(n); };"),
    ("o.cats[c]=(o.cats[c]||0)+1; }",
     "o.cats[c]=(o.cats[c]||0)+1; if(l.dur!=null){ o.durs.push(l.dur); (o.idur[l.item]=o.idur[l.item]||[]).push(l.dur); } }"),
    ("  for(const l of proc){ if(l.tanto ",
     "  // 施術別の施術時間（目安）: 看護師が施術者のメニューごと（1件は1回だけ数える）\n"
     "  const menuDur={}; for(const l of proc){ if(l.dur!=null && l.perf.some(p=>roster.has(p))) (menuDur[l.item]=menuDur[l.item]||[]).push(l.dur); }\n"
     "  for(const l of proc){ if(l.tanto "),
    ("estUnassigned,nurseSet,pDates,sDates};", "estUnassigned,nurseSet,pDates,sDates,menuDur};"),
    ("days:{},cats:{},nomFix:0,nomEst:0,inTreat:false};", "days:{},cats:{},nomFix:0,nomEst:0,inTreat:false,durs:[]};"),
    ("ment,comments,inTreat:o.inTreat});", "ment,comments,inTreat:o.inTreat,dur:med(o.durs||[]),dn:(o.durs||[]).length,idur:o.idur||{}});"),
    ("  heat('cats',treat,topCats,r=>c=>r.cats[c]||0,c=>c);\n", "  heat('cats',treat,topCats,r=>c=>r.cats[c]||0,c=>c);\n  menuTable(treat);\n"),
    ("function heat(id,rows,cols,getter,lab,hl=null){", MENU_FN + "function heat(id,rows,cols,getter,lab,hl=null){"),
    ("    <div class=\"scroll\" id=\"cats\"></div>\n  </section>\n",
     "    <div class=\"scroll\" id=\"cats\"></div>\n  </section>\n\n" + MENU_HTML),
    ("function build(C, vocMode){",
     "// 中央値（施術時間の目安）。偶数個は真ん中2つの平均\n"
     "const med = xs => { if(!xs.length) return null; const s=[...xs].sort((a,b)=>a-b), k=s.length>>1; return s.length%2?s[k]:(s[k-1]+s[k])/2; };\n"
     "function build(C, vocMode){"),
    ("['assist','医師施術の担当','r'],", "['assist','医師施術の担当','r'],['dur','施術時間（目安）','r'],"),
    ("      <td class=\"r num\">${r.assist||'–'}</td>\n",
     "      <td class=\"r num\">${r.assist||'–'}</td>\n"
     "      <td class=\"r\"><span class=\"num\">${r.dur==null?'–':Math.round(r.dur/60)+'分'}</span> <span class=\"sub\">n=${r.dn}</span></td>\n"),
    ("        <p id=\"excl\"></p>", DUR_NOTE + "        <p id=\"excl\"></p>"),
    ('  <section class="tiles" id="tiles" aria-label="サマリー"></section>',
     TAB_HTML + '  <section class="tiles" id="tiles" aria-label="サマリー"></section>'),
    ("$('loadBtn').onclick=()=>{$('drop').hidden=!$('drop').hidden;};\n",
     "$('loadBtn').onclick=()=>{$('drop').hidden=!$('drop').hidden;};\n" + TAB_JS),
    ('</style>', TAB_CSS + '\n</style>'),
]
DUR_MARK = 'const med = xs =>'


def migrate_duration(html):
    """公開中のページに「施術時間（目安）」の列を足す（済んでいれば何もしない）。"""
    if DUR_MARK in html:
        return html
    for old, new in DUR_JS:
        if html.count(old) != 1:
            raise SystemExit(f'STOP: the page is not what migrate_duration expects: {old[:60]!r}')
        html = html.replace(old, new)
    return html


def views(html_or_embed, cfg):
    """ページで選べる表示（全期間・各月・各日 × VOC 2種）ごとの (tiles, rows)。"""
    D = html_or_embed if isinstance(html_or_embed, dict) else get_embed(html_or_embed)
    calc = Calc(cfg)
    call = calc.compute(D)
    out = {}
    for day in [None] + months(call['dates']) + call['dates']:
        C = call if day is None else calc.compute(D, day)
        for mode in ('same', 'all'):
            rows = calc.board(C, mode)
            t = calc.tiles(C, rows, call)
            t['std'] = std_view(C, call, [r for r in rows if r['inTreat']])
            t['okr'] = okr_view(C, call, [r for r in rows if r['inTreat']])
            out[(day or 'ALL', mode)] = (t, {r['name']: r for r in rows})
    return out


# 標準時間の定着（2026-11-30、オーナーの依頼）: 「施術時間（目安）」のタブの上に、施術時間（目安）が標準時間
# （data/nurse_standard_times.csv、aggregate.std_menu で KOS の施術名と対応）以内だった割合を、看護師別・メニュー別と
# 週ごと（全期間、月曜はじまり）で出す。T の明細の7列目＝標準のメニュー名、EMBED.std＝メニュー名→分。何度かけても同じ。
STD_HTML = r'''  <section class="panel" id="tabStd" data-tab="dur" hidden>
    <div class="sec-head"><h2>標準時間の定着</h2><p>施術時間（目安）が標準時間以内だった割合。週ごとの列は全期間（月曜はじまり、3件未満は「–」）</p></div>
    <div class="tiles" id="stdTiles" style="margin-bottom:16px"></div>
    <h3 style="font-size:14px;margin:8px 0">看護師別</h3>
    <div class="scroll" id="stdNurse"></div>
    <h3 style="font-size:14px;margin:18px 0 8px">メニュー別</h3>
    <div class="scroll" id="stdMenu"></div>
    <p class="sub" style="margin:10px 0 0">標準時間：オーナー提供の施術目安時間。KOS の施術名で対応づけ（追加ショット・追加kJ や対応の無い施術は対象外）。施術時間（目安）は入力の遅れを含むので、率の水準よりも週ごとの推移で定着を見る。期間（全期間・月・日）は上のボタンと共通（週ごとの列を除く）。</p>
  </section>
'''
STD_FN = r'''// 標準時間の定着: 施術時間（目安）≦ 標準時間 の割合。看護師別・メニュー別、週ごとの推移（全期間）
const wk = d => { const x=new Date(d+'T00:00:00'); x.setDate(x.getDate()-((x.getDay()+6)%7)); const p=v=>String(v).padStart(2,'0'); return `${x.getFullYear()}-${p(x.getMonth()+1)}-${p(x.getDate())}`; };
function stdStat(recs,S){ if(!recs.length) return null; return {n:recs.length, rate:recs.filter(x=>x.v<=S[x.s]*60).length/recs.length, diff:med(recs.map(x=>x.v-S[x.s]*60)), v:med(recs.map(x=>x.v))}; }
function stdTables(rows){
  const S=C.std||{}, recs=C.stdRecs||[], all=CALL.stdRecs||[];
  if(!Object.keys(S).length){ $('stdTiles').innerHTML=''; $('stdNurse').innerHTML='<p class="sub">標準時間のデータがありません（Excel 読み込みでは出ません）</p>'; $('stdMenu').innerHTML=''; return; }
  const weeks=[...new Set(all.map(x=>wk(x.d)))].sort();
  const sd=v=>v==null?'–':(Math.round(v/60)>0?'+':'')+Math.round(v/60)+'分';
  const wcell=st=>!st?'<td></td>':st.n<3?`<td class="num sub" title="n=${st.n}">–</td>`:`<td class="num" title="n=${st.n}" style="background:color-mix(in srgb, var(--good) ${Math.round(st.rate*60)}%, var(--surface-2));color:${st.rate>0.6?'var(--surface)':'var(--fg)'}">${pct(st.rate)}</td>`;
  const tot=stdStat(recs,S);
  $('stdTiles').innerHTML=[['標準時間内率',tot?pct(tot.rate):'–','施術時間（目安）≦ 標準時間'],['対象件数',tot?tot.n:0,'標準時間と対応できた看護師の施術'],['標準との差（中央値）',tot?sd(tot.diff):'–','施術時間（目安）− 標準時間']]
    .map(([k,v,s])=>`<div class="tile"><span class="k">${k}</span><span class="v num">${v}</span><span class="s">${esc(s)}</span></div>`).join('');
  const wh=weeks.map(w=>`<th>${md(w)}〜</th>`).join('');
  const ns=[...rows].sort((a,b)=>b.cnt-a.cnt).map(r=>r.name);
  const nrow=(label,mine,mineAll,cls)=>{ const st=stdStat(mine,S); return `<tr class="${cls}"><td class="name">${esc(label)}</td><td class="num">${st?st.n:0}</td><td class="num"><b>${st?pct(st.rate):'–'}</b></td><td class="num">${st?sd(st.diff):'–'}</td>${weeks.map(w=>wcell(stdStat(mineAll.filter(x=>wk(x.d)===w),S))).join('')}</tr>`; };
  $('stdNurse').innerHTML=`<table class="heat"><thead><tr><th>看護師</th><th>対象件数</th><th>標準時間内率</th><th>標準との差</th>${wh}</tr></thead><tbody>${
    nrow('全体',recs,all,'')+ns.map(n=>nrow(n,recs.filter(x=>x.ns.includes(n)),all.filter(x=>x.ns.includes(n)),selected===n?'sel':'')).join('')}</tbody></table>`;
  const cnt={}; recs.forEach(x=>cnt[x.s]=(cnt[x.s]||0)+1);
  const menus=Object.keys(cnt).sort((a,b)=>cnt[b]-cnt[a]||(a<b?-1:a>b?1:0));
  $('stdMenu').innerHTML=menus.length?`<table class="heat"><thead><tr><th>メニュー</th><th>標準</th><th>件数</th><th>実績（中央値）</th><th>標準との差</th><th>標準時間内率</th>${wh}</tr></thead><tbody>${
    menus.map(m=>{ const st=stdStat(recs.filter(x=>x.s===m),S), am=all.filter(x=>x.s===m);
      return `<tr><td class="name">${esc(m)}</td><td class="num">${S[m]}分</td><td class="num">${st.n}</td><td class="num">${Math.round(st.v/60)}分</td><td class="num">${sd(st.diff)}</td><td class="num"><b>${pct(st.rate)}</b></td>${weeks.map(w=>wcell(stdStat(am.filter(x=>wk(x.d)===w),S))).join('')}</tr>`; }).join('')}</tbody></table>`
    :'<p class="sub">この期間は標準時間と対応できた施術がありません</p>';
}
'''
STD_JS = [
    ("    const [g,cat,item,tanto,couns,dur]=r;", "    const [g,cat,item,tanto,couns,dur,std]=r;"),
    ("dur:typeof dur==='number'?dur:null});", "dur:typeof dur==='number'?dur:null, std:std||null});"),
    ("(menuDur[l.item]=menuDur[l.item]||[]).push(l.dur); }\n",
     "(menuDur[l.item]=menuDur[l.item]||[]).push(l.dur); }\n"
     "  const stdRecs=proc.filter(l=>l.std&&l.dur!=null&&(D.std||{})[l.std]!=null)"
     ".map(l=>({ns:l.perf.filter(p=>roster.has(p)),d:l.date,s:l.std,v:l.dur})).filter(x=>x.ns.length);\n"),
    ("nurseSet,pDates,sDates,menuDur};", "nurseSet,pDates,sDates,menuDur,stdRecs,std:D.std||{}};"),
    ("  menuTable(treat);\n", "  menuTable(treat);\n  stdTables(treat);\n"),
    ("// 施術別の施術時間（目安）: 行＝メニュー", STD_FN + "// 施術別の施術時間（目安）: 行＝メニュー"),
    ('  <section class="panel" id="tabDur" hidden>\n', STD_HTML + '  <section class="panel" id="tabDur" hidden>\n'),
    ("(s.id==='tabDur'));", "(s.id==='tabDur'||s.dataset.tab==='dur'));"),
]
STD_MARK = 'function stdTables('


def migrate_std(html):
    """公開中のページに「標準時間の定着」を足す（済んでいれば何もしない）。migrate_duration のあとにかける。"""
    if STD_MARK in html:
        return html
    for old, new in STD_JS:
        if html.count(old) != 1:
            raise SystemExit(f'STOP: the page is not what migrate_std expects: {old[:60]!r}')
        html = html.replace(old, new)
    return html


def _wk(d):
    x = dt.date.fromisoformat(d)
    return (x - dt.timedelta(days=x.weekday())).isoformat()


def _pct(v):
    return f'{math.floor(v * 100 + 0.5)}%'


def _sd(v):
    if v is None:
        return '–'
    k = math.floor(v / 60 + 0.5)
    return f"{'+' if k > 0 else ''}{k}分"


def std_stat(recs, S):
    if not recs:
        return None
    return dict(n=len(recs), rate=sum(1 for x in recs if x['v'] <= S[x['s']] * 60) / len(recs),
                diff=median([x['v'] - S[x['s']] * 60 for x in recs]), v=median([x['v'] for x in recs]))


def std_view(C, call, treat, selected=None):
    """JS の stdTables() の画面の文字（タイル・看護師別・メニュー別）。"""
    S, recs, allr = C.get('std') or {}, C.get('stdRecs') or [], call.get('stdRecs') or []
    if not S:
        return dict(tiles=[], nurse={}, menu={})
    weeks = sorted({_wk(x['d']) for x in allr})

    def wcell(st):
        return '' if not st else '–' if st['n'] < 3 else _pct(st['rate'])
    tot = std_stat(recs, S)
    tiles = [_pct(tot['rate']) if tot else '–', str(tot['n'] if tot else 0), _sd(tot['diff']) if tot else '–']

    def nrow(mine, mine_all):
        st = std_stat(mine, S)
        return [str(st['n'] if st else 0), _pct(st['rate']) if st else '–', _sd(st['diff']) if st else '–'] + \
            [wcell(std_stat([x for x in mine_all if _wk(x['d']) == w], S)) for w in weeks]
    names = [r['name'] for r in sorted(treat, key=lambda r: -r['cnt'])]
    nurse = {'全体': nrow(recs, allr)}
    for n in names:
        nurse[n] = nrow([x for x in recs if n in x['ns']], [x for x in allr if n in x['ns']])
    cnt = {}
    for x in recs:
        cnt[x['s']] = cnt.get(x['s'], 0) + 1
    menu = {}
    for m in sorted(cnt, key=lambda k: (-cnt[k], k)):
        st = std_stat([x for x in recs if x['s'] == m], S)
        am = [x for x in allr if x['s'] == m]
        menu[m] = [f'{S[m]}分', str(st['n']), f"{math.floor(st['v'] / 60 + 0.5)}分", _sd(st['diff']), _pct(st['rate'])] + \
            [wcell(std_stat([x for x in am if _wk(x['d']) == w], S)) for w in weeks]
    return dict(tiles=tiles, nurse=nurse, menu=menu)


# OKR（2026-12-02、オーナーの依頼）: 「OKR」のタブ。単品の施術（その来院の施術が1つだけ）で、標準時間を100%とし、
# 超えた分をマイナスに換算した率（換算率）の平均＝定着率。2分未満（入力のまとめ押し）・時間を計算できない・標準時間の
# 無い施術は除く。看護師別（週ごと＝全期間）、施術×看護師、大きな超過（換算率80%未満）。T の明細の8列目＝単品、9列目＝完了時刻。
OKR_MIN_SEC, OKR_BIG = 120, 0.8
OKR_HTML = r"""  <section class="panel" id="tabOkr" data-tab="okr" hidden>
    <div class="sec-head"><h2>OKR：施術時間の定着</h2><p>単品の施術で、標準時間を100%とし超えた分をマイナスに換算した率の平均。期間は上のボタンと共通（12月からは「12月」）</p></div>
    <div class="tiles" id="okrTiles"></div>
    <div class="legend" style="margin:10px 0 4px"><span class="chip good">95%以上</span><span class="chip warn">80〜95%</span><span class="chip crit">80%未満（大きな超過）</span></div>
    <h3 class="okr-h">週ごとの定着率<span class="sub">　全期間（月曜はじまり）。3件未満の週は線を切る。破線は 95% と 80%</span></h3>
    <div id="okrChart"></div>
    <h3 class="okr-h">看護師別<span class="sub">　週ごとの列は全期間（月曜はじまり、3件未満は「–」）</span></h3>
    <div class="scroll" id="okrNurse"></div>
    <h3 class="okr-h">施術 × 看護師<span class="sub">　3件以下は実績の分、4件以上は件数</span></h3>
    <div class="scroll" id="okrMatrix"></div>
    <h3 class="okr-h">大きな超過<span class="sub">　換算率80%未満、低い順に30件まで</span></h3>
    <div class="scroll" id="okrOver"></div>
    <p class="sub" style="margin:14px 0 0;line-height:1.7">単品＝その来院で施術が1つだけ（ドクター診察などの商品の無いタスクは数えない）。施術時間（目安）＝施術者の割当（同じ来院で前のタスクがあればその完了）から完了まで。換算率＝標準以内は100%、超えたら 100% −（実績 − 標準）÷ 標準。2分未満（入力のまとめ押し）・時間を計算できない・標準時間の無い施術は除外。標準時間はオーナー提供の施術目安時間。入力の遅れも含むので、大きな超過は現場で確認する。</p>
  </section>
"""
OKR_FN = r"""// OKR: 施術時間の定着（単品の施術。標準＝100%、超えた分はマイナス）。色: 95%以上 good、80〜95% warn、80%未満 crit
const okrOk=x=>x.s&&x.v!=null&&x.v>=120;
const okrScore=(x,S)=>x.v<=S[x.s]*60?1:1-(x.v-S[x.s]*60)/(S[x.s]*60);
const okrBand=v=>v>=0.95?'good':v>=0.8?'warn':'crit';
function okrStat(recs,S){ const ok=recs.filter(okrOk); if(!ok.length) return null; let t=0; for(const x of ok) t+=okrScore(x,S); return {n:ok.length, score:t/ok.length, within:ok.filter(x=>x.v<=S[x.s]*60).length}; }
// 週ごとの定着率の折れ線（全体＝青、看護師を選ぶと橙で重ねる）。3件未満の週は線を切る。破線は 95% と 80%
function okrChart(all,weeks,S){
  const W=760,H=250,m={l:44,r:110,t:14,b:30}, C1='#2F6DA3', C2='#D9622B';
  const ser=[{k:'全体',recs:all,col:C1}];
  if(selected&&all.some(x=>x.ns.includes(selected))) ser.push({k:selected,recs:all.filter(x=>x.ns.includes(selected)),col:C2});
  ser.forEach(s=>s.pts=weeks.map(w=>{ const st=okrStat(s.recs.filter(x=>wk(x.d)===w),S); return {w,v:st&&st.n>=3?st.score:null,n:st?st.n:0}; }));
  const vals=ser.flatMap(s=>s.pts.filter(p=>p.v!=null).map(p=>p.v));
  if(!vals.length){ $('okrChart').innerHTML='<p class="sub">週ごとの定着率を出せる施術がまだありません</p>'; return; }
  const lo=Math.min(0.5,Math.floor(Math.min(...vals)*10)/10), hi=1, n=weeks.length;
  const x=i=>m.l+(n<2?(W-m.l-m.r)/2:i*(W-m.l-m.r)/(n-1)), y=v=>m.t+(hi-v)/(hi-lo)*(H-m.t-m.b), cw=n<2?60:(W-m.l-m.r)/(n-1);
  let g='';
  for(let k=Math.round(lo*10);k<=10;k++){ const v=k/10, yy=y(v).toFixed(1); g+=`<line x1="${m.l}" x2="${W-m.r}" y1="${yy}" y2="${yy}" stroke="var(--line-2)"/><text x="${m.l-6}" y="${+yy+4}" text-anchor="end">${k*10}%</text>`; }
  [0.95,0.8].forEach(v=>{ const yy=y(v).toFixed(1); g+=`<line x1="${m.l}" x2="${W-m.r}" y1="${yy}" y2="${yy}" stroke="var(--fg-3)" stroke-dasharray="4 4"/><text x="${m.l+4}" y="${+yy-4}" style="font-size:10px">${Math.round(v*100)}%</text>`; });
  const step=Math.max(1,Math.ceil(n/8));
  weeks.forEach((w,i)=>{ if((n-1-i)%step===0) g+=`<text x="${x(i).toFixed(1)}" y="${H-m.b+18}" text-anchor="middle">${md(w)}〜</text>`; });
  let lastY=null;
  for(const s of ser){ let d='',pen=false; s.pts.forEach((p,i)=>{ if(p.v==null){pen=false;return;} d+=(pen?'L':'M')+x(i).toFixed(1)+' '+y(p.v).toFixed(1); pen=true; });
    g+=`<path d="${d}" fill="none" stroke="${s.col}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    s.pts.forEach((p,i)=>{ if(p.v!=null) g+=`<circle class="okr-pt" data-s="${esc(s.k)}" data-w="${p.w}" data-p="${pct(p.v)}" cx="${x(i).toFixed(1)}" cy="${y(p.v).toFixed(1)}" r="4" fill="${s.col}" stroke="var(--surface)" stroke-width="2"/>`; });
    const li=s.pts.map(p=>p.v!=null).lastIndexOf(true);
    if(li>=0){ let ly=y(s.pts[li].v)+4; if(lastY!=null&&Math.abs(ly-lastY)<14) ly=lastY+(ly>=lastY?14:-14); lastY=ly;
      g+=`<text x="${(x(li)+8).toFixed(1)}" y="${ly.toFixed(1)}" style="fill:var(--fg);font-size:11.5px">${esc(s.k)} ${pct(s.pts[li].v)}</text>`; } }
  g+=`<line id="okrX" x1="0" x2="0" y1="${m.t}" y2="${H-m.b}" stroke="var(--fg-3)" visibility="hidden"/>`;
  weeks.forEach((w,i)=>{ g+=`<rect class="okr-hit" data-i="${i}" x="${(x(i)-cw/2).toFixed(1)}" y="${m.t}" width="${cw.toFixed(1)}" height="${H-m.t-m.b}" fill="transparent"/>`; });
  const lg=ser.length>1?`<div class="legend" style="margin:0 0 6px">${ser.map(s=>`<span><i class="sw" style="background:${s.col}"></i>${esc(s.k)}</span>`).join('')}</div>`
    :'<p class="sub" style="margin:0 0 6px">看護師別の表で行を選ぶと、その看護師の線を重ねて表示</p>';
  $('okrChart').innerHTML=lg+`<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" role="img" aria-label="週ごとの定着率の推移">${g}</svg>`;
  const X=$('okrChart').querySelector('#okrX');
  $('okrChart').querySelectorAll('.okr-hit').forEach(r=>{ const i=+r.dataset.i;
    r.onmousemove=e=>{ X.setAttribute('x1',x(i)); X.setAttribute('x2',x(i)); X.setAttribute('visibility','visible');
      tip(e,`<b>${md(weeks[i])}〜 の週</b><br>`+ser.map(s=>{const p=s.pts[i]; return `${esc(s.k)}：${p.v!=null?pct(p.v):'–'}（${p.n}件）`;}).join('<br>')); };
    r.onmouseleave=()=>{ X.setAttribute('visibility','hidden'); $('tip').hidden=true; }; });
}
function okrTables(rows){
  const S=C.std||{}, recs=C.okrRecs||[], all=CALL.okrRecs||[];
  if(!Object.keys(S).length){ ['okrTiles','okrMatrix','okrOver'].forEach(id=>$(id).innerHTML=''); $('okrNurse').innerHTML='<p class="sub">標準時間のデータがありません（Excel 読み込みでは出ません）</p>'; return; }
  const m1=v=>(v/60).toFixed(1), chip=(v,inner)=>`<span class="chip ${okrBand(v)}">${inner}</span>`;
  const tot=okrStat(recs,S), ok=recs.filter(okrOk), big=ok.filter(x=>okrScore(x,S)<0.8);
  const short=recs.filter(x=>x.v!=null&&x.v<120).length, nodur=recs.filter(x=>x.v==null).length, nostd=recs.filter(x=>x.v!=null&&x.v>=120&&!x.s).length;
  $('okrTiles').innerHTML=[['定着率（換算率の平均）',tot?pct(tot.score):'–','標準時間＝100%、超えた分をマイナスに換算',tot?okrBand(tot.score):''],
    ['標準時間以内',tot?`${tot.within}/${tot.n}件`:'–',tot?`割合 ${pct(tot.within/tot.n)}`:'',''],
    ['対象件数',tot?tot.n:0,`単品 ${recs.length}件から 2分未満 ${short}・計算不可 ${nodur}・標準なし ${nostd} を除く`,''],
    ['大きな超過',big.length+'件','換算率 80%未満',big.length?'crit':'']]
    .map(([k,v,s,b])=>`<div class="tile"><span class="k">${k}</span><span class="v num"${b?` style="color:var(--${b})"`:''}>${v}</span><span class="s">${esc(s)}</span></div>`).join('');
  const weeks=[...new Set(all.map(x=>wk(x.d)))].sort();
  okrChart(all,weeks,S);
  const wcell=st=>!st?'<td class="wk"></td>':st.n<3?`<td class="wk sub" title="n=${st.n}">–</td>`:`<td class="wk" title="n=${st.n}">${chip(st.score,pct(st.score))}</td>`;
  const ns=[...rows].sort((a,b)=>b.cnt-a.cnt).map(r=>r.name);
  const per=ns.map(n=>({n,mine:recs.filter(x=>x.ns.includes(n))})).filter(o=>o.mine.length).sort((a,b)=>b.mine.filter(okrOk).length-a.mine.filter(okrOk).length);
  const nrow=(label,mine,mineAll,cls)=>{ const st=okrStat(mine,S); const bg=mine.filter(okrOk).filter(x=>okrScore(x,S)<0.8).length;
    return `<tr class="${cls}"${cls==='total'?'':` data-n="${esc(label)}" tabindex="0"`}><td class="name">${esc(label)}</td><td class="num">${mine.length}</td><td class="num">${st?st.n:0}</td><td class="num">${st?chip(st.score,`<b>${pct(st.score)}</b>`):'–'}</td><td class="num">${st?st.within+'件':'–'}</td><td class="num">${bg?`<span style="color:var(--crit);font-weight:700">${bg}</span>`:'–'}</td>${weeks.map(w=>wcell(okrStat(mineAll.filter(x=>wk(x.d)===w),S))).join('')}</tr>`; };
  $('okrNurse').innerHTML=`<table class="okr"><thead><tr><th>看護師</th><th class="r">単品</th><th class="r">対象</th><th class="r">定着率</th><th class="r">標準以内</th><th class="r">大きな超過</th>${weeks.map(w=>`<th class="wk">${md(w)}〜</th>`).join('')}</tr></thead><tbody>${
    nrow('全体',recs,all,'total')+per.map(o=>nrow(o.n,o.mine,all.filter(x=>x.ns.includes(o.n)),selected===o.n?'sel':'')).join('')}</tbody></table>`;
  $('okrNurse').querySelectorAll('tr[data-n]').forEach(tr=>{ const f=()=>{ selected=selected===tr.dataset.n?null:tr.dataset.n; render(); };
    tr.onclick=f; tr.onkeydown=e=>{ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); f(); } }; });
  const cnt={}; ok.forEach(x=>cnt[x.s]=(cnt[x.s]||0)+1);
  const menus=Object.keys(cnt).sort((a,b)=>cnt[b]-cnt[a]||(a<b?-1:a>b?1:0));
  const mn=per.filter(o=>o.mine.some(okrOk)).map(o=>o.n);
  const cell=xs=>{ const st=okrStat(xs,S); if(!st) return '<td></td>'; return `<td class="mc">${chip(st.score,`<b>${pct(st.score)}</b><span class="sub"> ${xs.length<=3?xs.map(x=>m1(x.v)).join('・')+'分':'n='+xs.length}</span>`)}</td>`; };
  $('okrMatrix').innerHTML=menus.length?`<table class="okr"><thead><tr><th>施術（標準）</th><th class="mc">全体</th>${mn.map(n=>`<th class="mc">${esc(n)}</th>`).join('')}</tr></thead><tbody>${
    menus.map(m=>{ const mine=ok.filter(x=>x.s===m); return `<tr><td class="name">${esc(m)}<span class="sub">（${S[m]}分）</span></td>${cell(mine)}${mn.map(n=>cell(mine.filter(x=>x.ns.includes(n)))).join('')}</tr>`; }).join('')}</tbody></table>`
    :'<p class="sub">この期間は対象の施術がありません</p>';
  const bl=[...big].sort((a,b)=>okrScore(a,S)-okrScore(b,S)||(a.d<b.d?-1:a.d>b.d?1:0)||(a.hm<b.hm?-1:a.hm>b.hm?1:0)).slice(0,30);
  $('okrOver').innerHTML=bl.length?`<table class="okr"><thead><tr><th>日付</th><th>完了</th><th>看護師</th><th>施術</th><th class="r">標準</th><th class="r">実績</th><th class="r">換算率</th></tr></thead><tbody>${
    bl.map(x=>`<tr><td>${md(x.d)}</td><td>${x.hm}</td><td class="name">${esc(x.ns.join('・'))}</td><td>${esc(x.s)}</td><td class="num">${S[x.s]}分</td><td class="num">${m1(x.v)}分</td><td class="num">${chip(okrScore(x,S),`<b>${pct(okrScore(x,S))}</b>`)}</td></tr>`).join('')}</tbody></table>`
    :'<p class="sub">この期間は大きな超過がありません</p>';
}
"""
# OKR の表の見た目と、スマホ幅でページが横に広がらないようにする（見出しの行・期間のボタンを画面幅に収める）
OKR_CSS = ('.okr-h{font-size:14px;margin:22px 0 8px;font-weight:700}.okr-h .sub{font-weight:400}'
           'table.okr td,table.okr th{padding:7px 10px}table.okr th.r,table.okr td.num{text-align:right}'
           'table.okr th.wk,table.okr td.wk,table.okr th.mc,table.okr td.mc{text-align:center;padding:5px 4px}'
           'table.okr tbody tr{cursor:default}table.okr tbody tr[data-n]{cursor:pointer}table.okr tr.total td{background:var(--surface-2);font-weight:700}'
           '.chip{display:inline-block;min-width:46px;padding:2px 8px;border-radius:3px;font-size:12px;line-height:1.6;white-space:nowrap}'
           '.chip .sub{color:inherit;opacity:.75}.chip.good{background:var(--good-bg);color:var(--good)}'
           '.chip.warn{background:var(--warn-bg);color:var(--warn)}.chip.crit{background:var(--crit-bg);color:var(--crit)}'
           '.wrap{grid-template-columns:minmax(0,1fr)}.wrap>*{min-width:0}'
           'header>div{min-width:0;max-width:100%}.controls{min-width:0;max-width:100%}.seg.day{min-width:0}')
OKR_JS = [
    ("    const [g,cat,item,tanto,couns,dur,std]=r;", "    const [g,cat,item,tanto,couns,dur,std,one,hm]=r;"),
    ("dur:typeof dur==='number'?dur:null, std:std||null});", "dur:typeof dur==='number'?dur:null, std:std||null, one:one===1, hm:hm||''});"),
    (".filter(x=>x.ns.length);\n  for(const l of proc){ if(l.tanto ",
     ".filter(x=>x.ns.length);\n"
     "  const okrRecs=proc.filter(l=>l.one).map(l=>({ns:l.perf.filter(p=>roster.has(p)),d:l.date,"
     "s:l.std&&(D.std||{})[l.std]!=null?l.std:null,v:l.dur,hm:l.hm})).filter(x=>x.ns.length);\n"
     "  for(const l of proc){ if(l.tanto "),
    ("menuDur,stdRecs,std:D.std||{}};", "menuDur,stdRecs,okrRecs,std:D.std||{}};"),
    ("  stdTables(treat);\n", "  stdTables(treat);\n  okrTables(treat);\n"),
    ("// 標準時間の定着: 施術時間（目安）≦ 標準時間", OKR_FN + "// 標準時間の定着: 施術時間（目安）≦ 標準時間"),
    ('  <section class="panel" id="tabStd" data-tab="dur" hidden>\n', OKR_HTML + '  <section class="panel" id="tabStd" data-tab="dur" hidden>\n'),
    ('施術時間（目安）</button></div>',
     '施術時間（目安）</button><button type="button" role="tab" data-t="okr" aria-selected="false" aria-pressed="false">OKR</button></div>'),
    ('</style>', OKR_CSS + '\n</style>'),
    ("s.hidden=(t==='dur')!==(s.id==='tabDur'||s.dataset.tab==='dur'));",
     "s.hidden=(s.dataset.tab||(s.id==='tabDur'?'dur':'board'))!==t);"),
]
OKR_MARK = 'function okrTables('


def migrate_okr(html):
    """公開中のページに「OKR」のタブを足す（済んでいれば何もしない）。migrate_std のあとにかける。"""
    if OKR_MARK in html:
        return html
    for old, new in OKR_JS:
        if html.count(old) != 1:
            raise SystemExit(f'STOP: the page is not what migrate_okr expects: {old[:60]!r}')
        html = html.replace(old, new)
    return html


def to_fixed1(v):
    """JS の toFixed(1) と同じ丸め（2進数の値そのままで四捨五入）。"""
    return str(decimal.Decimal(v).quantize(decimal.Decimal('0.1'), decimal.ROUND_HALF_UP))


def _okr_ok(x):
    return bool(x['s']) and x['v'] is not None and x['v'] >= OKR_MIN_SEC


def _okr_score(x, S):
    s = S[x['s']] * 60
    return 1 if x['v'] <= s else 1 - (x['v'] - s) / s


def okr_stat(recs, S):
    ok = [x for x in recs if _okr_ok(x)]
    if not ok:
        return None
    t = 0
    for x in ok:
        t += _okr_score(x, S)
    return dict(n=len(ok), score=t / len(ok), within=sum(1 for x in ok if x['v'] <= S[x['s']] * 60))


def okr_view(C, call, treat):
    """JS の okrTables() の画面の文字（タイル・看護師別・施術×看護師・大きな超過）。"""
    S, recs, allr = C.get('std') or {}, C.get('okrRecs') or [], call.get('okrRecs') or []
    if not S:
        return dict(tiles=[], nurse={}, matrix={}, over=[])
    tot = okr_stat(recs, S)
    ok = [x for x in recs if _okr_ok(x)]
    big = [x for x in ok if _okr_score(x, S) < OKR_BIG]
    tiles = [_pct(tot['score']) if tot else '–', f"{tot['within']}/{tot['n']}件" if tot else '–', str(tot['n'] if tot else 0), f'{len(big)}件']
    weeks = sorted({_wk(x['d']) for x in allr})

    def wcell(st):
        return '' if not st else '–' if st['n'] < 3 else _pct(st['score'])

    def nrow(mine, mine_all):
        st = okr_stat(mine, S)
        bg = sum(1 for x in mine if _okr_ok(x) and _okr_score(x, S) < OKR_BIG)
        return [str(len(mine)), str(st['n'] if st else 0), _pct(st['score']) if st else '–', f"{st['within']}件" if st else '–',
                str(bg) if bg else '–'] + [wcell(okr_stat([x for x in mine_all if _wk(x['d']) == w], S)) for w in weeks]
    names = [r['name'] for r in sorted(treat, key=lambda r: -r['cnt'])]
    per = [(n, [x for x in recs if n in x['ns']]) for n in names]
    per = sorted([o for o in per if o[1]], key=lambda o: -sum(1 for x in o[1] if _okr_ok(x)))
    nurse = {'全体': nrow(recs, allr)}
    for n, mine in per:
        nurse[n] = nrow(mine, [x for x in allr if n in x['ns']])
    cnt = {}
    for x in ok:
        cnt[x['s']] = cnt.get(x['s'], 0) + 1
    mn = [n for n, mine in per if any(_okr_ok(x) for x in mine)]

    def cell(xs):
        st = okr_stat(xs, S)
        if not st:
            return ''
        if len(xs) <= 3:
            return f"{_pct(st['score'])} {'・'.join(to_fixed1(x['v'] / 60) for x in xs)}分"
        return f"{_pct(st['score'])} n={len(xs)}"
    matrix = {}
    for m in sorted(cnt, key=lambda k: (-cnt[k], k)):
        mine = [x for x in ok if x['s'] == m]
        matrix[f'{m}（{S[m]}分）'] = [cell(mine)] + [cell([x for x in mine if n in x['ns']]) for n in mn]
    bl = sorted(big, key=lambda x: (_okr_score(x, S), x['d'], x['hm']))[:30]
    over = [[f"{int(x['d'][5:7])}/{int(x['d'][8:10])}", x['hm'], '・'.join(x['ns']), x['s'], f"{S[x['s']]}分",
             f"{to_fixed1(x['v'] / 60)}分", _pct(_okr_score(x, S))] for x in bl]
    chart = []
    for w in weeks:
        st = okr_stat([x for x in allr if _wk(x['d']) == w], S)
        if st and st['n'] >= 3:
            chart.append([w, _pct(st['score'])])
    return dict(tiles=tiles, nurse=nurse, matrix=matrix, over=over, chart=chart)
