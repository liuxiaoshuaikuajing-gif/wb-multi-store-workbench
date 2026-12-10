"""Build a searchable bilingual A4 PDF with the Windows TrueType font embedded."""

import ctypes
import io
import os
import struct
import zlib
from pathlib import Path


def _is_windows():
    return os.name == "nt"


def _subset(font, codes):
    # Windows FontSub reads Unicode character codes and returns a standalone TTF.
    if max(codes) > 65535 or len(codes) > 65535:
        return font
    if not _is_windows():
        try:
            from fontTools.subset import Options, Subsetter
            from fontTools.ttLib import TTFont

            tt = TTFont(io.BytesIO(font))
            sub = Subsetter(Options(hinting=False, layout_features=""))
            sub.populate(unicodes=list(codes))
            sub.subset(tt)
            buf = io.BytesIO()
            tt.save(buf)
            return buf.getvalue() or font
        except Exception:
            return font
    ptr, uint, ushort = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ushort
    size, written, output = uint(), uint(), ptr()
    chars = (ushort * len(codes))(*codes)
    crt = ctypes.CDLL("msvcrt")
    create = ctypes.CDLL("fontsub").CreateFontPackage
    create.restype = uint
    create.argtypes = (
        [ctypes.c_char_p, uint, ctypes.POINTER(ptr), ctypes.POINTER(uint), ctypes.POINTER(uint)]
        + [ushort] * 6
        + [ctypes.POINTER(ushort), ushort, ptr, ptr, ptr, ptr]
    )
    crt.free.argtypes = [ptr]
    try:
        result = create(
            font,
            len(font),
            ctypes.byref(output),
            ctypes.byref(size),
            ctypes.byref(written),
            1,
            0,
            0,
            0,
            3,
            1,
            chars,
            len(chars),
            crt.malloc,
            crt.realloc,
            crt.free,
            None,
        )
        return ctypes.string_at(output, written.value) if result == 0 and output and written.value else font
    finally:
        if output:
            crt.free(output)


def _metrics(font, codes):
    def u16(pos):
        return struct.unpack_from(">H", font, pos)[0]

    def u32(pos):
        return struct.unpack_from(">I", font, pos)[0]

    tables = {}
    for i in range(u16(4)):
        tag, _, offset, _ = struct.unpack_from(">4sIII", font, 12 + i * 16)
        tables[tag] = offset
    base = tables[b"cmap"]
    maps = {}
    for i in range(u16(base + 2)):
        platform, enc, off = struct.unpack_from(">HHI", font, base + 4 + i * 8)
        start = base + off
        if platform == 0 or (platform == 3 and enc in (1, 10)):
            maps[u16(start)] = start
    gids = {}
    if 4 in maps:
        t = maps[4]
        n = u16(t + 6) // 2
        for i in range(n):
            end = u16(t + 14 + 2 * i)
            start = u16(t + 16 + 2 * n + 2 * i)
            delta = u16(t + 16 + 4 * n + 2 * i)
            offset_at = t + 16 + 6 * n + 2 * i
            offset = u16(offset_at)
            for value in range(start, end + 1):
                if value in codes:
                    glyph = u16(offset_at + offset + 2 * (value - start)) if offset else value
                    gids[value] = (glyph + delta) % 65536 if glyph else 0
    if 12 in maps:
        t = maps[12]
        for i in range(u32(t + 12)):
            start, end, glyph = struct.unpack_from(">III", font, t + 16 + i * 12)
            for value in range(start, end + 1):
                if value in codes:
                    gids[value] = glyph + value - start
    units = u16(tables[b"head"] + 18)
    nmetrics = u16(tables[b"hhea"] + 34)
    widths = {
        value: round(1000 * u16(tables[b"hmtx"] + 4 * min(gid, nmetrics - 1)) / units)
        for value, gid in gids.items()
        if gid
    }
    return gids, widths


def _stream(data, extra=""):
    packed = zlib.compress(data)
    return (
        "<< /Length {} /Filter /FlateDecode {} >>\nstream\n".format(len(packed), extra).encode("ascii")
        + packed
        + b"\nendstream"
    )


def _candidate_fonts():
    seen = set()
    out = []

    def push(path):
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        if resolved not in seen and path.is_file():
            seen.add(resolved)
            out.append(path)

    env_font = os.environ.get("WB_PDF_FONT", "").strip()
    if env_font:
        push(Path(env_font))
    local_dir = Path(__file__).resolve().parent / "fonts"
    if local_dir.is_dir():
        for p in sorted(local_dir.glob("*.ttf")):
            push(p)
    if _is_windows():
        win_dir = Path(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")
        for fname in ("Deng.ttf", "simhei.ttf"):
            push(win_dir / fname)
    else:
        preferred = []
        others = []
        for root in (Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), Path.home() / ".fonts"):
            if not root.is_dir():
                continue
            for p in root.rglob("*.ttf"):
                low = p.name.lower()
                if any(k in low for k in ("noto", "cjk", "sourcehan", "wqy", "droid", "simhei", "deng", "ukai", "uming")):
                    preferred.append(p)
                else:
                    others.append(p)
        for p in sorted(preferred) + sorted(others):
            push(p)
    return out


def reply_pdf(case_no, nm_id, store_name, body):
    paragraphs = [
        "权利人投诉回复 / Ответ на обращение правообладателя",
        "",
        "店铺 / Продавец — " + str(store_name),
        "案件 / Обращение — " + str(case_no),
        "WB 商品编号 / Артикул WB — " + str(nm_id),
        "",
    ] + body.expandtabs(4).splitlines()
    paragraphs = ["".join(ch for ch in line if ch >= " ") for line in paragraphs]
    codes = {ord(ch) for line in paragraphs for ch in line}
    for path in _candidate_fonts():
        try:
            raw_font = path.read_bytes()
            if raw_font[:4] != b"\x00\x01\x00\x00":
                continue
            font = _subset(raw_font, sorted(codes))
            gids, widths = _metrics(font, codes)
        except Exception:
            continue
        if codes <= widths.keys():
            break
    else:
        raise ValueError("未找到覆盖回复全部字符的 TrueType (.ttf) 字体，请配置 WB_PDF_FONT 或将中文字体放入 fonts/ 目录")
    chars = sorted(codes)
    cids = {value: index for index, value in enumerate(chars, start=1)}
    lines = []
    for paragraph in paragraphs:
        current, width = [], 0
        for ch in paragraph:
            advance = widths[ord(ch)]
            if current and (width + advance) * 11 > 493000:
                lines.append(current)
                current, width = [], 0
            current.append(cids[ord(ch)])
            width += advance
        lines.append(current)
    objects = []

    def add(data):
        objects.append(data.encode("ascii") if isinstance(data, str) else data)
        return len(objects)

    add("<< /Type /Catalog /Pages 2 0 R >>")
    add("")
    add(
        "<< /Type /Font /Subtype /Type0 /BaseFont /ResponseFont /Encoding /Identity-H "
        "/DescendantFonts [4 0 R] /ToUnicode 8 0 R >>"
    )
    add(
        "<< /Type /Font /Subtype /CIDFontType2 /BaseFont /ResponseFont /CIDSystemInfo "
        "<< /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /FontDescriptor 5 0 R "
        "/CIDToGIDMap 7 0 R /W [1 [{}]] >>".format(" ".join(str(widths[k]) for k in chars))
    )
    add(
        "<< /Type /FontDescriptor /FontName /ResponseFont /Flags 4 /FontBBox [-1000 -1000 2000 2000] "
        "/Ascent 1000 /Descent -250 /CapHeight 700 /ItalicAngle 0 /StemV 80 /FontFile2 6 0 R >>"
    )
    add(_stream(font, "/Length1 {}".format(len(font))))
    add(_stream(b"\0\0" + b"".join(struct.pack(">H", gids[k]) for k in chars)))
    cmap = [
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /WBResponseUnicode def /CMapType 2 def",
        "1 begincodespacerange <0000> <ffff> endcodespacerange",
    ]
    for off in range(0, len(chars), 100):
        chunk = chars[off : off + 100]
        cmap.append("{} beginbfchar".format(len(chunk)))
        cmap.extend("<{:04x}> <{}>".format(cids[k], chr(k).encode("utf-16-be").hex()) for k in chunk)
        cmap.append("endbfchar")
    cmap.append("endcmap CMapName currentdict /CMap defineresource pop end end")
    add(_stream("\n".join(cmap).encode("ascii")))
    pages = []
    for pos in range(0, len(lines), 40):
        page = add("")
        pages.append(page)
        ops = ["BT /F1 11 Tf 18 TL 51 784 Td"]
        for line in lines[pos : pos + 40]:
            ops.append("<{}> Tj T*".format("".join("{:04x}".format(cid) for cid in line)))
        content = add(_stream(("\n".join(ops) + "\nET").encode("ascii")))
        objects[page - 1] = (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            "/Resources << /Font << /F1 3 0 R >> >> /Contents {} 0 R >>".format(content)
        ).encode("ascii")
    objects[1] = (
        "<< /Type /Pages /Count {} /Kids [{}] >>".format(
            len(pages), " ".join("{} 0 R".format(p) for p in pages)
        )
    ).encode("ascii")
    pdf = io.BytesIO()
    pdf.write(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(pdf.tell())
        pdf.write("{} 0 obj\n".format(i).encode("ascii") + obj + b"\nendobj\n")
    xref = pdf.tell()
    pdf.write("xref\n0 {}\n0000000000 65535 f \n".format(len(objects) + 1).encode("ascii"))
    for off in offsets:
        pdf.write("{:010d} 00000 n \n".format(off).encode("ascii"))
    pdf.write(
        "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{}\n%%EOF\n".format(len(objects) + 1, xref).encode(
            "ascii"
        )
    )
    return pdf.getvalue()
