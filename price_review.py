"""Read WB price quarantine and compare it with the submitted discount-only change."""

import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import wb_ops


REVIEW_STATES = ("价格审查中", "审查需核对", "审查已结束")
COLUMNS = (
    "nmID",
    "newPrice",
    "oldPrice",
    "newDiscount",
    "oldDiscount",
    "currencyIsoCode4217",
    "priceDiff",
    "sizeID",
    "techSizeName",
)


def is_quarantine(message):
    text = str(message or "").casefold()
    return any(word in text for word in ("quarantine", "карантин", "价格隔离", "价格审查"))


def migrate(c):
    columns = {r[1] for r in c.execute("PRAGMA table_info(discount_items)")}
    for name, definition in (
        ("target_discount", "INTEGER NOT NULL DEFAULT 49"),
        ("baseline", "TEXT"),
        ("review_info", "TEXT"),
        ("review_checked", "INTEGER NOT NULL DEFAULT 0"),
        ("review_evidence", "INTEGER NOT NULL DEFAULT 0"),
        ("review_receipt", "INTEGER NOT NULL DEFAULT 0"),
        ("history_checked", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            c.execute("ALTER TABLE discount_items ADD COLUMN " + name + " " + definition)
    c.create_function("is_quarantine", 1, is_quarantine)
    c.execute(
        """UPDATE discount_items SET state='价格审查中',review_evidence=1,next_at=0
                 WHERE state='折扣失败' AND is_quarantine(detail)"""
    )
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='listings'").fetchone():
        c.execute(
            """INSERT OR IGNORE INTO discount_items(store_id,nm,vendor,day,state,task,detail,updated,review_evidence)
                     SELECT store_id,nm,vendor,'','价格审查中',task,detail,updated,1
                     FROM listings WHERE nm IS NOT NULL AND stage='折扣失败' AND is_quarantine(detail)
                     ORDER BY updated DESC"""
        )
    c.execute(
        """INSERT OR IGNORE INTO discount_rules(store_id,enabled,prefixes,run_time,first_day)
                 SELECT DISTINCT store_id,0,'[]','10:00','' FROM discount_items WHERE review_evidence=1"""
    )


def quarantine(store, ids):
    ids = set(ids)
    matches, seen = {}, set()
    variants = {}
    offset, limit = 0, 1000
    while True:
        response = wb_ops.wb(store, "prices", f"/api/v2/quarantine/goods?limit={limit}&offset={offset}")
        if not isinstance(response, dict) or response.get("error") or response.get("errorText"):
            raise ValueError("WB 返回了价格审查查询错误。")
        if "data" in response and response["data"] is None and response.get("error") is False:
            return matches
        data = response.get("data")
        rows = data.get("quarantineGoods") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError("WB 未返回有效的价格审查清单。")
        page_ids = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("WB 价格审查清单中的商品格式无效。")
            nm = row.get("nmID")
            if type(nm) is not int or nm <= 0:
                raise ValueError("WB 价格审查清单中商品编号无效。")
            page_ids.append((nm, row.get("sizeID")))
            if nm in ids:
                result = matches.setdefault(nm, {field: row.get(field) for field in COLUMNS})
                economic_fields = (
                    "oldPrice",
                    "newPrice",
                    "oldDiscount",
                    "newDiscount",
                    "currencyIsoCode4217",
                    "priceDiff",
                )
                if "newPrice" not in row or any(
                    result[field] != row.get(field) for field in economic_fields
                ):
                    result["ambiguous"] = True
                sizes = variants.setdefault(nm, set())
                sizes.add((row.get("sizeID"), row.get("techSizeName")))
                result["sizeCount"] = len(sizes)
        if len(rows) < limit:
            return matches
        marker = tuple(page_ids)
        if marker in seen:
            raise ValueError("WB 价格审查分页重复，等待下一轮核查。")
        seen.add(marker)
        offset += len(rows)


def nonnegative(raw):
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() and value >= 0 else None


def positive(raw):
    value = nonnegative(raw)
    return value if value is not None and value > 0 else None


def base_prices(price):
    sizes = (price or {}).get("sizes")
    if not isinstance(sizes, list) or not sizes:
        return []
    values = [positive(s.get("price")) for s in sizes if isinstance(s, dict)]
    if None in values or len(values) != len(sizes):
        return []
    return sorted(set(values))


def baseline(price):
    return json.dumps(
        {
            "prices": [str(p) for p in base_prices(price)],
            "currency": price.get("currencyIsoCode4217"),
            "discount": price["discount"],
            "sizePrices": size_prices(price),
        }
    )


def size_prices(price):
    return {
        str(s["sizeID"]): str(positive(s["price"]).normalize())
        for s in price.get("sizes", [])
        if isinstance(s, dict) and s.get("sizeID") is not None and positive(s.get("price")) is not None
    }


def current_price_problem(price, discount, currency="CNY"):
    """Validate the currency, base prices and available net prices for every size."""
    if (
        not isinstance(price, dict)
        or type(discount) is not int
        or not 0 <= discount <= 100
        or type(price.get("discount")) is not int
        or price["discount"] != discount
    ):
        return "WB 现行卖家折扣数据无效。"
    label = "人民币" if currency == "CNY" else str(currency or "")
    if not currency or price.get("currencyIsoCode4217") != currency or not base_prices(price):
        return f"现行折扣为 {discount}%，WB 未提供完整的{label}原价。"
    for size in price["sizes"]:
        if size.get("discountedPrice") is not None:
            expected_net = (positive(size["price"]) * (100 - discount) / 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if nonnegative(size["discountedPrice"]) != expected_net:
                return f"现行折扣为 {discount}%，WB 返回的折后售价与{label}原价计算结果有差异。"
    return ""


def observed(row, price, pending_gone=False):
    target = row["target_discount"]
    before = json.loads(row["baseline"] or "{}")
    previous = json.loads(row["review_info"] or "{}")
    detail = "隔离清单已无此商品，" if pending_gone else ""
    if target not in (25, 49) or price.get("discount") != target:
        return "审查需核对", detail + "WB 现行折扣与本次提交目标不一致。"
    if price.get("vendorCode") != row["vendor"] or price.get("nmID") != row["nm"]:
        return "审查需核对", detail + "价格目录中的商品编号或货号与本次任务不一致。"
    problem = current_price_problem(price, target)
    if problem:
        return "审查需核对", detail + problem
    amounts = base_prices(price)
    if before:
        expected = [positive(x) for x in before.get("prices", [])]
        if (
            before.get("currency") != "CNY"
            or not expected
            or amounts != expected
            or (before.get("sizePrices") and before["sizePrices"] != size_prices(price))
        ):
            return "审查需核对", detail + f"现行折扣为 {target}%，原价或币种与提交时不一致。"
        state = "阶段折扣已生效" if target == 25 else "已生效"
        return state, detail + f"现行价格目录已核对该货号的人民币原价和 {target}% 折扣。"
    if target == 25:
        return "审查需核对", detail + "缺少本次阶段折扣提交时的人民币原价。"
    if previous.get("verifiedPrice"):
        if amounts != [positive(previous.get("verifiedPrice"))]:
            return "审查需核对", detail + "现行折扣为 49%，原价与 WB 审查记录不一致。"
    return "已生效", detail + "已实测该货号现行人民币卖家折扣为 49%。历史记录缺少提交时的原价。"


def classify(row, price, pending, verified_task):
    """Return a state and displayed evidence without making any external change."""
    before = json.loads(row["baseline"] or "{}")
    previous = json.loads(row["review_info"] or "{}")
    target = row["target_discount"]
    identity = price and price.get("vendorCode") == row["vendor"] and price.get("nmID") == row["nm"]
    if pending:
        record = dict(pending, active=True, matchesIntent=False)
        old, proposed = positive(record["oldPrice"]), positive(record["newPrice"])
        discount = record["oldDiscount"]
        delta_checked = False
        if old and type(discount) is int and 0 <= discount <= 100 and record["newDiscount"] == target:
            try:
                delta = Decimal(str(record.get("priceDiff")))
            except InvalidOperation:
                delta = None
            delta_checked = delta == old * (discount - target) / 100
            if record["newPrice"] is None and delta_checked:
                proposed = old
        record["effectiveNewBase"] = (
            record["oldPrice"] if proposed is not None and proposed == old else record["newPrice"]
        )
        amounts = base_prices(price)
        same_change = (
            identity
            and verified_task
            and target in (25, 49)
            and (target == 49 or before)
            and not record.get("ambiguous")
            and record["currencyIsoCode4217"] == price.get("currencyIsoCode4217") == "CNY"
            and old is not None
            and proposed == old
            and amounts == [old]
            and not current_price_problem(price, discount)
            and (record.get("priceDiff") is None or delta_checked)
            and record["newDiscount"] == target
            and record["oldDiscount"] == price.get("discount")
            and type(record["oldDiscount"]) is int
            and 0 <= record["oldDiscount"] <= 100
        )
        if before:
            same_change = (
                same_change
                and before.get("currency") == "CNY"
                and [positive(x) for x in before.get("prices", [])] == [old]
                and (not before.get("sizePrices") or before["sizePrices"] == size_prices(price))
                and before.get("discount") == record["oldDiscount"]
            )
        if same_change:
            record["matchesIntent"] = True
            record["verifiedPrice"] = str(proposed)
            return (
                "价格审查中",
                f"WB 正在隔离此商品的 {target}% 折扣。请在该店核对商品、新旧原价和折后价后应用。",
                record,
            )
        return (
            "审查需核对",
            "该商品存在隔离记录，但任务、卖家货号、人民币原价或目标折扣未能全部对应。",
            record,
        )

    record = dict(previous, active=False, matchesIntent=False)
    if not identity:
        return "审查需核对", "隔离清单已无此商品，现行价格目录尚未核准原店铺货号。", record
    if price.get("discount") == target:
        state, detail = observed(row, price, pending_gone=True)
        return state, detail, record
    problem = current_price_problem(price, price.get("discount"))
    if problem:
        return "审查需核对", "隔离清单已无此商品，" + problem, record
    return (
        "审查已结束",
        f"WB 隔离清单已无此商品，现行折扣与本次目标 {target}% 不一致，工作台将继续回查。",
        record,
    )
