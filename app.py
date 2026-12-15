from urllib.parse import quote
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from accounting_core import (
    init_db, add_journal_entry, get_general_ledger, generate_aoiro_summary,
    run_double_backup, list_accounts, add_fixed_asset, depreciation_report,
    revise_journal_entry, delete_journal_entry, get_journal_history,
)
from report_exporter import (
    get_fixed_assets_report, get_all_ledgers, generate_report_csv,
)

app = FastAPI(title="自作青色申告PWA")


@app.on_event("startup")
def startup():
    init_db()


class JournalLineIn(BaseModel):
    account_code: int
    debit: int = 0
    credit: int = 0
    note: str = ""


class JournalEntryIn(BaseModel):
    entry_date: str
    voucher_no: str = ""
    description: str
    lines: list[JournalLineIn]
    is_opening: bool = False
    is_closing: bool = False


@app.post("/api/journals")
def create_journal(entry: JournalEntryIn):
    try:
        entry_id = add_journal_entry(
            entry.entry_date,
            entry.description,
            [l.model_dump() for l in entry.lines],
            entry.is_opening,
            entry.is_closing,
            entry.voucher_no,
        )
        run_double_backup()  # 保存と同時にローカル＋Google Driveへ自動バックアップ
        return {"status": "ok", "entry_id": entry_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/journals/{entry_id}/revise")
def revise_journal(entry_id: int, entry: JournalEntryIn):
    """訂正仕訳の登録（旧仕訳は REVISED として履歴保持）"""
    try:
        new_id = revise_journal_entry(
            entry_id, entry.entry_date, entry.voucher_no, entry.description,
            [l.model_dump() for l in entry.lines],
        )
        run_double_backup()
        return {"status": "ok", "new_entry_id": new_id, "revised_entry_id": entry_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/journals/{entry_id}/delete")
def delete_journal(entry_id: int):
    """仕訳の論理削除（status='DELETED' として履歴保持）"""
    try:
        delete_journal_entry(entry_id)
        run_double_backup()
        return {"status": "ok", "deleted_entry_id": entry_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/journals/{entry_id}/history")
def journal_history(entry_id: int):
    return get_journal_history(entry_id)


class FixedAssetIn(BaseModel):
    name: str
    asset_account_code: int
    acquisition_date: str
    service_start_date: str
    acquisition_cost: int
    useful_life: int
    method: str
    business_use_ratio: float = 1.0


@app.get("/api/accounts")
def read_accounts():
    return list_accounts()


@app.post("/api/assets")
def create_asset(asset: FixedAssetIn):
    try:
        from depreciation import validate_small_business_assets
        from accounting_core import get_connection
        with get_connection() as conn:
            existing = [dict(r) for r in conn.execute("SELECT * FROM fixed_assets").fetchall()]
        existing.append({
            "name": asset.name, "method": asset.method,
            "acquisition_date": asset.acquisition_date,
            "service_start_date": asset.service_start_date,
            "acquisition_cost": asset.acquisition_cost,
        })
        from datetime import date as _date
        validate_small_business_assets(existing, _date.fromisoformat(asset.service_start_date).year)
        asset_id = add_fixed_asset(
            asset.name, asset.asset_account_code, asset.acquisition_date,
            asset.service_start_date, asset.acquisition_cost, asset.useful_life,
            asset.method, asset.business_use_ratio,
        )
        run_double_backup()
        return {"status": "ok", "asset_id": asset_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/depreciation/{year}")
def read_depreciation(year: int):
    return depreciation_report(year)


@app.get("/api/ledger/{year}/{account_code}")
def read_ledger(year: int, account_code: int):
    return get_general_ledger(account_code, year)


@app.get("/api/summary/{year}")
def read_summary(year: int):
    return generate_aoiro_summary(year)


@app.get("/api/export/{year}/{report_type}.csv")
def download_csv(year: int, report_type: str):
    try:
        filename, csv_bytes = generate_report_csv(year, report_type)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    encoded_name = quote(filename)
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"}
    )


@app.get("/reports/{year}", response_class=HTMLResponse)
def view_reports(year: int):
    summary = generate_aoiro_summary(year)
    assets = get_fixed_assets_report(year)
    ledgers = get_all_ledgers(year)

    pl_html = "".join(
        f"<tr><td>{r['line_name']}</td><td class='num'>{(r['amount'] or 0):,} 円</td></tr>"
        for r in summary["page1_pl"]
    )
    pl_html += f"<tr class='total'><td>青色申告特別控除前の所得金額</td><td class='num'>{summary['net_income_before_deduction']:,} 円</td></tr>"

    monthly_html = "".join(
        f"<tr><td>{r['month']}月</td><td class='num'>{(r['sales'] or 0):,}</td><td class='num'>{(r['purchases'] or 0):,}</td></tr>"
        for r in summary["page2_monthly"]
    )

    bs_html = "".join(
        f"<tr><td>{r['line_name']}</td><td class='num'>{(r['opening_balance'] or 0):,} 円</td><td class='num'>{(r['ending_balance'] or 0):,} 円</td></tr>"
        for r in summary["page4_bs"]
    )

    dep_html = "".join(
        f"<tr><td>{a['name']}</td><td>{a['acquisition_date']}</td><td class='num'>{a['acquisition_cost']:,}</td>"
        f"<td>{a['method']} ({a['useful_life']}年 / {a['rate']})</td><td class='num'>{a['months']}ヶ月</td>"
        f"<td class='num'>{a['ordinary_depreciation']:,}</td><td class='num'>{a['business_use_ratio_pct']}%</td>"
        f"<td class='num'><b>{a['deductible_expense']:,}</b></td><td class='num'>{a['ending_book_value']:,}</td>"
        f"<td>{a['remarks']}</td></tr>"
        for a in assets
    )

    ver = summary.get("bs_verification", {})
    ver_html = (
        f"<p style='color:{'#047857' if ver.get('is_balanced') else '#b91c1c'};font-weight:bold'>"
        f"検算: {'一致しています' if ver.get('is_balanced') else '不一致があります'}"
        f"（資産側 {ver.get('left_total', 0):,}円 ／ 負債・資本側 {ver.get('right_total', 0):,}円 ／ 差額 {ver.get('diff', 0):,}円）</p>"
    )

    ledger_sections = ""
    for acc_name, rows in ledgers.items():
        tr_list = "".join(
            f"<tr><td>{r['entry_date']}</td><td>{r['voucher_no'] or '-'}</td><td>{r['description']}</td><td>{r.get('note') or ''}</td>"
            f"<td class='num'>{r['debit']:,}</td><td class='num'>{r['credit']:,}</td><td class='num'>{r['balance']:,}</td></tr>"
            for r in rows
        )
        ledger_sections += f"""
        <h3>{acc_name}</h3>
        <table>
          <thead><tr><th>日付</th><th>証憑No.</th><th>摘要</th><th>備考</th><th>借方</th><th>貸方</th><th>残高</th></tr></thead>
          <tbody>{tr_list}</tbody>
        </table>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="ja">
    <head>
      <meta charset="UTF-8">
      <title>{year}年分 青色申告決算書・総勘定元帳</title>
      <style>
        body {{ font-family: sans-serif; margin: 20px; color: #222; }}
        .toolbar {{ background: #f1f5f9; padding: 12px; border-radius: 6px; margin-bottom: 24px; display: flex; gap: 10px; flex-wrap: wrap; }}
        .btn {{ padding: 8px 14px; background: #1e3a8a; color: #fff; text-decoration: none; border-radius: 4px; font-size: 14px; border: none; cursor: pointer; }}
        .btn-print {{ background: #0f766e; }}
        table {{ width: 100%; border-collapse: collapse; margin-bottom: 28px; font-size: 13px; }}
        th, td {{ border: 1px solid #cbd5e1; padding: 6px 10px; }}
        th {{ background: #e2e8f0; text-align: left; }}
        .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
        .total {{ background: #fef9c3; font-weight: bold; }}
        .page-break {{ page-break-before: always; }}
        @media print {{
          .toolbar {{ display: none; }}
          body {{ margin: 0; }}
        }}
      </style>
    </head>
    <body>
      <div class="toolbar">
        <a class="btn" href="/" style="background:#475569">← 入力画面に戻る</a>
        <button class="btn btn-print" onclick="window.print()">🖨️ 印刷 / PDFとして一括保存</button>
        <a class="btn" href="/api/export/{year}/pl.csv">📥 損益計算書 CSV</a>
        <a class="btn" href="/api/export/{year}/bs.csv">📥 貸借対照表 CSV</a>
        <a class="btn" href="/api/export/{year}/depreciation.csv">📥 減価償却計算書 CSV</a>
        <a class="btn" href="/api/export/{year}/ledger.csv">📥 総勘定元帳 CSV</a>
        <a class="btn" href="/api/export/{year}/audit.csv">📥 仕訳履歴（監査ログ） CSV</a>
      </div>

      <h1>{year}年分 青色申告決算書・帳票出力</h1>

      <h2>1. 損益計算書（決算書 1ページ目）</h2>
      <table>
        <thead><tr><th>項目名</th><th class="num">金額</th></tr></thead>
        <tbody>{pl_html}</tbody>
      </table>

      <h3>2ページ目：月別売上・仕入</h3>
      <table>
        <thead><tr><th>月</th><th class="num">売上</th><th class="num">仕入</th></tr></thead>
        <tbody>{monthly_html}</tbody>
      </table>

      <h2 class="page-break">2. 減価償却費の計算書（決算書 3ページ目）</h2>
      <table>
        <thead>
          <tr><th>資産名称</th><th>取得日</th><th class="num">取得価額</th><th>償却方法/年数/率</th>
          <th class="num">月数</th><th class="num">普通償却費</th><th class="num">事業割合</th>
          <th class="num">必要経費算入額</th><th class="num">期末残高</th><th>摘要</th></tr>
        </thead>
        <tbody>{dep_html or '<tr><td colspan="10">登録された減価償却資産はありません</td></tr>'}</tbody>
      </table>

      <h2 class="page-break">3. 貸借対照表（決算書 4ページ目）</h2>
      {ver_html}
      <table>
        <thead><tr><th>勘定科目</th><th class="num">期首残高 (1/1)</th><th class="num">期末残高 (12/31)</th></tr></thead>
        <tbody>{bs_html}</tbody>
      </table>

      <h2 class="page-break">4. 総勘定元帳</h2>
      {ledger_sections or '<p>仕訳データがありません</p>'}
    </body>
    </html>
    """


@app.get("/manifest.json")
def pwa_manifest():
    return JSONResponse({
        "name": "青色申告ローカル会計",
        "short_name": "青色会計",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#1e3a8a",
        "icons": []
    })


@app.get("/sw.js")
def service_worker():
    return HTMLResponse("self.addEventListener('fetch', () => {});", media_type="application/javascript")


@app.get("/")
def index():
    return HTMLResponse(INDEX_HTML)


INDEX_HTML = """
<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link rel="manifest" href="/manifest.json">
  <title>青色申告ローカル会計</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, "Hiragino Kaku Gothic ProN", "Yu Gothic", sans-serif; margin: 0; background: #f4f6fb; color: #1f2937; }
    header { background: #1e3a8a; color: #fff; padding: 12px 20px; display: flex; align-items: center; gap: 16px; }
    header h1 { font-size: 18px; margin: 0; flex: 1; }
    header label { font-size: 13px; }
    header input { width: 70px; padding: 4px 6px; border-radius: 4px; border: none; }
    nav { display: flex; background: #fff; border-bottom: 1px solid #d1d5db; }
    nav button { flex: 1; padding: 10px; border: none; background: none; cursor: pointer; font-size: 14px; border-bottom: 3px solid transparent; }
    nav button.active { border-bottom-color: #1e3a8a; color: #1e3a8a; font-weight: bold; }
    main { padding: 20px; max-width: 1000px; margin: 0 auto; }
    .panel { display: none; }
    .panel.active { display: block; }
    table { border-collapse: collapse; width: 100%; background: #fff; margin-top: 12px; font-size: 13px; }
    th, td { border: 1px solid #d1d5db; padding: 6px 8px; text-align: left; }
    th { background: #eef2ff; }
    td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
    .card { background: #fff; border: 1px solid #d1d5db; border-radius: 8px; padding: 16px; margin-bottom: 16px; }
    .card h2 { margin: 0 0 12px; font-size: 15px; color: #1e3a8a; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: flex-end; margin-bottom: 10px; }
    .row label { display: flex; flex-direction: column; font-size: 12px; color: #4b5563; gap: 3px; }
    input, select { padding: 6px 8px; border: 1px solid #9ca3af; border-radius: 4px; font-size: 13px; }
    button.primary { background: #1e3a8a; color: #fff; border: none; padding: 8px 18px; border-radius: 4px; cursor: pointer; font-size: 14px; }
    .btn-link { display: inline-block; margin-left: 10px; padding: 8px 14px; background: #0f766e; color: #fff; text-decoration: none; border-radius: 4px; font-size: 14px; }
    button.small { background: #e5e7eb; border: 1px solid #9ca3af; padding: 4px 10px; border-radius: 4px; cursor: pointer; font-size: 12px; }
    .msg { margin-top: 10px; font-size: 13px; white-space: pre-wrap; }
    .msg.ok { color: #047857; }
    .msg.err { color: #b91c1c; }
    .line-row { display: flex; gap: 8px; margin-bottom: 6px; align-items: center; }
    .total { font-weight: bold; margin: 6px 0; font-size: 13px; }
    h3.sub { margin: 18px 0 6px; font-size: 14px; }
  </style>
</head>
<body>
  <header>
    <h1>青色申告ローカル会計</h1>
    <label>対象年度 <input id="year" type="number" value="2026"></label>
  </header>
  <nav>
    <button data-tab="journal" class="active">仕訳入力</button>
    <button data-tab="ledger">総勘定元帳</button>
    <button data-tab="asset">固定資産</button>
    <button data-tab="report">決算書</button>
  </nav>
  <main>
    <section id="tab-journal" class="panel active">
      <div class="card">
        <h2>仕訳の登録</h2>
        <div class="row">
          <label>日付<input id="j-date" type="date" value="2026-01-01"></label>
          <label>証憑No.<input id="j-voucher" type="text" value="" style="width:100px" placeholder="例: 001"></label>
          <label>摘要<input id="j-desc" type="text" value="" style="width:240px"></label>
          <label><span><input id="j-opening" type="checkbox"> 期首残高</span></label>
          <label><span><input id="j-closing" type="checkbox"> 決算整理</span></label>
        </div>
        <div id="j-lines"></div>
        <button class="small" onclick="addLine()">＋ 行を追加</button>
        <div class="total" id="j-total">借方計: 0 ／ 貸方計: 0</div>
        <button class="primary" onclick="submitJournal()">仕訳を登録</button>
        <div class="msg" id="j-msg"></div>
      </div>
    </section>

    <section id="tab-ledger" class="panel">
      <div class="card">
        <h2>総勘定元帳</h2>
        <div class="row">
          <label>勘定科目<select id="l-account"></select></label>
          <button class="primary" onclick="loadLedger()">表示</button>
        </div>
        <div id="l-result"></div>
      </div>
    </section>

    <section id="tab-asset" class="panel">
      <div class="card">
        <h2>固定資産の登録</h2>
        <div class="row">
          <label>資産名<input id="a-name" type="text" value="ノートPC"></label>
          <label>資産科目<select id="a-account"></select></label>
          <label>取得日<input id="a-acq" type="date" value="2026-06-01"></label>
          <label>供用開始日<input id="a-start" type="date" value="2026-06-01"></label>
        </div>
        <div class="row">
          <label>取得価額（円）<input id="a-cost" type="number" value="1000000"></label>
          <label>耐用年数<input id="a-life" type="number" value="4"></label>
          <label>償却方法
            <select id="a-method">
              <option value="STRAIGHT">定額法</option>
              <option value="LUMP_SUM">一括償却（3年）</option>
              <option value="SMALL_BUSINESS">少額特例（30万円未満）</option>
            </select>
          </label>
          <label>事業専用割合（0〜1）<input id="a-ratio" type="number" step="0.1" value="1.0"></label>
        </div>
        <button class="primary" onclick="submitAsset()">固定資産を登録</button>
        <div class="msg" id="a-msg"></div>
      </div>
      <div class="card">
        <h2>減価償却計算（決算書3ページ目相当）</h2>
        <button class="primary" onclick="loadDepreciation()">計算する</button>
        <div id="a-report"></div>
      </div>
    </section>

    <section id="tab-report" class="panel">
      <div class="card">
        <h2>青色申告決算書 集計</h2>
        <button class="primary" onclick="loadSummary()">集計を表示</button>
        <a class="btn-link" href="/reports/2026" target="_blank" onclick="this.href='/reports/'+year()">📄 帳票出力ページ（印刷/PDF・CSV）を開く</a>
        <div id="r-result"></div>
      </div>
    </section>
  </main>
  <script>
    if ('serviceWorker' in navigator) { navigator.serviceWorker.register('/sw.js'); }

    const year = () => document.getElementById('year').value;
    const fmt = n => Number(n || 0).toLocaleString('ja-JP');

    document.querySelectorAll('nav button').forEach(b => b.addEventListener('click', () => {
      document.querySelectorAll('nav button').forEach(x => x.classList.remove('active'));
      document.querySelectorAll('.panel').forEach(x => x.classList.remove('active'));
      b.classList.add('active');
      document.getElementById('tab-' + b.dataset.tab).classList.add('active');
    }));

    let accounts = [];
    async function loadAccounts() {
      accounts = await (await fetch('/api/accounts')).json();
      const opts = accounts.map(a => `<option value="${a.code}">${a.code} ${a.name}</option>`).join('');
      document.getElementById('l-account').innerHTML = opts;
      const assetOpts = accounts.filter(a => a.category === 'ASSET' && a.code >= 121)
        .map(a => `<option value="${a.code}">${a.code} ${a.name}</option>`).join('');
      document.getElementById('a-account').innerHTML = assetOpts;
    }

    function addLine() {
      const div = document.createElement('div');
      div.className = 'line-row';
      div.innerHTML = `
        <select class="l-acc">${accounts.map((a, i) => `<option value="${a.code}"${i === 0 ? ' selected' : ''}>${a.code} ${a.name}</option>`).join('')}</select>
        <input class="l-note" type="text" placeholder="備考" style="width:160px">
        <input class="l-debit" type="number" placeholder="借方" style="width:110px" oninput="updateTotal()">
        <input class="l-credit" type="number" placeholder="貸方" style="width:110px" oninput="updateTotal()">
        <button class="small" onclick="this.parentElement.remove(); updateTotal()">削除</button>`;
      document.getElementById('j-lines').appendChild(div);
      updateTotal();
    }
    function updateTotal() {
      let d = 0, c = 0;
      document.querySelectorAll('.l-debit').forEach(i => d += Number(i.value || 0));
      document.querySelectorAll('.l-credit').forEach(i => c += Number(i.value || 0));
      document.getElementById('j-total').textContent = `借方計: ${fmt(d)} ／ 貸方計: ${fmt(c)}`;
    }
    async function submitJournal() {
      const lines = [...document.querySelectorAll('#j-lines .line-row')].map(r => ({
        account_code: Number(r.querySelector('.l-acc').value),
        note: r.querySelector('.l-note').value,
        debit: Number(r.querySelector('.l-debit').value || 0),
        credit: Number(r.querySelector('.l-credit').value || 0),
      }));
      if (lines.some(l => !l.account_code)) {
        const msg = document.getElementById('j-msg');
        msg.className = 'msg err';
        msg.textContent = 'エラー: 勘定科目が選択されていない行があります';
        return;
      }
      const body = {
        entry_date: document.getElementById('j-date').value,
        voucher_no: document.getElementById('j-voucher').value,
        description: document.getElementById('j-desc').value,
        lines,
        is_opening: document.getElementById('j-opening').checked,
        is_closing: document.getElementById('j-closing').checked,
      };
      const res = await fetch('/api/journals', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
      const data = await res.json();
      const msg = document.getElementById('j-msg');
      msg.className = 'msg ' + (res.ok ? 'ok' : 'err');
      msg.textContent = res.ok ? `登録しました（仕訳ID: ${data.entry_id}）※ローカル＋Google Driveへ自動バックアップ済み` : 'エラー: ' + (data.detail || JSON.stringify(data));
    }

    async function loadLedger() {
      const code = document.getElementById('l-account').value;
      const rows = await (await fetch(`/api/ledger/${year()}/${code}`)).json();
      const acc = accounts.find(a => a.code == code);
      document.getElementById('l-result').innerHTML =
        `<h3 class="sub">${code} ${acc ? acc.name : ''}</h3>` +
        (rows.length ? `<table><tr><th>日付</th><th>証憑No.</th><th>摘要</th><th>備考</th><th class="num">借方</th><th class="num">貸方</th><th class="num">残高</th></tr>` +
          rows.map(r => `<tr><td>${r.entry_date}</td><td>${r.voucher_no || ''}</td><td>${r.description}</td><td>${r.note || ''}</td><td class="num">${fmt(r.debit)}</td><td class="num">${fmt(r.credit)}</td><td class="num">${fmt(r.balance)}</td></tr>`).join('') +
          `</table>` : '<p>仕訳がありません</p>');
    }

    async function submitAsset() {
      const body = {
        name: document.getElementById('a-name').value,
        asset_account_code: Number(document.getElementById('a-account').value),
        acquisition_date: document.getElementById('a-acq').value,
        service_start_date: document.getElementById('a-start').value,
        acquisition_cost: Number(document.getElementById('a-cost').value),
        useful_life: Number(document.getElementById('a-life').value),
        method: document.getElementById('a-method').value,
        business_use_ratio: Number(document.getElementById('a-ratio').value),
      };
      const res = await fetch('/api/assets', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
      const data = await res.json();
      const msg = document.getElementById('a-msg');
      msg.className = 'msg ' + (res.ok ? 'ok' : 'err');
      msg.textContent = res.ok ? `登録しました（資産ID: ${data.asset_id}）` : 'エラー: ' + (data.detail || JSON.stringify(data));
    }

    async function loadDepreciation() {
      const rows = await (await fetch(`/api/depreciation/${year()}`)).json();
      document.getElementById('a-report').innerHTML = rows.length ?
        `<table><tr><th>資産名</th><th class="num">取得価額</th><th>方法</th><th class="num">償却率</th><th class="num">月数</th><th class="num">普通償却費</th><th class="num">経費算入額</th><th class="num">期末簿価</th></tr>` +
        rows.map(r => `<tr><td>${r.name}</td><td class="num">${fmt(r.acquisition_cost)}</td><td>${r.method}</td><td class="num">${r.rate}</td><td class="num">${r.months}</td><td class="num">${fmt(r.ordinary_depreciation)}</td><td class="num">${fmt(r.deductible_expense)}</td><td class="num">${fmt(r.ending_book_value)}</td></tr>`).join('') +
        `</table>` : '<p>固定資産が登録されていません</p>';
    }

    async function loadSummary() {
      const s = await (await fetch(`/api/summary/${year()}`)).json();
      const pl = s.page1_pl.map(r => `<tr><td>${r.line_name}</td><td class="num">${fmt(r.amount)}</td></tr>`).join('');
      const monthly = s.page2_monthly.map(r => `<tr><td>${r.month}月</td><td class="num">${fmt(r.sales)}</td><td class="num">${fmt(r.purchases)}</td></tr>`).join('');
      const bs = s.page4_bs.map(r => `<tr><td>${r.line_name}</td><td class="num">${fmt(r.opening_balance)}</td><td class="num">${fmt(r.ending_balance)}</td></tr>`).join('');
      document.getElementById('r-result').innerHTML = `
        <h3 class="sub">1ページ目：損益計算書</h3>
        <table><tr><th>項目</th><th class="num">金額</th></tr>${pl}</table>
        <h3 class="sub">所得金額（青色申告特別控除前）: ${fmt(s.net_income_before_deduction)} 円</h3>
        <h3 class="sub">2ページ目：月別売上・仕入</h3>
        <table><tr><th>月</th><th class="num">売上</th><th class="num">仕入</th></tr>${monthly}</table>
        <h3 class="sub">4ページ目：貸借対照表</h3>
        <table><tr><th>項目</th><th class="num">期首</th><th class="num">期末</th></tr>${bs}</table>`;
    }

    loadAccounts();
    addLine(); addLine();
  </script>
</body>
</html>
"""
