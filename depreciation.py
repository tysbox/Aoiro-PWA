import math
from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

# 国税庁「減価償却資産の償却率等表（平成19年4月1日以後取得・定額法）」を直接定義
# （数式の丸め誤差を防ぐため辞書データとして保持）
STRAIGHT_LINE_RATES: dict[int, Decimal] = {
    2: Decimal("0.500"), 3: Decimal("0.334"), 4: Decimal("0.250"), 5: Decimal("0.200"),
    6: Decimal("0.167"), 7: Decimal("0.143"), 8: Decimal("0.125"), 9: Decimal("0.112"),
    10: Decimal("0.100"), 11: Decimal("0.091"), 12: Decimal("0.084"), 13: Decimal("0.077"),
    14: Decimal("0.072"), 15: Decimal("0.067"), 16: Decimal("0.063"), 17: Decimal("0.059"),
    18: Decimal("0.056"), 19: Decimal("0.053"), 20: Decimal("0.050"), 22: Decimal("0.046"),
    24: Decimal("0.042"), 25: Decimal("0.040"), 30: Decimal("0.034"), 35: Decimal("0.029"),
    40: Decimal("0.025"), 45: Decimal("0.023"), 50: Decimal("0.020"),
}


def get_straight_line_rate(useful_life: int) -> Decimal:
    """平成19年4月1日以後取得の定額法償却率を返す（テーブル直接参照、なければ1/耐用年数を小数第4位切上げ）"""
    if useful_life <= 0:
        raise ValueError("耐用年数は1以上である必要があります")
    if useful_life in STRAIGHT_LINE_RATES:
        return STRAIGHT_LINE_RATES[useful_life]
    return (Decimal("1") / Decimal(str(useful_life))).quantize(
        Decimal("0.001"), rounding=ROUND_CEILING
    )


def get_small_business_limit(acquisition_date: date) -> int:
    """令和8年4月1日以後の取得は40万円未満、それ以前は30万円未満"""
    return 400_000 if acquisition_date >= date(2026, 4, 1) else 300_000


def validate_small_business_assets(assets: list[dict], target_year: int) -> None:
    """少額減価償却資産の単体上限（30万/40万）および年間合計300万円上限を検証"""
    annual_total = 0
    for a in assets:
        if a["method"] != "SMALL_BUSINESS":
            continue
        acq_date = date.fromisoformat(a["acquisition_date"])
        srv_date = date.fromisoformat(a["service_start_date"])
        limit = get_small_business_limit(acq_date)
        if a["acquisition_cost"] >= limit:
            raise ValueError(
                f"資産「{a['name']}」の取得価額({a['acquisition_cost']:,}円)は、"
                f"取得日({acq_date})時点の上限({limit:,}円未満)を超えています。"
            )
        if srv_date.year == target_year:
            annual_total += a["acquisition_cost"]

    if annual_total > 3_000_000:
        raise ValueError(
            f"{target_year}年分の少額減価償却資産の合計取得価額が{annual_total:,}円となり、"
            "年間上限の300万円を超過しています。"
        )


def calc_service_months(service_start_date: date, target_year: int) -> int:
    """対象年における事業供用月数を計算（1ヶ月未満の端数は1ヶ月として切り上げ）"""
    if service_start_date.year > target_year:
        return 0
    if service_start_date.year < target_year:
        return 12
    # 取得年（事業供用開始年）は開始月から12月までの月数（月単位切り上げ）
    return 12 - service_start_date.month + 1


def calculate_depreciation(
    acquisition_cost: int,
    useful_life: int,
    service_start_date: date,
    target_year: int,
    method: str,  # 'STRAIGHT' (定額法), 'LUMP_SUM' (一括償却3年), 'SMALL_BUSINESS' (少額特例)
    business_use_ratio: float = 1.0,  # 0.0 ~ 1.0
    accumulated_depreciation: int = 0,  # 前期末までの償却累計額
) -> dict:
    """
    青色申告決算書（3ページ目：減価償却費の計算）の項目を正確に算出する
    """
    months = calc_service_months(service_start_date, target_year)
    if months == 0:
        return {
            "ordinary_depreciation": 0,
            "deductible_expense": 0,
            "ending_book_value": acquisition_cost,
            "rate": Decimal("0.000"),
            "months": 0,
        }

    # 期首未償却残高
    beginning_book_value = acquisition_cost - accumulated_depreciation
    if beginning_book_value <= 1 and method == "STRAIGHT":
        return {
            "ordinary_depreciation": 0,
            "deductible_expense": 0,
            "ending_book_value": beginning_book_value,
            "rate": get_straight_line_rate(useful_life),
            "months": 12,
        }

    # 1. 少額減価償却資産の特例（取得価額が上限未満・初年度全額経費）
    if method == "SMALL_BUSINESS":
        if service_start_date.year != target_year:
            ordinary_dep = 0
        else:
            ordinary_dep = acquisition_cost
        rate = Decimal("1.000")
        ending_book_value = 0

    # 2. 一括償却資産（20万円未満・3年均等償却・月割なし・備忘価額0円）
    elif method == "LUMP_SUM":
        elapsed_years = target_year - service_start_date.year
        if elapsed_years < 0 or elapsed_years >= 3:
            ordinary_dep = 0
        elif elapsed_years == 2:
            # 3年目は端数調整して残額すべてを償却（最終残高0円）
            ordinary_dep = beginning_book_value
        else:
            ordinary_dep = math.floor(acquisition_cost / 3)
        rate = Decimal("0.333")
        ending_book_value = beginning_book_value - ordinary_dep

    # 3. 通常の定額法（備忘価額1円残し）
    elif method == "STRAIGHT":
        rate = get_straight_line_rate(useful_life)
        # 定額法：取得価額 × 償却率 × 供用月数 / 12（1円未満切り捨て）
        raw_dep = (
            Decimal(str(acquisition_cost))
            * rate
            * Decimal(str(months))
            / Decimal("12")
        )
        ordinary_dep = int(raw_dep.quantize(Decimal("1"), rounding=ROUND_FLOOR))

        # 最終年の端数処理（未償却残高が1円を下回らないよう調整）
        if beginning_book_value - ordinary_dep <= 1:
            ordinary_dep = max(0, beginning_book_value - 1)

        ending_book_value = beginning_book_value - ordinary_dep
    else:
        raise ValueError(f"未知の償却方法です: {method}")

    # 本年分の必要経費算入額（普通償却費 × 事業専用割合、1円未満切り捨て）
    deductible_expense = int(
        (Decimal(str(ordinary_dep)) * Decimal(str(business_use_ratio))).quantize(
            Decimal("1"), rounding=ROUND_FLOOR
        )
    )

    return {
        "ordinary_depreciation": ordinary_dep,       # 本年分の普通償却費（決算書3ページ目）
        "deductible_expense": deductible_expense,     # 本年分の必要経費算入額（損益計算書へ転記）
        "ending_book_value": ending_book_value,       # 期末残高（未償却残高）
        "rate": rate,                                 # 償却率
        "months": months,                             # 本年中の償却期間（月数）
    }
