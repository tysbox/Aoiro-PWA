import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "aoiro.db"
MASTER_JSON_PATH = BASE_DIR / "accounts_master.json"

# バックアップ先（Mac/Linuxそれぞれの環境に合わせてパスを設定）
LOCAL_BACKUP_DIR = Path.home() / "Documents" / "AoiroBackup_Local"
# MacのGoogle Drive例: Path.home() / "Library/CloudStorage/GoogleDrive-xxxx/マイドライブ/AoiroBackup"
# Linuxのrclone/マウント例: Path.home() / "GoogleDrive/AoiroBackup"
GDRIVE_BACKUP_DIR = Path.home() / "GoogleDrive" / "AoiroBackup"


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    """データベースの初期化と勘定科目マスタの投入"""
    with get_connection() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            code INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL,
            normal TEXT NOT NULL,
            page INTEGER NOT NULL,
            section TEXT NOT NULL,
            line_name TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS journal_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_date TEXT NOT NULL,          -- YYYY-MM-DD
            voucher_no TEXT DEFAULT '',        -- 証憑No.
            description TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',  -- 'ACTIVE'(有効), 'REVISED'(訂正済旧), 'DELETED'(削除済)
            revision_of_id INTEGER REFERENCES journal_entries(id),  -- 訂正元の仕訳ID
            is_opening BOOLEAN DEFAULT 0,      -- 期首残高フラグ (1月1日繰越)
            is_closing BOOLEAN DEFAULT 0,      -- 決算整理仕訳フラグ
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS journal_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id INTEGER NOT NULL REFERENCES journal_entries(id),  -- 物理削除せず履歴を保持
            account_code INTEGER NOT NULL REFERENCES accounts(code),
            debit INTEGER DEFAULT 0,
            credit INTEGER DEFAULT 0,
            note TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS fixed_assets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            asset_account_code INTEGER NOT NULL REFERENCES accounts(code),
            acquisition_date TEXT NOT NULL,
            service_start_date TEXT NOT NULL,
            acquisition_cost INTEGER NOT NULL,
            useful_life INTEGER NOT NULL,
            method TEXT NOT NULL,              -- 'STRAIGHT', 'LUMP_SUM', 'SMALL_BUSINESS'
            business_use_ratio REAL DEFAULT 1.0
        );
        """)

        # 既存DBへのマイグレーション
        line_cols = [r["name"] for r in conn.execute("PRAGMA table_info(journal_lines)").fetchall()]
        if "note" not in line_cols:
            conn.execute("ALTER TABLE journal_lines ADD COLUMN note TEXT DEFAULT ''")
        entry_cols = [r["name"] for r in conn.execute("PRAGMA table_info(journal_entries)").fetchall()]
        if "voucher_no" not in entry_cols:
            conn.execute("ALTER TABLE journal_entries ADD COLUMN voucher_no TEXT DEFAULT ''")
        if "status" not in entry_cols:
            conn.execute("ALTER TABLE journal_entries ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE'")
        if "revision_of_id" not in entry_cols:
            conn.execute("ALTER TABLE journal_entries ADD COLUMN revision_of_id INTEGER")
        if "updated_at" not in entry_cols:
            conn.execute("ALTER TABLE journal_entries ADD COLUMN updated_at TEXT DEFAULT CURRENT_TIMESTAMP")

        # 勘定科目マスタの読み込み
        if MASTER_JSON_PATH.exists():
            accounts = json.loads(MASTER_JSON_PATH.read_text(encoding="utf-8"))
            conn.executemany("""
                INSERT OR IGNORE INTO accounts (code, name, category, normal, page, section, line_name)
                VALUES (:code, :name, :category, :normal, :page, :section, :line_name)
            """, accounts)


def add_journal_entry(entry_date: str, description: str, lines: list[dict], is_opening: bool = False, is_closing: bool = False, voucher_no: str = "") -> int:
    """
    仕訳の登録（貸借一致チェック付き）
    lines例: [{"account_code": 604, "debit": 1200, "credit": 0, "note": "備考"}, {"account_code": 101, "debit": 0, "credit": 1200}]
    """
    total_debit = sum(line.get("debit", 0) for line in lines)
    total_credit = sum(line.get("credit", 0) for line in lines)

    if total_debit <= 0 or total_debit != total_credit:
        raise ValueError(f"貸借が一致しないか金額が0以下です (借方: {total_debit}, 貸方: {total_credit})")

    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO journal_entries (entry_date, voucher_no, description, is_opening, is_closing) VALUES (?, ?, ?, ?, ?)",
            (entry_date, voucher_no, description, int(is_opening), int(is_closing))
        )
        entry_id = cur.lastrowid
        for line in lines:
            conn.execute(
                "INSERT INTO journal_lines (entry_id, account_code, debit, credit, note) VALUES (?, ?, ?, ?, ?)",
                (entry_id, line["account_code"], line.get("debit", 0), line.get("credit", 0), line.get("note", ""))
            )
    return entry_id


def revise_journal_entry(target_entry_id: int, new_date: str, new_voucher_no: str, new_description: str, new_lines: list[dict]) -> int:
    """仕訳の訂正処理：旧レコードを 'REVISED' として残し、新レコードを追記して履歴を保持"""
    with get_connection() as conn:
        old = conn.execute("SELECT * FROM journal_entries WHERE id = ? AND status = 'ACTIVE'", (target_entry_id,)).fetchone()
        if not old:
            raise ValueError("訂正対象の有効な仕訳が見つかりません")
        conn.execute(
            "UPDATE journal_entries SET status = 'REVISED', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (target_entry_id,)
        )
    # 新仕訳として登録し、revision_of_id で元仕訳と紐づけ
    new_id = add_journal_entry(new_date, new_description, new_lines, voucher_no=new_voucher_no)
    with get_connection() as conn:
        conn.execute("UPDATE journal_entries SET revision_of_id = ? WHERE id = ?", (target_entry_id, new_id))
    return new_id


def delete_journal_entry(target_entry_id: int) -> None:
    """仕訳の削除処理：物理削除せず status='DELETED' として履歴を保持"""
    with get_connection() as conn:
        old = conn.execute("SELECT * FROM journal_entries WHERE id = ? AND status = 'ACTIVE'", (target_entry_id,)).fetchone()
        if not old:
            raise ValueError("削除対象の有効な仕訳が見つかりません")
        conn.execute(
            "UPDATE journal_entries SET status = 'DELETED', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (target_entry_id,)
        )


def get_journal_history(entry_id: int) -> list[dict]:
    """指定仕訳の訂正チェーン（元仕訳〜最新）を含む履歴を取得"""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT id, entry_date, voucher_no, description, status, revision_of_id, created_at, updated_at
            FROM journal_entries
            WHERE id = ? OR revision_of_id = ?
            ORDER BY id ASC
        """, (entry_id, entry_id)).fetchall()
        return [dict(r) for r in rows]


def verify_balance_sheet(bs_rows: list[dict], net_income_before_deduction: int) -> dict:
    """貸借対照表（4ページ目）の期末バランス検算"""
    total_assets = sum(r["ending_balance"] or 0 for r in bs_rows if r["section"] == "BS_ASSET" and r["line_name"] != "事業主貸")
    jigyounushi_kashi = sum(r["ending_balance"] or 0 for r in bs_rows if r["line_name"] == "事業主貸")
    total_liabilities = sum(r["ending_balance"] or 0 for r in bs_rows if r["section"] == "BS_LIABILITY" and r["line_name"] != "事業主借")
    jigyounushi_kari = sum(r["ending_balance"] or 0 for r in bs_rows if r["line_name"] == "事業主借")
    opening_equity = sum(r["opening_balance"] or 0 for r in bs_rows if r["section"] == "BS_EQUITY")

    left_side = total_assets + jigyounushi_kashi
    right_side = total_liabilities + jigyounushi_kari + opening_equity + net_income_before_deduction

    return {
        "is_balanced": (left_side == right_side),
        "left_total": left_side,
        "right_total": right_side,
        "diff": left_side - right_side,
    }


def get_general_ledger(account_code: int, year: int) -> list[dict]:
    """指定勘定科目の総勘定元帳（累積残高付き）を取得"""
    start_date = f"{year}-01-01"
    end_date = f"{year}-12-31"
    with get_connection() as conn:
        acc = conn.execute("SELECT normal FROM accounts WHERE code = ?", (account_code,)).fetchone()
        if not acc:
            raise ValueError("存在しない勘定科目コードです")
        sign = 1 if acc["normal"] == "DEBIT" else -1

        rows = conn.execute("""
            SELECT
                e.id AS entry_id,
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
        """, (sign, account_code, start_date, end_date)).fetchall()
        return [dict(r) for r in rows]


def generate_aoiro_summary(year: int) -> dict:
    """青色申告決算書（1ページ目:損益計算書, 2ページ目:月別売上仕入, 4ページ目:貸借対照表）の数値集計"""
    start_date = f"{year}-01-01"
    end_date = f"{year}-12-31"

    with get_connection() as conn:
        # 1. 損益計算書（1ページ目）の集計
        pl_rows = conn.execute("""
            SELECT
                a.section,
                a.line_name,
                COALESCE(SUM(CASE WHEN a.normal = 'CREDIT' THEN (l.credit - l.debit) ELSE (l.debit - l.credit) END), 0) AS amount
            FROM accounts a
            LEFT JOIN journal_lines l ON a.code = l.account_code
            LEFT JOIN journal_entries e ON l.entry_id = e.id AND e.entry_date BETWEEN ? AND ?
            WHERE a.page = 1 AND (e.id IS NULL OR e.status = 'ACTIVE')
            GROUP BY a.section, a.line_name
            ORDER BY MIN(a.code)
        """, (start_date, end_date)).fetchall()

        pl_summary = [dict(r) for r in pl_rows if r["amount"] is not None]
        revenue = sum(r["amount"] for r in pl_summary if r["section"] == "PL_REVENUE")
        cogs = sum(
            -r["amount"] if r["line_name"] == "期末商品（製品）棚卸高" else r["amount"]
            for r in pl_summary if r["section"] == "PL_COGS"
        )
        expenses = sum(r["amount"] for r in pl_summary if r["section"] in ("PL_EXPENSE", "PL_SPECIAL"))
        net_income_before_deduction = revenue - cogs - expenses  # 青色申告特別控除前の所得金額

        # 2. 月別売上・仕入（2ページ目）の集計
        monthly_rows = conn.execute("""
            SELECT
                strftime('%m', e.entry_date) AS month,
                SUM(CASE WHEN a.section = 'PL_REVENUE' THEN (l.credit - l.debit) ELSE 0 END) AS sales,
                SUM(CASE WHEN a.code = 502 THEN (l.debit - l.credit) ELSE 0 END) AS purchases
            FROM journal_lines l
            JOIN journal_entries e ON l.entry_id = e.id
            JOIN accounts a ON l.account_code = a.code
            WHERE e.entry_date BETWEEN ? AND ? AND e.status = 'ACTIVE'
            GROUP BY month
            ORDER BY month
        """, (start_date, end_date)).fetchall()

        # 3. 貸借対照表（4ページ目）の期首・期末残高集計
        bs_rows = conn.execute("""
            SELECT
                a.section,
                a.line_name,
                COALESCE(SUM(CASE WHEN e.is_opening = 1 THEN
                    (CASE WHEN a.normal = 'DEBIT' THEN (l.debit - l.credit) ELSE (l.credit - l.debit) END)
                ELSE 0 END), 0) AS opening_balance,
                COALESCE(SUM(CASE WHEN a.normal = 'DEBIT' THEN (l.debit - l.credit) ELSE (l.credit - l.debit) END), 0) AS ending_balance
            FROM accounts a
            LEFT JOIN journal_lines l ON a.code = l.account_code
            LEFT JOIN journal_entries e ON l.entry_id = e.id AND e.entry_date BETWEEN ? AND ?
            WHERE a.page = 4 AND (e.id IS NULL OR e.status = 'ACTIVE')
            GROUP BY a.section, a.line_name
            ORDER BY MIN(a.code)
        """, (start_date, end_date)).fetchall()

        bs_list = [dict(r) for r in bs_rows]
        return {
            "year": year,
            "page1_pl": pl_summary,
            "net_income_before_deduction": net_income_before_deduction,
            "page2_monthly": [dict(r) for r in monthly_rows],
            "page4_bs": bs_list,
            "bs_verification": verify_balance_sheet(bs_list, net_income_before_deduction),
        }


def list_accounts() -> list[dict]:
    """勘定科目マスタの一覧を取得"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT code, name, category, normal, page, section, line_name FROM accounts ORDER BY code"
        ).fetchall()
        return [dict(r) for r in rows]


def add_fixed_asset(
    name: str,
    asset_account_code: int,
    acquisition_date: str,
    service_start_date: str,
    acquisition_cost: int,
    useful_life: int,
    method: str,
    business_use_ratio: float = 1.0,
) -> int:
    """固定資産の登録"""
    if method not in ("STRAIGHT", "LUMP_SUM", "SMALL_BUSINESS"):
        raise ValueError(f"未知の償却方法です: {method}")
    if not (0.0 < business_use_ratio <= 1.0):
        raise ValueError("事業専用割合は 0 より大きく 1.0 以下で指定してください")
    if acquisition_cost <= 0 or useful_life <= 0:
        raise ValueError("取得価額と耐用年数は1以上で指定してください")
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO fixed_assets
               (name, asset_account_code, acquisition_date, service_start_date,
                acquisition_cost, useful_life, method, business_use_ratio)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, asset_account_code, acquisition_date, service_start_date,
             acquisition_cost, useful_life, method, business_use_ratio)
        )
    return cur.lastrowid


def depreciation_report(year: int) -> list[dict]:
    """指定年度の固定資産ごとの償却計算結果（決算書3ページ目相当）"""
    from datetime import date as _date
    from depreciation import calculate_depreciation

    with get_connection() as conn:
        assets = conn.execute("SELECT * FROM fixed_assets ORDER BY id").fetchall()

    report = []
    for a in assets:
        start = _date.fromisoformat(a["service_start_date"])
        accumulated = 0
        for y in range(start.year, year):
            accumulated += calculate_depreciation(
                a["acquisition_cost"], a["useful_life"], start, y,
                a["method"], a["business_use_ratio"], accumulated,
            )["ordinary_depreciation"]
        result = calculate_depreciation(
            a["acquisition_cost"], a["useful_life"], start, year,
            a["method"], a["business_use_ratio"], accumulated,
        )
        report.append({
            "id": a["id"],
            "name": a["name"],
            "asset_account_code": a["asset_account_code"],
            "acquisition_cost": a["acquisition_cost"],
            "useful_life": a["useful_life"],
            "method": a["method"],
            "business_use_ratio": a["business_use_ratio"],
            "accumulated_depreciation": accumulated,
            **{k: (str(v) if k == "rate" else v) for k, v in result.items()},
        })
    return report


def run_double_backup():
    """ローカルドライブとGoogle Drive同期フォルダへSQLiteファイルをダブルバックアップ"""
    if not DB_PATH.exists():
        return
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_filename = f"aoiro_backup_{timestamp}.db"

    for target_dir in [LOCAL_BACKUP_DIR, GDRIVE_BACKUP_DIR]:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            # SQLiteのオンラインバックアップAPIを使用して安全にコピー
            dest_path = target_dir / backup_filename
            with sqlite3.connect(DB_PATH) as src, sqlite3.connect(dest_path) as dst:
                src.backup(dst)
            # 最新版のミラーファイルも上書き保存
            shutil.copy2(dest_path, target_dir / "aoiro_latest.db")
        except Exception as e:
            print(f"[Backup Warning] {target_dir} へのバックアップに失敗: {e}")
