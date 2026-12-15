import csv
import io
from datetime import date
from accounting_core import get_connection, generate_aoiro_summary
from depreciation import calculate_depreciation


def get_fixed_assets_report(year: int) -> list[dict]:
    """青色申告決算書3ページ目（減価償却費の計算）の明細データを生成"""
    with get_connection() as conn:
        assets = conn.execute("SELECT * FROM fixed_assets ORDER BY acquisition_date ASC, id ASC").fetchall()

    report_rows = []
    for a in assets:
        srv_date = date.fromisoformat(a["service_start_date"])
        if srv_date.year > year:
            continue

        # 前年末までの償却累計額を計算（初年度から前年までループして積算）
        accumulated = 0
        for past_year in range(srv_date.year, year):
            past_res = calculate_depreciation(
                acquisition_cost=a["acquisition_cost"],
                useful_life=a["useful_life"],
                service_start_date=srv_date,
                target_year=past_year,
                method=a["method"],
                business_use_ratio=a["business_use_ratio"],
                accumulated_depreciation=accumulated,
            )
            accumulated += past_res["ordinary_depreciation"]

        # 当年分の償却計算
        curr = calculate_depreciation(
            acquisition_cost=a["acquisition_cost"],
            useful_life=a["useful_life"],
            service_start_date=srv_date,
            target_year=year,
            method=a["method"],
            business_use_ratio=a["business_use_ratio"],
            accumulated_depreciation=accumulated,
        )

        remarks = "措法28の2" if a["method"] == "SMALL_BUSINESS" else ""
        report_rows.append({
            "id": a["id"],
            "name": a["name"],
            "acquisition_date": a["acquisition_date"],
            "service_start_date": a["service_start_date"],
            "acquisition_cost": a["acquisition_cost"],
            "method": a["method"],
            "useful_life": a["useful_life"],
            "rate": str(curr["rate"]),
            "months": curr["months"],
            "ordinary_depreciation": curr["ordinary_depreciation"],
            "business_use_ratio_pct": round(a["business_use_ratio"] * 100, 1),
            "deductible_expense": curr["deductible_expense"],
            "ending_book_value": curr["ending_book_value"],
            "remarks": remarks,
        })
    return report_rows


def get_all_ledgers(year: int) -> dict[str, list[dict]]:
    """全勘定科目の総勘定元帳（証憑No.・摘要・累積残高付き）を取得"""
    start_date = f"{year}-01-01"
    end_date = f"{year}-12-31"
    ledgers = {}

    with get_connection() as conn:
        accounts = conn.execute("SELECT code, name, normal FROM accounts ORDER BY code ASC").fetchall()
        for acc in accounts:
            sign = 1 if acc["normal"] == "DEBIT" else -1
            rows = conn.execute("""
                SELECT
                    e.entry_date,
                    e.voucher_no,
                    e.description,
                    l.note,
                    l.debit,
                    l.credit,
                    SUM((l.debit - l.credit) * ?) OVER (
                        ORDER BY e.entry_date ASC, e.is_opening DESC, e.id ASC, l.id ASC
                    ) AS balance
                FROM journal_lines l
                JOIN journal_entries e ON l.entry_id = e.id
                WHERE l.account_code = ? AND e.entry_date BETWEEN ? AND ? AND e.status = 'ACTIVE'
                ORDER BY e.entry_date ASC, e.is_opening DESC, e.id ASC, l.id ASC
            """, (sign, acc["code"], start_date, end_date)).fetchall()

            if rows:
                key = f"{acc['code']}_{acc['name']}"
                ledgers[key] = [dict(r) for r in rows]
    return ledgers


def export_csv_bytes(headers: list[str], rows: list[list]) -> bytes:
    """Excel等で文字化けしないBOM付きUTF-8 CSVバイト列を生成"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return ("﻿" + buf.getvalue()).encode("utf-8")


def generate_report_csv(year: int, report_type: str) -> tuple[str, bytes]:
    """指定帳票のCSVファイル名とバイトデータを返す"""
    if report_type == "pl":
        summary = generate_aoiro_summary(year)
        headers = ["区分", "決算書項目名", "金額(円)"]
        rows = [[r["section"], r["line_name"], r["amount"]] for r in summary["page1_pl"]]
        rows.append(["所得", "青色申告特別控除前の所得金額", summary["net_income_before_deduction"]])
        return f"{year}_損益計算書.csv", export_csv_bytes(headers, rows)

    elif report_type == "bs":
        summary = generate_aoiro_summary(year)
        headers = ["区分", "勘定科目・項目名", "期首残高(1月1日)", "期末残高(12月31日)"]
        rows = [[r["section"], r["line_name"], r["opening_balance"], r["ending_balance"]] for r in summary["page4_bs"]]
        return f"{year}_貸借対照表.csv", export_csv_bytes(headers, rows)

    elif report_type == "depreciation":
        assets = get_fixed_assets_report(year)
        headers = [
            "資産名称", "取得年月", "事業供用年月", "取得価額", "償却方法",
            "耐用年数", "償却率", "供用月数", "本年分の普通償却費",
            "事業専用割合(%)", "本年分の必要経費算入額", "期末残高(未償却残高)", "摘要"
        ]
        rows = [[
            a["name"], a["acquisition_date"], a["service_start_date"], a["acquisition_cost"],
            a["method"], a["useful_life"], a["rate"], a["months"],
            a["ordinary_depreciation"], a["business_use_ratio_pct"],
            a["deductible_expense"], a["ending_book_value"], a["remarks"]
        ] for a in assets]
        return f"{year}_減価償却費の計算書.csv", export_csv_bytes(headers, rows)

    elif report_type == "ledger":
        ledgers = get_all_ledgers(year)
        headers = ["勘定科目", "日付", "証憑No.", "摘要", "備考", "借方金額", "貸方金額", "差引残高"]
        rows = []
        for acc_label, entries in ledgers.items():
            for e in entries:
                rows.append([
                    acc_label, e["entry_date"], e["voucher_no"] or "",
                    e["description"], e.get("note") or "", e["debit"], e["credit"], e["balance"]
                ])
        return f"{year}_総勘定元帳.csv", export_csv_bytes(headers, rows)

    elif report_type == "audit":
        # 監査ログ: 訂正・削除履歴を含む全仕訳ヘッダ（優良な電子帳簿の要件対応）
        with get_connection() as conn:
            entries = conn.execute("""
                SELECT id, entry_date, voucher_no, description, status, revision_of_id,
                       is_opening, is_closing, created_at, updated_at
                FROM journal_entries
                WHERE entry_date BETWEEN ? AND ?
                ORDER BY id ASC
            """, (f"{year}-01-01", f"{year}-12-31")).fetchall()
            lines = conn.execute("""
                SELECT l.entry_id, l.account_code, a.name AS account_name, l.debit, l.credit, l.note
                FROM journal_lines l
                JOIN journal_entries e ON l.entry_id = e.id
                LEFT JOIN accounts a ON l.account_code = a.code
                WHERE e.entry_date BETWEEN ? AND ?
                ORDER BY l.entry_id ASC, l.id ASC
            """, (f"{year}-01-01", f"{year}-12-31")).fetchall()
        line_map: dict[int, list[dict]] = {}
        for l in lines:
            line_map.setdefault(l["entry_id"], []).append(dict(l))
        headers = ["仕訳ID", "日付", "証憑No.", "摘要", "ステータス", "訂正元ID",
                   "期首", "決算整理", "科目コード", "科目名", "備考", "借方", "貸方", "登録日時", "更新日時"]
        rows = []
        for e in entries:
            es = dict(e)
            for l in line_map.get(es["id"], []):
                rows.append([
                    es["id"], es["entry_date"], es["voucher_no"] or "", es["description"],
                    es["status"], es["revision_of_id"] or "", int(es["is_opening"]), int(es["is_closing"]),
                    l["account_code"], l["account_name"], l["note"], l["debit"], l["credit"],
                    es["created_at"], es["updated_at"],
                ])
        return f"{year}_仕訳履歴_監査ログ.csv", export_csv_bytes(headers, rows)

    else:
        raise ValueError("無効な帳票タイプです")
