"""API の生データ → 看護師ダッシュボードの `const EMBED = {T, P, S, files}` を組み立てる。

EMBED は集計値ではなく、ページの Excel 読み込み（施術・購入・満足度調査の3ファイル）と同じ形の「行」で、
集計はページの JS（compute / build）がする。だからここでは Excel エクスポートの行を API から作り直すだけ。
2026-10-12 に公開版（10/1〜10/10 のエクスポート）と行単位で突き合わせて決めた（README の照合表）。

T（施術 ≒ 施術タスク統計 get-procedure-task-statistics）
    グループ行 ' -> 施術者 -> YYYY.MM.DD -> 患者 -> 施術名 -> 担当カウンセラー' の下に
    明細行 [None, 商品カテゴリ, 商品名, 担当者, 担当カウンセラー]。
    - 施術者 = doctorNames を ',' でつなぐ（空なら「データなし」）。日付 = 完了日時（JST）。
    - 施術名 = procedureName（無ければ ''）、商品名 = productTitle（ドクター診察など商品のない行は None
      → ページで除外）、商品カテゴリ = productCategoryNames を ','、担当者 = assigneeNames を ','、
      担当カウンセラー = counselorNames を ','（明細では空なら None、グループでは「データなし」）。
    - 明細の8列目 = 単品（その来院の施術が1つだけ）なら 1、9列目 = 完了時刻 'HH:MM'（OKR のタブ）。
    - 明細の7列目 = 標準時間のメニュー名（std_menu。対応が無ければ None）。標準の分は EMBED.std。
    - 明細の6列目 = 施術時間の目安（秒、整数。Excel 版には無い列でページは「–」）。KOS に施術の開始時刻は無いので、
      開始 = 施術者割当（doctorAssignedDateTimeUtc）と同じ来院（scheduleId）の前の施術の完了の遅いほう、
      終了 = 完了（completedDateTimeUtc）。0秒以下・120分超（入力の遅れ・押し忘れ）は None。2026-11-17 オーナー依頼。
    - Excel 版は「施術名 → 施術者 → …」の並びのファイルもあった（ページはどちらも読める）。ここでは
      施術者を先頭にする並びで出す。
P（購入 ≒ 購入項目統計 get-purchase-item-statistics、グループ行を除いた明細）
    [発生日時 'YYYY.MM.DD HH:MM:SS', 患者, 施術外品目名, 施術外品目カテゴリ名, 患者分類, 会計状態]
    - 施術外品目 = etceteraProductName / etceteraProductCategoryName（ETCETRA_PRODUCT の行だけ。指名料は
      カテゴリ「指名料」、品目「看護師_○○」）。患者分類 = visitorCategoryNames を ','（取得時点の分類）。
    - 会計状態: ACCEPTED 承認済み / REFUNDED 返金済み / PARTIALLY_REFUNDED 一部返金済み。
S（満足度調査 ≒ 満足度調査アンケート結果「設問回答」シート。提出日で期間を切る）
    [予約日時 'YYYY-MM-DD HH:MM:SS', 患者, 評価対象タイプ, 評価対象, 設問タイプ, 設問タイトル, 集計用スコア, 回答値, 回答ID]
    - 評価対象タイプ: coordinator 受付 / counselor カウンセラー / consultationDoctor 診察医師 /
      procedureTaskDoctor 施術者 / hospital クリニック。評価対象 = その name（受付・クリニックは None）。
    - 数値入力式: スコア = 数値、回答値 = 数値の文字列。記述式: スコア None、回答値 = 文字列（未回答は None）。

患者 = 'P' + md5(visitorId) の先頭8桁（Excel 版は患者名のハッシュ。ページでは同じ日の施術と購入を結ぶ
キーにしか使わないので、名前を取らずに visitorId から作る）。
"""
import csv
import datetime as dt
import hashlib
import os
import re

JST = dt.timezone(dt.timedelta(hours=9))
S_TYPE = {'coordinator': '受付', 'counselor': 'カウンセラー', 'consultationDoctor': '診察医師',
          'procedureTaskDoctor': '施術者', 'hospital': 'クリニック'}
STATUS = {'ACCEPTED': '承認済み', 'REFUNDED': '返金済み', 'PARTIALLY_REFUNDED': '一部返金済み'}


def jdt(s):
    return dt.datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(JST)


def pt(visitor_id):
    return 'P' + hashlib.md5((visitor_id or '').encode()).hexdigest()[:8]


def join(xs):
    xs = [x for x in xs or [] if x]
    return ','.join(xs) or None


def in_range(t, d0, d1):
    return d0 <= t.date() <= d1


# 標準時間（2026-11-30、オーナー提供の「施術目安時間」）。メニュー名 → 分。EMBED.std に入れ、ページが「標準時間の定着」を出す。
STD_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', 'data', 'nurse_standard_times.csv')
STD = {r['メニュー名']: int(r['施術目安時間(分)']) for r in csv.DictReader(open(STD_CSV, encoding='utf-8'))}
# KOS の施術名（title、空白を除いたもの）→ 標準時間のメニュー名。std_menu() の規則で決まらないものをここで決める（人の判断）。
STD_ALIAS = {}


def std_menu(title):
    """KOS の施術タスク名 → 標準時間のメニュー名（Python 3.11 でも動く書き方にすること：日次ジョブは 3.11）（対応が無ければ None）。追加ショット・追加kJ は対象外。"""
    t = re.sub(r'[\s　]', '', title or '')
    name = STD_ALIAS.get(t) or _std_rule(t)
    return name if name in STD else None


def _std_rule(t):
    def m(p):
        return re.search(p, t, re.I)
    if m(r'追加'):
        return None
    if m(r'^ハイフ(フェイス)?\d+shot'):
        return 'タイタン ' + m(r'(\d+)shot')[1] + 'shot'
    if m(r'^ハイフボディ\d+shot'):
        return 'タイタン ボディ ' + m(r'(\d+)shot')[1] + 'shot'
    if m(r'^ザーフフェイス/?\d+shot'):
        return 'ザーフフェイス ' + m(r'(\d+)shot')[1] + 'shot'
    if m(r'^アイデンシティ'):
        return 'アイデンシティ'
    if m(r'^デンシティ.*?\d+shot'):
        n = m(r'(\d+)shot')[1]
        return 'デンシティ900ショット' if n == '900' else f'デンシティ {n}shot'
    if m(r'^インモードVリフト'):
        return 'インモード Vリフト(FX+Forma)'
    if m(r'^インモードForma'):
        return 'インモード Forma'
    if m(r'^インモードFX'):
        return 'インモード FX'
    x = m(r'^(フェイス|ボディ)オンダリフト(\d+)kJ')
    if x:
        return f'{x[1]}オンダリフト {x[2]}KJ'
    if m(r'^LDMTriple(6|12|24)分'):
        return f"LDM triple {m(r'(6|12|24)分')[1]}min"
    for k in ('アクアピール', 'ララドクター', 'マッサージピール', 'ブラックピール', 'キュアジェット', 'ピココンビ'):
        if t.startswith(k):
            return k
    if m(r'^ポテンツァ\(S\)'):
        return 'ポテンツァ(S)'
    if m(r'^ポテンツァ\(CP\)'):
        return 'ポテンツァ(CP)'
    if m(r'^ポテンツァ\(ア[クグ]ネ'):
        return 'ポテンツァ(アグネス)'
    if m(r'^(PTTGold|GoldPTT)'):
        return 'PTT Gold'
    if m(r'ピコフラ$'):
        return 'ピコフラ'
    exact = {'ピコトーニングフェイス': 'ピコトーニング', 'ピコ+ジェネシス': 'ピコ+ジェネシス', '赤み': '赤み', 'ジェネシス': 'ジェネシス',
             '脱医療毛VIO': '脱医療毛 VIO', '医療脱毛VIO': '脱医療毛 VIO', '医療脱毛全身': '医療脱毛 全身',
             '点滴高濃度ビタミンC': '点滴 高濃度ビタミンC', '点滴二日酔い': '点滴 二日酔い'}
    if t in exact:
        return exact[t]
    for k in ('全顔', '脇', '背中', '上腕', '上腕+前腕(手の甲と指込み)', '前腕(手の甲と指込み)', '下腿(足の甲と指込み)', '足の甲と指',
              'その他(Sパーツ)', 'その他(Mパーツ)'):
        if t == '医療脱毛' + k:
            return '医療脱毛 ' + k
    if t.startswith('点滴'):
        return 'その他点滴'
    if t.startswith('注射'):
        return '注射'
    return None


DUR_MAX = 120 * 60   # 施術時間の目安の上限（秒）。これを超える・0以下は入力の遅れとみなして外す


def durations(raw):
    """procedureTaskId → 施術時間の目安（秒）または None。"""
    done = {}
    for r in raw:
        done.setdefault(r.get('scheduleId'), []).append(jdt(r['completedDateTimeUtc']))
    out = {}
    for r in raw:
        if not r.get('doctorAssignedDateTimeUtc'):
            out[r['procedureTaskId']] = None
            continue
        end = jdt(r['completedDateTimeUtc'])
        start = max([jdt(r['doctorAssignedDateTimeUtc'])] + [c for c in done[r.get('scheduleId')] if c < end])
        sec = round((end - start).total_seconds())
        out[r['procedureTaskId']] = sec if 0 < sec <= DUR_MAX else None
    return out


def t_rows(raw, d0, d1):
    """施術タスク → T（グループ行＋明細行）。"""
    recs = []
    dur = durations(raw)
    nprod = {}   # 来院（scheduleId）ごとの施術（商品のあるタスク）の数。1つだけ＝単品（OKR）
    for r in raw:
        if r.get('productTitle'):
            nprod[r.get('scheduleId')] = nprod.get(r.get('scheduleId'), 0) + 1
    for r in raw:
        t = jdt(r['completedDateTimeUtc'])
        if not in_range(t, d0, d1):
            continue
        perf = join(r.get('doctorNames')) or 'データなし'
        recs.append((perf, t.strftime('%Y.%m.%d'), pt(r.get('visitorId')), r.get('procedureName') or '',
                     join(r.get('counselorNames')) or 'データなし', t,
                     [None, join(r.get('productCategoryNames')), r.get('productTitle') or None,
                      join(r.get('assigneeNames')), join(r.get('counselorNames')),
                      dur.get(r['procedureTaskId']) if r.get('productTitle') else None,
                      std_menu(r.get('title')) if r.get('productTitle') else None,
                      (1 if nprod.get(r.get('scheduleId')) == 1 else 0) if r.get('productTitle') else None,
                      t.strftime('%H:%M') if r.get('productTitle') else None]))
    recs.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4], x[5]))
    out, last = [], ()
    for perf, day, p, proc, couns, _, leaf in recs:
        path = (perf, day, p + ' ', proc, couns)
        for i in range(5):
            if last[:i + 1] != path[:i + 1]:
                out.append([' -> ' + ' -> '.join(path[:i + 1]), None, None, None, None])
        last = path
        out.append(leaf)
    return out


def p_rows(raw, d0, d1):
    out = []
    for r in sorted(raw, key=lambda r: r['createdDateTimeUtc']):
        t = jdt(r['createdDateTimeUtc'])
        if not in_range(t, d0, d1):
            continue
        etc = r.get('purchaseItemType') == 'ETCETRA_PRODUCT'
        out.append([t.strftime('%Y.%m.%d %H:%M:%S'), pt(r.get('visitorId')),
                    (r.get('etceteraProductName') or None) if etc else None,
                    (r.get('etceteraProductCategoryName') or None) if etc else None,
                    join(r.get('visitorCategoryNames')),
                    STATUS.get(r.get('purchaseStatus'), r.get('purchaseStatus'))])
    return out


def _num(v):
    return str(int(v)) if float(v).is_integer() else str(v)


def s_rows(raw, d0, d1):
    out = []
    for a in sorted(raw, key=lambda a: a['submittedDateTimeUtc'], reverse=True):
        if not in_range(jdt(a['submittedDateTimeUtc']), d0, d1):
            continue
        res = jdt(a['reservationDateTimeUtc']['startDateTimeUtc']).strftime('%Y-%m-%d %H:%M:%S')
        p = pt((a.get('submittedVisitor') or {}).get('visitorId'))
        for q in sorted(a['surveyQuestionAnswers'], key=lambda q: q.get('order', 0)):
            et = q.get('evaluationTarget') or {}
            kind = next(iter(et), None)
            target = (et.get(kind) or {}).get('name') if kind else None
            ans = q.get('submittedAnswer') or {}
            if 'number' in q:
                v = (ans.get('number') or {}).get('value')
                score, val, qt = (float(v), _num(v), '数値入力式') if v is not None else (None, None, '数値入力式')
            else:
                score, val, qt = None, (ans.get('text') or {}).get('value'), '記述式'
                if val == 'None':      # Excel エクスポートでは空欄になる（「なし」の意味の回答）
                    val = None
            out.append([res, p, S_TYPE.get(kind, kind), target or None, qt, q['title'], score, val, a['id']])
    return out


def build(procedure, purchase, survey, d0, d1, note=None):
    """d0..d1（JST、両端含む）の EMBED。files はページでは使われない（出典のメモ）。"""
    return {'T': t_rows(procedure, d0, d1), 'P': p_rows(purchase, d0, d1), 'S': s_rows(survey, d0, d1),
            'std': dict(STD),
            'files': [note or f'KOS OpenAPI {d0.isoformat()}〜{d1.isoformat()}（施術タスク・購入項目・満足度調査）']}
