"""FBS XLSX downloads. Only public, explicitly selected order fields leave the server."""
import io
import re
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape

from orders_sync import BJ


# key, heading, width, optional Excel number format (text is the default)
GROUPS = {
    "订单与商品": (
        ("owner", "订单主体", 18), ("store_name", "店铺", 23), ("store_group", "店铺分组", 13),
        ("order_id", "WB 订单号", 24), ("created_at", "下单时间（北京）", 23),
        ("article", "货号", 32), ("nm_id", "WB 商品编号", 19), ("chrt_id", "WB 规格 ID", 19),
        ("warehouse_name", "出库仓库", 24), ("warehouse_id", "仓库 ID", 16),
        ("lifecycleLabel", "订单状态", 15), ("product_url", "WB 商品链接", 46), ("image_url", "商品图片链接", 44),
    ),
    "采购与快递": (
        ("purchase_status", "1688 采购状态", 18), ("purchase_time", "采购付款时间（北京）", 25),
        ("purchase_url", "采购链接", 46), ("spec", "采购规格", 38), ("quantity", "采购数量", 13, "integer"),
        ("purchase_number", "采购单号", 27), ("carrier", "快递公司", 19), ("tracking", "采购快递单号", 29),
        ("shipped_at", "厂家发货时间（北京）", 25), ("note", "备注", 32), ("sheet_status", "飞书导入状态", 16),
    ),
    "售价与成本": (
        ("seller_price", "卖家售价（元）", 17, "money"), ("order_amount", "订单折算额", 16, "money"),
        ("currency", "折算币种", 12), ("goods", "1688 货款（元）", 18, "money"),
        ("freight", "国内快递费（元）", 19, "money"), ("cost", "采购成本（含运费，元）", 24, "money"),
        ("catalog_cost", "商品预填采购成本（含运费，元）", 30, "money"),
        ("ratio", "成本占比", 15, "percent"), ("warning", "成本状态", 14),
    ),
    "预计利润": (
        ("profit_amount", "预计利润（元）", 18, "money"), ("profit_label", "利润计算状态", 26),
        ("profit_rate", "佣金率", 14, "percent"), ("profit_commission", "佣金（元）", 16, "money"),
        ("profit_shipping", "WB 运费（元）", 16, "money"),
        ("profit_rate_source", "佣金依据", 32), ("profit_shipping_source", "运费依据", 32),
    ),
    "飞书核对": (
        ("review_row", "飞书位置（上次核对）", 30), ("review_fields", "待核对字段", 20),
        ("review_sheet", "飞书原值", 45), ("review_local", "工作台记录", 45),
    ),
}
COLUMNS = {col[0]: col for group in GROUPS.values() for col in group}
DEFAULT = ("store_name", "order_id", "created_at", "article", "nm_id", "warehouse_name",
           "purchase_status", "purchase_url", "spec", "quantity", "purchase_number", "carrier",
           "tracking", "note", "seller_price", "freight", "cost")
LOGISTICS = ("store_name", "order_id", "article", "warehouse_name", "purchase_time", "spec",
             "quantity", "purchase_number", "carrier", "tracking", "shipped_at", "note")
REVIEW = ("store_name","order_id","article","created_at","lifecycleLabel","purchase_status",
          "purchase_number","review_row","review_fields","review_sheet","review_local")
STATUS = {"draft":"待采购", "creating":"建单中", "unpaid":"待付款", "paying":"付款核实中", "unknown":"待核实",
          "paid":"已付款", "shipped":"已发货", "closed":"已关闭", "refunded":"已退款", "finished":"已完成"}


def options():
    return {"groups": [{"title":name, "fields":[[k, label] for k, label, *_ in group]}
                       for name, group in GROUPS.items()], "common":DEFAULT, "logistics":LOGISTICS, "review":REVIEW}


def columns(keys):
    if (not isinstance(keys, list) or not keys or len(keys) > len(COLUMNS)
            or any(not isinstance(k, str) or k not in COLUMNS for k in keys) or len(set(keys)) != len(keys)):
        raise ValueError("请选择至少一项有效的导出字段，不能重复。")
    return [COLUMNS[k] for k in keys]


def values(row, owners, shipment_date=None):
    profit = row.get("profit") or {}
    p = row["purchase"]
    review = p.get("sheetReview") or {}
    fields = review.get("fields",[])
    location = ("老店铺" if review.get("group")=="old" else "新店铺") + " " + review.get("month","")
    parcels = p["tracking"]
    if shipment_date:
        parcels = [x for x in parcels if x.get("shippedAt","")[:10] == shipment_date]
        if not parcels:
            return None
    owner = row.get("owner_agent_id")
    warehouse = row.get("warehouse_name") or ("仓库 #" + row["warehouse_id"] if row.get("warehouse_id") else "")
    paid = datetime.fromtimestamp(p["payAt"], BJ).strftime("%Y-%m-%d %H:%M:%S") if p.get("payAt") else ""
    return dict(row, owner=owners.get(owner, "代理 #" + str(owner)) if owner else "主账户",
                profit_amount=profit.get("amount"), profit_label=(profit.get("label") or "") +
                    (" · 预填成本" if row.get("using_catalog_cost") and profit.get("amount") is not None else ""),
                warning=row["warning"] + (" · 预填成本" if row.get("using_catalog_cost") else ""),
                profit_rate=profit.get("rate"), profit_commission=profit.get("commission"),
                profit_shipping=profit.get("shipping"),
                profit_rate_source=(profit.get("rateSource","")+" "+profit.get("rateDay","")).strip(),
                profit_shipping_source=(profit.get("shippingSource","")+" "+profit.get("shippingDay","")).strip(),
                store_group="老店铺" if row["store_group"] == "old" else "新店铺",
                created_at=row["created_at"][:19].replace("T", " "), warehouse_name=warehouse,
                product_url="https://www.wildberries.ru/catalog/" + row["nm_id"] + "/detail.aspx"
                            if row["nm_id"].isdigit() else "",
                cost=None if row["cost_invalid"] else row["cost"],
                purchase_status="待重新采购" if p["history"] and p["status"] == "draft" else STATUS.get(p["status"], "待核实"),
                purchase_time=paid, purchase_url=p["url"], spec=p["spec"],
                quantity=p["quantity"] if p["spec"] or p["url"] else None, purchase_number=p["number"],
                carrier="\n".join(x.get("company", "") or "" for x in parcels),
                review_row=location+" 第 "+str(review["row"])+" 行" if fields else "",
                review_fields="\n".join(f["label"] for f in fields),
                review_sheet="\n".join(f["sheet"] for f in fields),
                review_local="\n".join(f["local"] for f in fields),
                tracking="\n".join(x["number"] for x in parcels),
                shipped_at="\n".join(x.get("shippedAt","") for x in parcels), freight=p["freight"], goods=p["goods"],
                note=p["note"], sheet_status="已导入" if row["sheet_managed"] else "未导入")


def _letter(n):
    name = ""
    while n:
        n, digit = divmod(n-1, 26)
        name = chr(65+digit) + name
    return name


def _cell(ref, value, kind="text"):
    if value is None or value == "":
        return ""
    if kind in ("money", "percent", "integer"):
        try:
            number = Decimal(str(value))
            if not number.is_finite() or abs(number.adjusted()) > 307:
                return ""
            if kind == "percent":
                number /= 100
            style = {"money": 2, "percent": 3, "integer": 4}[kind]
            return f'<c r="{ref}" s="{style}"><v>{number:f}</v></c>'
        except InvalidOperation:
            return ""
    # Inline strings keep leading zeros, long IDs and formula-like notes as literal text.
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(value))
    if len(text) > 32767:
        raise ValueError("导出字段内容超过 Excel 单元格长度限制，请调整所选字段。")
    text = re.sub(r"_(?=x[0-9A-Fa-f]{4}_)", "_x005F_", text)
    style = 1 if kind == "header" else 0
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml"
MIME = _MIME + ".sheet"


def _parts(z):
    z.writestr("[Content_Types].xml", f'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
      <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
      <Default Extension="xml" ContentType="application/xml"/>
      <Override PartName="/xl/workbook.xml" ContentType="{_MIME}.sheet.main+xml"/>
      <Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_MIME}.worksheet+xml"/>
      <Override PartName="/xl/styles.xml" ContentType="{_MIME}.styles+xml"/></Types>''')
    z.writestr("_rels/.rels", f'''<Relationships xmlns="{_PKG}">
      <Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>''')
    z.writestr("xl/workbook.xml", f'''<workbook xmlns="{_MAIN}" xmlns:r="{_REL}">
      <sheets><sheet name="FBS 订单" sheetId="1" r:id="rId1"/></sheets></workbook>''')
    z.writestr("xl/_rels/workbook.xml.rels", f'''<Relationships xmlns="{_PKG}">
      <Relationship Id="rId1" Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/>
      <Relationship Id="rId2" Type="{_REL}/styles" Target="styles.xml"/></Relationships>''')
    z.writestr("xl/styles.xml", f'''<styleSheet xmlns="{_MAIN}">
      <numFmts count="1"><numFmt numFmtId="164" formatCode="0.00##%"/></numFmts>
      <fonts count="2"><font><sz val="11"/><name val="Microsoft YaHei"/></font>
      <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Microsoft YaHei"/></font></fonts>
      <fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
      <fill><patternFill patternType="solid"><fgColor rgb="FF6D36A8"/><bgColor indexed="64"/></patternFill></fill></fills>
      <borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
      <cellXfs count="5"><xf numFmtId="49" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
      <xf fontId="1" fillId="2" applyFill="1" applyFont="1" applyAlignment="1"><alignment vertical="center"/></xf>
      <xf numFmtId="4" applyNumberFormat="1"/><xf numFmtId="164" applyNumberFormat="1"/><xf numFmtId="1" applyNumberFormat="1"/></cellXfs>
      <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>''')


def workbook(cols, rows):
    """Write one order per row. No temp files, external resources, or formula evaluation."""
    buf = io.BytesIO()
    layout = [(_letter(i), key, label, width, kind[0] if kind else "text")
              for i, (key, label, width, *kind) in enumerate(cols, 1)]
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as z:
        _parts(z)
        with z.open("xl/worksheets/sheet1.xml", "w") as sheet:
            def write(s):
                sheet.write(s.encode("utf-8"))
            write(f'<worksheet xmlns="{_MAIN}"><sheetViews><sheetView workbookViewId="0">'
                  '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                  '</sheetView></sheetViews><sheetFormatPr defaultRowHeight="20"/><cols>')
            for i, (_, _, _, width, _) in enumerate(layout, 1):
                write(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>')
            write('</cols><sheetData><row r="1" ht="28" customHeight="1">')
            write("".join(_cell(col+"1", label, "header") for col, _, label, _, _ in layout) + "</row>")
            n = 1
            for n, row in enumerate(rows, 2):
                if n > 1048576:
                    raise ValueError("超过 Excel 单页行数上限，请分日期导出。")
                write(f'<row r="{n}">' + "".join(_cell(col+str(n), row.get(k), kind)
                      for col, k, _, _, kind in layout) + "</row>")
            if n == 1:
                raise ValueError("当前筛选范围没有可导出的 FBS 订单。")
            write(f'</sheetData><autoFilter ref="A1:{layout[-1][0]}{n}"/></worksheet>')
    return buf.getvalue()
