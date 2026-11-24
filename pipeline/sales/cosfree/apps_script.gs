/**
 * 南先生 コスフリ（0円）施術一覧 — 毎日の自動更新（Google Apps Script）
 *
 * スプレッドシートの「拡張機能 > Apps Script」に貼り付けて使う。手順は README.md。
 * KOS 本番 OpenAPI から開院日以降の施術タスク・購入品目・予約を取り直し、
 * 次のタブのデータ行（2行目以降）を書き換える。ほかのタブ（ダッシュボード・傾向まとめ）は
 * 計算式なので自動で更新される。
 *   0円施術一覧（A〜L列。M列「施術の種類」は計算式のまま触らない）
 *   会計記録なし / 来院一覧 / インフルエンサー確認用
 *
 * API キーはスクリプト プロパティ EHR_API_KEY に入れる（コードやシートには書かない）。
 * このファイルには患者データを含めない（公開リポジトリ）。
 */

const CFG = {
  BASE: 'https://open-api.kos-solution.com',
  OPEN_DATE: '2026-03-20',            // 開院日（JST）。ここから前日までを取る
  DOCTOR: '南星炫',                    // 施術者（doctorNames）にこの名前を含む施術タスクが対象
  PROC_EXCLUDE: /診察|麻酔|指名/,       // 施術ではないタスク
  // インフルエンサー向けメニュー（①〜⑦）。会計メニュー名がこれに当たる0円は一覧から外す
  INFLUENCER_MENU: /減痛リジュラン ?2\.7cc ?\+ダーマシャイン|ピコ\+ジェネシス|オンダプロ|LDM.*(TETRA|Tetra).*20 ?min|しわボトックス.*3部位|ララドクター|Vリフト/,
  MEMO_WORDS: ['コスフリ', 'モニター', '無料', 'サービス', '0円', '特典', 'お詫び', '研修', '練習'],
  STAFF: 'NaA+HPMS',
  INFLUENCER: 'インフルエンサー',
  HOUR: 6,                            // 毎日この時台（JST）に実行
  PAGE: 200,                          // 1回の取得件数（1000 だと HTTP 500 になったことがある）
  TIME_LIMIT_MS: 300 * 1000,          // 実行時間の上限（Apps Script は6分）に余裕を持たせる
};

const KINDS = {
  procedure: ['/statistics/open/v1/queries/get-procedure-task-statistics', 'completedDateTimeUtcFrom', 'completedDateTimeUtcTo'],
  purchase: ['/statistics/open/v1/queries/get-purchase-item-statistics', 'createdDateTimeUtcFrom', 'createdDateTimeUtcTo'],
  schedule: ['/statistics/open/v1/queries/get-schedule-statistics', 'reservationStartDateTimeUtcFrom', 'reservationStartDateTimeUtcTo'],
};

const TZ = 'Asia/Tokyo';

/** 最初に1回だけ実行：毎朝の自動実行を登録する（同じ登録は作り直す）。 */
function setup() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'updateDaily')
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('updateDaily').timeBased().everyDays(1).atHour(CFG.HOUR).inTimezone(TZ).create();
  Logger.log('毎日 ' + CFG.HOUR + ' 時台に updateDaily を実行するよう登録しました');
}

/** 毎朝の更新。手動で実行してもよい。 */
function updateDaily() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const started = Date.now();
  const now = Utilities.formatDate(new Date(), TZ, 'yyyy-MM-dd HH:mm');
  const yesterday = Utilities.formatDate(new Date(Date.now() - 864e5), TZ, 'yyyy-MM-dd');
  try {
    const raw = fetchAll_(started);
    const out = build_(raw);
    write_(ss, out);
    status_(ss, `最終更新：${now}（自動）。${yesterday} までのデータ。0円の施術 ${out.zero.length} 件`);
    Logger.log(`done: zero=${out.zero.length} none=${out.none.length} visits=${out.visits.length} ` +
               `influencer=${out.inf.length} in ${Math.round((Date.now() - started) / 1000)}s`);
  } catch (e) {
    status_(ss, `最終更新に失敗：${now}。${e.message}（前回のデータのままです）`);
    throw e; // 失敗をトリガーの通知メールで知らせる
  }
}

// ---------------------------------------------------------------- KOS から取得 ----

function token_() {
  const key = PropertiesService.getScriptProperties().getProperty('EHR_API_KEY');
  if (!key) throw new Error('スクリプト プロパティ EHR_API_KEY が設定されていません');
  const r = UrlFetchApp.fetch(CFG.BASE + '/open/authorization/commands/exchange-token', {
    method: 'post', contentType: 'application/json', payload: JSON.stringify({ key: key }), muteHttpExceptions: true,
  });
  if (r.getResponseCode() !== 200) throw new Error('KOS のトークン取得に失敗（HTTP ' + r.getResponseCode() + '）');
  return JSON.parse(r.getContentText()).token;
}

/** JST の日付 'yyyy-MM-dd' の 0:00 を API の UTC 文字列に（JST D = (D-1)T15:00Z）。 */
function jstMidnightUtc_(ymd) {
  const [y, m, d] = ymd.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d) - 9 * 3600e3).toISOString().replace(/\.\d{3}Z$/, 'Z');
}

function addMonth_(ymd) {
  const [y, m] = ymd.split('-').map(Number);
  return m === 12 ? `${y + 1}-01-01` : `${y}-${String(m + 1).padStart(2, '0')}-01`;
}

/** 開院日から今日 0:00（JST）まで＝前日分まで、月ごとに区切った範囲。 */
function monthRanges_() {
  const end = Utilities.formatDate(new Date(), TZ, 'yyyy-MM-dd');
  const out = [];
  let s = CFG.OPEN_DATE;
  while (s < end) {
    let e = addMonth_(s.slice(0, 7) + '-01');
    if (e > end) e = end;
    out.push([s, e]);
    s = e;
  }
  return out;
}

/** 種類 × 月 の取得を並行して進める（1回の往復で全部の「次のページ」をまとめて取る）。 */
function fetchAll_(started) {
  let token = token_();
  const streams = [];
  Object.keys(KINDS).forEach(kind => {
    const [path, f, t] = KINDS[kind];
    monthRanges_().forEach(([s, e]) => {
      const body = {};
      body[f] = jstMidnightUtc_(s);
      body[t] = jstMidnightUtc_(e);
      streams.push({ kind: kind, path: path, body: body, cursor: null, done: false, tries: 0, rows: [] });
    });
  });
  while (streams.some(x => !x.done)) {
    if (Date.now() - started > CFG.TIME_LIMIT_MS) throw new Error('KOS からの取得に時間がかかりすぎたため中止しました');
    const act = streams.filter(x => !x.done);
    const reqs = act.map(x => {
      const b = Object.assign({ limit: CFG.PAGE }, x.body);
      if (x.cursor) b.cursor = x.cursor;
      return { url: CFG.BASE + x.path, method: 'post', contentType: 'application/json',
               headers: { Authorization: token }, payload: JSON.stringify(b), muteHttpExceptions: true };
    });
    const res = UrlFetchApp.fetchAll(reqs);
    let retry = false, reauth = false;
    res.forEach((r, i) => {
      const x = act[i], code = r.getResponseCode();
      if (code === 200) {
        const j = JSON.parse(r.getContentText());
        (j.data || []).forEach(row => x.rows.push(slim_(x.kind, row)));
        x.cursor = j.nextCursor || null;
        x.done = !x.cursor;
        x.tries = 0;
      } else if (code === 401) {
        reauth = true;
      } else if ((code >= 500 || code === 429) && x.tries < 4) {
        x.tries += 1;
        retry = true;
      } else {
        throw new Error(`KOS の ${x.kind} 取得に失敗（HTTP ${code}）`);
      }
    });
    if (reauth) token = token_();
    if (retry) Utilities.sleep(3000);
  }
  const raw = { procedure: [], purchase: [], schedule: [] };
  streams.forEach(x => { raw[x.kind] = raw[x.kind].concat(x.rows); });
  return raw;
}

/** 使う項目だけを残す（メモリ節約。予約メモは決まった言葉の有無だけにする）。 */
function slim_(kind, r) {
  if (kind === 'procedure') {
    return { done: r.completedDateTimeUtc, doctors: r.doctorNames || [], title: r.title || '', vid: r.visitorId,
             sid: r.scheduleId, cats: r.visitorCategoryNames || [], first: !!r.isFirstProcedureSchedule,
             chart: r.visitorChartNumber == null ? '' : String(r.visitorChartNumber) };
  }
  if (kind === 'purchase') {
    return { created: r.createdDateTimeUtc, status: r.purchaseStatus, type: r.purchaseItemType, vid: r.visitorId,
             total: money_(r.cost && r.cost.totalAmount), base: money_(r.basePriceAmountV2), opt: r.productOptionTitle || '',
             names: (r.procedureConfigurations || []).map(c => (c.medicalService || {}).name).filter(Boolean) };
  }
  const memo = (r.reservationMemo || '') + (r.visitorMemo || '');
  return { sid: r.scheduleId, words: CFG.MEMO_WORDS.filter(w => memo.indexOf(w) >= 0).join('、') };
}

function money_(m) {
  return (m && m.value) || 0;
}

function jstDay_(utc) {
  return Utilities.formatDate(new Date(utc), TZ, 'yyyy-MM-dd');
}

// ---------------------------------------------------------------- 集計 ----

function build_(raw) {
  // 購入品目: その日の会計合計・期間内の会計合計（返金済み・プリペイドカード購入は除く）と、施術メニューごとの会計
  const dayTotal = {}, periodTotal = {}, byVisitor = {};
  raw.purchase.forEach(p => {
    if (p.status === 'REFUNDED') return;
    const d = jstDay_(p.created);
    if (p.type !== 'PREPAID_CARD_PRODUCT') {
      dayTotal[p.vid + '|' + d] = (dayTotal[p.vid + '|' + d] || 0) + p.total;
      periodTotal[p.vid] = (periodTotal[p.vid] || 0) + p.total;
    }
    if (p.type !== 'PRODUCT_OPTION') return;
    p.names.forEach(n => (byVisitor[p.vid] = byVisitor[p.vid] || []).push({ day: d, name: n, total: p.total, opt: p.opt, base: p.base }));
  });
  const memo = {};
  raw.schedule.forEach(s => { memo[s.sid] = s.words; });

  // 南先生の施術タスクを1件ずつ分類: 0円 / 有料 / 過去に購入（コース等）/ 購入記録なし
  const tasks = raw.procedure
    .filter(r => r.done && r.doctors.indexOf(CFG.DOCTOR) >= 0 && !CFG.PROC_EXCLUDE.test(r.title))
    .map(r => {
      const d = jstDay_(r.done);
      const cand = (byVisitor[r.vid] || []).filter(x => r.title.indexOf(x.name) === 0 || x.name.indexOf(r.title) === 0);
      const same = cand.filter(x => x.day === d);
      let k;
      if (same.length) k = same.every(x => x.total === 0) ? 'zero' : 'paid';
      else k = cand.some(x => x.day < d) ? 'course' : 'none';
      return Object.assign({}, r, { day: d, k: k, same: same });
    });
  const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
  tasks.sort((a, b) => cmp(a.day, b.day) || cmp(a.sid, b.sid) || cmp(a.title, b.title));

  // 患者ID（P番号）: 施術日の早い順に付ける
  const pid = {};
  tasks.forEach(t => { if (!pid[t.vid]) pid[t.vid] = 'P' + String(Object.keys(pid).length + 1).padStart(4, '0'); });
  const cat = c => (c.indexOf(CFG.STAFF) >= 0 ? 'スタッフ' : c.indexOf(CFG.INFLUENCER) >= 0 ? 'インフルエンサー' : '一般');
  const fv = t => (t.first ? '初診' : '再診');

  const zeroTasks = tasks.filter(t => t.k === 'zero' && !CFG.INFLUENCER_MENU.test(t.same[0].opt));
  const zeroVisit = {};
  zeroTasks.forEach(t => { zeroVisit[t.vid + '|' + t.day + '|' + t.sid] = true; });

  const zero = zeroTasks.map((t, i) => [
    t.day, pid[t.vid], fv(t), cat(t.cats), t.title, t.same[0].opt, t.same[0].base, 0,
    dayTotal[t.vid + '|' + t.day] || 0, `=IF(I${i + 2}=0,"はい","いいえ")`, periodTotal[t.vid] || 0, memo[t.sid] || '']);
  const none = tasks.filter(t => t.k === 'none').map(t => [t.day, pid[t.vid], fv(t), cat(t.cats), t.title, memo[t.sid] || '']);

  const seen = {}, visits = [];
  tasks.forEach(t => {
    const key = t.vid + '|' + t.day + '|' + t.sid;
    if (seen[key] || cat(t.cats) === 'スタッフ') return;
    seen[key] = true;
    visits.push([t.day, pid[t.vid], zeroVisit[key] ? 'あり' : 'なし', dayTotal[t.vid + '|' + t.day] || 0, fv(t),
                 t.cats.some(c => c.indexOf('医師指名') >= 0) ? 'あり' : 'なし', t.cats.indexOf(CFG.INFLUENCER) >= 0 ? 'はい' : 'いいえ']);
  });
  const inf = zeroTasks.filter(t => cat(t.cats) === 'インフルエンサー').map(t => [
    t.day, pid[t.vid], t.chart, t.title, t.same[0].opt, t.same[0].base, dayTotal[t.vid + '|' + t.day] || 0]);
  return { zero: zero, none: none, visits: visits, inf: inf };
}

// ---------------------------------------------------------------- 書き込み ----

function write_(ss, out) {
  table_(ss, '0円施術一覧', out.zero, 12);
  table_(ss, '会計記録なし', out.none, 6);
  table_(ss, '来院一覧', out.visits, 7);
  table_(ss, 'インフルエンサー確認用', out.inf, 7, [3]);
  const yesterday = Utilities.formatDate(new Date(Date.now() - 864e5), TZ, 'yyyy/M/d');
  const t = ss.getSheetByName('傾向まとめ');
  if (t) t.getRange('A2').setValue(`南星炫先生の施術がある来院（開院の2026/3/20〜${yesterday}、スタッフ除く）。来院一覧タブを集計。`);
  const ds = ss.getSheetByName('Data Sources');
  if (ds) {
    const run = Utilities.formatDate(new Date(), TZ, 'yyyy-MM-dd HH:mm') + '（JST、自動更新）';
    ds.getRange('G2:G4').setValues([[run], [run], [run]]);
    ds.getRange('I2:I4').setValues([[out.zero.length], [out.none.length], [out.visits.length]]);
    ds.getRange('A2:A4').setValues([[`'0円施術一覧'!A1:L${out.zero.length + 1}`], [`'会計記録なし'!A1:F${out.none.length + 1}`],
                                    [`'来院一覧'!A1:G${out.visits.length + 1}`]]);
  }
}

/** タブの2行目以降（左から NCOL 列）を ROWS で置き換える。日付列と TEXT_COLS は文字として書く。 */
function table_(ss, name, rows, ncol, textCols) {
  const sh = ss.getSheetByName(name);
  if (!sh) throw new Error('タブ「' + name + '」が見つかりません');
  const last = sh.getLastRow();
  if (last > 1) sh.getRange(2, 1, last - 1, ncol).clearContent();
  if (!rows.length) return;
  const need = rows.length + 1;
  if (sh.getMaxRows() < need) sh.insertRowsAfter(sh.getMaxRows(), need - sh.getMaxRows());
  [1].concat(textCols || []).forEach(c => sh.getRange(2, c, rows.length, 1).setNumberFormat('@'));
  sh.getRange(2, 1, rows.length, ncol).setValues(rows);
}

function status_(ss, text) {
  const d = ss.getSheetByName('ダッシュボード');
  if (d) d.getRange('A3').setValue(text);
}
