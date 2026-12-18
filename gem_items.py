#!/usr/bin/env python3
"""
Exact per-product quantities for bundled GeM bids.

GeM's search API only gives a bid-wide total quantity. For a bundled bid
("Desktop, MFP, Barcode Scanner") that total mixes computers with printers,
UPS units and so on. The real per-item quantities are only in the bid PDF
(showbidDocument/<id>), so this script downloads the PDF of every bundled bid
that is still on the dashboard, reads the item list, and caches the result in
bid_items.json. build_dashboard.py then shows exact desktop / laptop /
all-in-one / workstation / server counts.

Pure standard library: includes a small PDF text extractor that handles the
wkhtmltopdf/Qt PDFs GeM generates (Flate streams, Identity-H CID fonts with
ToUnicode maps). Not a general PDF reader.

    python gem_items.py            # read PDFs saved by hand (no downloads)
    python gem_items.py --test FILE.pdf   # print extracted text + items
Env:
    GEM_PDF_AUTO (default 0)   1 = also download PDFs from GeM. Off since
                               18-Dec-2026: GeM answers every scripted
                               download with a captcha page, so trying only
                               wasted ~1-2 minutes per run.
    GEM_PDF_MAX (default 400)  max PDFs per run
    GEM_PDF_DELAY (default 0.6) seconds between downloads
    GEM_PDF_BUDGET (default 0 = none) stop after this many seconds

Manual PDFs: when GeM answers downloads with a captcha page ("not a PDF"),
open the bid links in a browser and save the PDFs (Ctrl+S), either into the
pdfs/ folder (any file name) or simply into Downloads - GeM's own file name,
GeM-Bidding-*.pdf, is picked up from there (GEM_PDF_DOWNLOADS overrides the
folder). The next run reads each PDF, matches it to its bid by the
"Bid Number" printed inside it, and moves it to pdfs/done/.
pdfs/needed.html lists the open bundled bids that still need a PDF.
"""

import csv
import json
import os
import re
import sys
import time
import urllib.request
import zlib
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gem_bids_scraper as S  # noqa: E402
import gem_state  # noqa: E402
import gem_districts  # noqa: E402

CACHE_PATH = os.path.join(HERE, "bid_items.json")
PARSER_VERSION = 3          # bump to re-read every cached PDF after a parser change
KINDS = ["Desktop", "Laptop", "All-in-One", "Workstation", "Server"]


# --------------------------------------------------------------------------
# PDF text extraction (stdlib only)
# --------------------------------------------------------------------------

def _objects(data):
    objs = {}
    marks = [(m.start(), m.end(), int(m.group(1)))
             for m in re.finditer(rb"(\d+)\s+\d+\s+obj\b", data)]
    for k, (s, e, num) in enumerate(marks):
        end = data.find(b"endobj", e)
        if end < 0:
            end = marks[k + 1][0] if k + 1 < len(marks) else len(data)
        body = data[e:end]
        stream = None
        si = body.find(b"stream")
        if si >= 0 and body[:si].rstrip().endswith(b">>"):
            head = body[:si]
            raw = body[si + 6:]
            if raw[:2] == b"\r\n":
                raw = raw[2:]
            elif raw[:1] in (b"\n", b"\r"):
                raw = raw[1:]
            ei = raw.rfind(b"endstream")
            if ei >= 0:
                raw = raw[:ei]
            if b"/FlateDecode" in head:
                try:
                    raw = zlib.decompressobj().decompress(raw)
                except zlib.error:
                    raw = b""
            elif b"/Filter" in head:
                raw = b""          # images etc. - not needed
            body, stream = head, raw
        objs[num] = (body, stream)
    return objs


def _ref(body, key):
    m = re.search(rb"/" + key + rb"\s+(\d+)\s+\d+\s+R", body)
    return int(m.group(1)) if m else None


def _cmap(stream):
    m = {}
    for blk in re.findall(rb"beginbfchar(.*?)endbfchar", stream, re.S):
        for a, b in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
            m[int(a, 16)] = bytes.fromhex(b.decode()).decode("utf-16-be", "ignore")
    for blk in re.findall(rb"beginbfrange(.*?)endbfrange", stream, re.S):
        for a, b, rest in re.findall(
                rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])", blk):
            lo, hi = int(a, 16), int(b, 16)
            if rest.startswith(b"["):
                for i, h in enumerate(re.findall(rb"<([0-9A-Fa-f]+)>", rest)):
                    m[lo + i] = bytes.fromhex(h.decode()).decode("utf-16-be", "ignore")
            else:
                base = bytes.fromhex(rest[1:-1].decode())
                start = int.from_bytes(base, "big")
                for i in range(hi - lo + 1):
                    v = (start + i).to_bytes(len(base), "big")
                    m[lo + i] = v.decode("utf-16-be", "ignore")
    return m


def _mul(a, b):
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5])


_TOK = re.compile(rb"<([0-9A-Fa-f\s]*)>|\(((?:\\.|[^\\)])*)\)|/([^\s/\[\]()<>{}%]+)"
                  rb"|([-+]?(?:\d+\.?\d*|\.\d+))|([A-Za-z'\"*][A-Za-z0-9*]*)|(\[)|(\])", re.S)


def _page_glyphs(content, fonts):
    """Run a content stream; return glyphs as (x, y, size, adv, char)."""
    out = []
    ctm = (1, 0, 0, 1, 0, 0)
    stack = []
    tm = tlm = (1, 0, 0, 1, 0, 0)
    font, fsize = None, 12.0
    ops = []
    arr = None
    last = None                       # index of previous glyph in this run
    for m in _TOK.finditer(content):
        hx, lit, name, num, op, lb, rb = m.groups()
        if lb is not None:
            arr = []
            continue
        if rb is not None:
            ops.append(("arr", arr or []))
            arr = None
            continue
        if hx is not None:
            v = ("hex", re.sub(rb"\s", b"", hx))
        elif lit is not None:
            v = ("lit", lit)
        elif name is not None:
            v = ("name", name.decode("latin1"))
        elif num is not None:
            v = ("num", float(num))
        else:
            v = None
        if v is not None:
            (arr if arr is not None else ops).append(v)
            continue
        o = op.decode("latin1")
        nums = [x[1] for x in ops if x[0] == "num"]
        if o == "q":
            stack.append(ctm)
        elif o == "Q":
            ctm = stack.pop() if stack else (1, 0, 0, 1, 0, 0)
        elif o == "cm" and len(nums) >= 6:
            ctm = _mul(tuple(nums[-6:]), ctm)
        elif o == "BT":
            tm = tlm = (1, 0, 0, 1, 0, 0)
            last = None
        elif o == "Tf" and ops:
            nm = [x[1] for x in ops if x[0] == "name"]
            font = fonts.get(nm[-1]) if nm else None
            fsize = nums[-1] if nums else fsize
        elif o == "Tm" and len(nums) >= 6:
            tm = tlm = tuple(nums[-6:])
            last = None
        elif o in ("Td", "TD") and len(nums) >= 2:
            tlm = _mul((1, 0, 0, 1, nums[-2], nums[-1]), tlm)
            tm = tlm
        elif o == "T*":
            tlm = _mul((1, 0, 0, 1, 0, -fsize * 1.2), tlm)
            tm = tlm
            last = None
        elif o in ("Tj", "TJ", "'", '"'):
            strs = []
            for x in ops:
                if x[0] in ("hex", "lit"):
                    strs.append(x)
                elif x[0] == "arr":
                    strs += [y for y in x[1] if y[0] in ("hex", "lit")]
            full = _mul(tm, ctm)
            scale = (full[2] ** 2 + full[3] ** 2) ** 0.5 or 1.0
            size = fsize * scale
            x, y = full[4], full[5]
            for kind, s in strs:
                if kind == "hex":
                    codes = [int(s[i:i + 4], 16) for i in range(0, len(s), 4)]
                else:
                    codes = list(s)
                for c in codes:
                    ch = font.get(c, "") if font is not None else ""
                    if last is not None:
                        px, py, psz, padv, pch = out[last]
                        if padv is None and abs(py - y) < 0.3 * size and 0 < x - px < 1.5 * size:
                            out[last] = (px, py, psz, x - px, pch)
                    out.append((x, y, size, None, ch))
                    last = len(out) - 1
                    x += 0.55 * size      # only matters for multi-glyph strings
        ops = []
    return out


def pdf_text(data):
    """Plain-text rendering of a GeM bid PDF, roughly like pdftotext -layout."""
    objs = _objects(data)
    font_maps = {}

    def fonts_for(res_body):
        fm = re.search(rb"/Font\s*<<(.*?)>>", res_body, re.S)
        if not fm:
            r = _ref(res_body, b"Font")
            if r and r in objs:
                fm = re.search(rb"<<(.*)>>", objs[r][0], re.S)
        out = {}
        if fm:
            for nm, num in re.findall(rb"/([^\s/]+)\s+(\d+)\s+\d+\s+R", fm.group(1)):
                num = int(num)
                if num not in font_maps:
                    tu = _ref(objs.get(num, (b"", None))[0], b"ToUnicode")
                    st = objs.get(tu, (b"", None))[1] if tu else None
                    font_maps[num] = _cmap(st) if st else {}
                out[nm.decode("latin1")] = font_maps[num]
        return out

    # page order via the Pages tree
    trailer = data[data.rfind(b"trailer"):]
    root = _ref(trailer, b"Root")
    pages = []

    def walk(num, depth=0):
        if num not in objs or depth > 20:
            return
        body = objs[num][0]
        if re.search(rb"/Type\s*/Pages\b", body):
            km = re.search(rb"/Kids\s*\[(.*?)\]", body, re.S)
            for k in re.findall(rb"(\d+)\s+\d+\s+R", km.group(1) if km else b""):
                walk(int(k), depth + 1)
        elif re.search(rb"/Type\s*/Page\b", body):
            pages.append(num)

    if root and root in objs:
        walk(_ref(objs[root][0], b"Pages"))
    if not pages:
        pages = sorted(n for n, (b, _) in objs.items() if re.search(rb"/Type\s*/Page\b", b))

    lines_out = []
    for p in pages:
        body = objs[p][0]
        rm = re.search(rb"/Resources\s*(<<.*>>)", body, re.S)
        rr = _ref(body, b"Resources")
        res = rm.group(1) if rm else (objs.get(rr, (b"", None))[0] if rr else b"")
        fonts = fonts_for(res)
        cm = re.search(rb"/Contents\s*\[(.*?)\]", body, re.S)
        refs = ([int(x) for x in re.findall(rb"(\d+)\s+\d+\s+R", cm.group(1))] if cm
                else [_ref(body, b"Contents")])
        content = b"\n".join(objs.get(r, (b"", b""))[1] or b"" for r in refs if r)
        glyphs = [g for g in _page_glyphs(content, fonts) if g[4]]
        if not glyphs:
            continue
        left = min(g[0] for g in glyphs)
        glyphs.sort(key=lambda g: (-g[1], g[0]))
        rows, cur, cy = [], [], None
        for g in glyphs:
            if cy is not None and abs(g[1] - cy) > 0.45 * g[2]:
                rows.append(cur)
                cur = []
            if not cur:
                cy = g[1]
            cur.append(g)
        if cur:
            rows.append(cur)
        for row in rows:
            row.sort(key=lambda g: g[0])
            s = " " * max(0, int(round((row[0][0] - left) / 4.5)))
            prev = None
            for g in row:
                if prev is not None:
                    adv = prev[3] if prev[3] is not None else 0.55 * prev[2]
                    gap = g[0] - (prev[0] + adv)
                    if gap > 1.2 * g[2]:
                        s += " " * max(2, int(round(gap / (0.5 * g[2]))))
                    elif gap > 0.2 * g[2] and not s.endswith(" "):
                        s += " "
                s += g[4]
                prev = g
            lines_out.append(s.rstrip())
        lines_out.append("")
    return "\n".join(lines_out)


# --------------------------------------------------------------------------
# Item list parser
# --------------------------------------------------------------------------

_UNITS = (r"pieces?|units?|sets?|box(?:es)?|nos?\.?|numbers?|pairs?|lots?|each|kits?|"
          r"packs?|meters?|mtrs?")
_HDR = re.compile(r"^(.*?)\s*\(\s*(\d+)\s*(" + _UNITS + r")\s*\)\s*(\(\s*Under PAC\s*\))?\s*$", re.I)
_DEV = re.compile(r"[ऀ-ॿ]")
# consignee row: S.No, [officer / address], quantity, delivery days. The
# address cell can run right up to the quantity with a single space.
_ROW = re.compile(r"^\s{0,4}(\d{1,3})(?:\s{2,}.*?\S)?\s+(\d+)\s{2,}(\d+)\s*$")
# the item-section heading, e.g. "तकनीकी विशिष्टियाँ /Technical Specifications";
# NOT spec-table rows or prose that merely mention technical specifications
_TS = re.compile(r"/\s*Technical Specifications\s*$|^\s*Technical Specifications\s*$")
_ADDL = re.compile(r"Additional Specification Parameters", re.I)


# Processor rows of an item's spec table, e.g.
#   "                        Processor Number             AMD Ryzen 3 5300G, Intel Core i3 12100"
#   "                                                          Or higher"          <- wrapped value
# GeM catalogue items use "Processor Number" / "Base Processor Number" /
# "Higher Processor Number"; custom (BOQ) items fall back to any "Processor ..." row.
_PNUM = re.compile(r"^\s*(?:\S.*?\s{2,})?((?:base\s+|higher\s+)?processor\s+(?:number|no\.?)"
                   r"(?:\s+supplied)?)\s{2,}(\S.*?)\s*$", re.I)
_PANY = re.compile(r"^\s{0,40}(?:\S.*?\s{2,})?(processor(?:\s*[-–(]?\s*(?:make|description|name|series|"
                   r"generation|intel|amd)\)?)?)\s{2,}(\S.*?)\s*$", re.I)
_PNOISE = re.compile(r"^\s*$|^\s*\d+\s*/\s*\d+\s*$|[ऀ-ॿ]|Allowed Values|Speci(?:fi|ﬁ)cation\s*$")
AMD_RE = re.compile(r"\bAMD\b|Ryzen|EPYC|Athlon|Threadripper|Opteron", re.I)


def _indent(s):
    return len(s) - len(s.lstrip(" "))


_ADDL = re.compile(r"Additional Specification Parameters")
_ADDL_END = re.compile(r"Bidders offering must also comply")
_ADDL_HDR = re.compile(r"^\s*(Specification Parameter|Name)\s*$|Allowed Values")
_ADDL_CPU = re.compile(r"^(processor|processer|cpu)\b", re.I)


def _addl_processor(lines):
    """'Processor' rows of the buyer's "Additional Specification Parameters"
    table. There the label sits on the middle line of its cell, so a cell's
    value lines are split evenly above and below the label line."""
    toks = []                                   # ('L', label, value) / ('V', value)
    for s in lines:
        if _ADDL_END.search(s):
            break
        if _PNOISE.search(s) or _ADDL_HDR.search(s):
            continue
        if _indent(s) >= 28:
            toks.append(("V", s.strip()))
        else:
            parts = re.split(r"\s{2,}", s.strip(), 1)
            toks.append(("L", parts[0], parts[1] if len(parts) > 1 else ""))
    out, below = [], 0
    labels = [k for k, t in enumerate(toks) if t[0] == "L"]
    prev = None
    for k in labels:
        gap = [t[1] for t in toks[(prev + 1 if prev is not None else 0):k]]
        if prev is not None:
            mine = gap[:below]
            if _ADDL_CPU.match(toks[prev][1]):
                out[-1] += mine
            gap = gap[below:]
        above = gap
        cell = above + ([toks[k][2]] if toks[k][2] else [])
        below = len(above)
        if _ADDL_CPU.match(toks[k][1]):
            out.append(cell)
        prev = k
    if prev is not None and _ADDL_CPU.match(toks[prev][1]):
        out[-1] += [t[1] for t in toks[prev + 1:]][:below]
    return [" ".join(v) for v in out if v]


def processor_text(lines):
    """Processor requirement of one item's spec section ('' if none), wrapped
    values and page breaks joined: 'Processor Number: AMD Ryzen 3 5300G, ...'.
    Buyer-added "Additional Specification Parameters" processor rows are
    appended as 'Additional processor: ...'. Only used to flag AMD."""
    a = next((k for k, s in enumerate(lines) if _ADDL.search(s)), len(lines))
    extra = ["Additional processor: " + re.sub(r"(?<=\w)-\s+(?=\w)", "-", v)
             for v in _addl_processor(lines[a + 1:])] if a < len(lines) else []
    lines = lines[:a]
    out = []
    for rx in (_PNUM, _PANY):
        for i, s in enumerate(lines):
            m = rx.match(s)
            if not m:
                continue
            v = [m.group(2)]
            pc, vc = m.start(1), m.start(2)
            for s2 in lines[i + 1:i + 80]:
                if _PNOISE.search(s2):
                    continue            # page footer / repeated table header
                # wrapped value: text only in the value column (a section
                # label such as "Platform" may sit left of the parameter column)
                vb = min(vc - 4, 45)
                if (s2[vb:].strip() and not s2[max(pc - 1, 0):vb].strip()
                        and (pc > 1 or not s2[:vb].strip())):
                    v.append(s2[vb:].strip() if pc > 1 else s2.strip())
                    continue
                break
            val = re.sub(r"(?<=\w)-\s+(?=\w)", "-", " ".join(v))
            out.append("{}: {}".format(re.sub(r"\s+", " ", m.group(1)).strip().capitalize(), val))
        if out:
            break
    return " | ".join(out + extra)


def _skip(line):
    s = line.strip()
    return (not s or _DEV.search(s)
            or re.search(r"Local Content|Local Supplier|Class 1|respectively\)|^\d+\s*/\s*\d+$", s)
            or re.match(r"(Bis Required|Make|Model)\b", s)
            or re.search(r"\S\s{3,}\S", s))


def parse_items(txt):
    """Return (total_quantity or None, [(name, qty, [PIN states], [masked cities], amd), ...]);
    amd: 1 processor spec mentions AMD, 0 it does not, None no processor spec."""
    L = txt.replace("\f", "\n").split("\n")
    total = None
    for line in L[:150]:
        m = re.search(r"Total Quantity\s+(\d+)", line)
        if m:
            total = int(m.group(1))
            break
    # a bare "Technical Specifications" line whose previous line is an indented
    # spec-table cell is wrapped table text, not a new item heading
    ts = [i for i, line in enumerate(L) if _TS.search(line)
          and ("/" in line or not (i and L[i - 1].startswith(" " * 10)))]
    items = []
    for k, t in enumerate(ts):
        lo = ts[k - 1] if k else 0
        name, hq, nj = None, None, t
        for j in range(t - 1, max(lo, t - 25), -1):
            s = L[j].strip()
            if _ADDL.search(s):
                continue    # belongs to the previous item's spec sheet
            m = _HDR.match(s)
            if not m and j - 1 > lo and len(s) < 30 and s.endswith(")"):
                # header wrapped onto two lines: "... ( 27" / "pieces )"
                m = _HDR.match(L[j - 1].strip() + " " + s)
                if m and m.group(1):
                    j -= 1
            if m and m.group(1):
                name, hq, nj = m.group(1).strip(), int(m.group(2)), j
                break
        if name is None:
            # custom/BOQ items: the name sits right above the "Local Content ...
            # Class 1 ... Local Supplier respectively)" note; other blocks (e.g.
            # Techno Commercial Criteria) can come between that note and the heading
            start = t - 1
            for j in range(t - 1, max(lo, t - 40), -1):
                if re.search(r"Local Supplier respectively\)", L[j]):
                    start = j - 1
                    break
            for j in range(start, max(lo, t - 45), -1):
                if not _skip(L[j]) and not _ADDL.search(L[j]):
                    name, nj = L[j].strip(), j
                    break
        if name is None:
            name = "?"
        p = L[nj - 1].rstrip() if nj else ""
        if (p and not p.startswith(" ") and not _skip(p) and not p.endswith(".")
                and len(p) < 100):
            name = p.strip() + " " + name
        hi = ts[k + 1] if k + 1 < len(ts) else len(L)
        cq, nrows, inc = 0, 0, False
        pins, cities = [], []
        cons = next((j for j in range(t, hi) if "Consignees/Reporting" in L[j]), hi)
        cpu = processor_text(L[t:cons])
        for line in L[t:hi]:
            if "Consignees/Reporting" in line:
                inc = True
            elif inc and _END.search(line):
                inc = False     # terms & conditions after the table - no addresses
            if inc:
                m = _ROW.match(line)
                if m:
                    cq += int(m.group(2))
                    nrows += 1
                pins += _PIN.findall(line)
                cities += [c.strip() for c in _MASKED.findall(line)]
        if hq is None and nrows == 0 and re.search(r"ATC|Buyer Added", name):
            continue
        amd = (1 if AMD_RE.search(cpu) else 0) if cpu else None
        if _ADDL.search(name):
            # extra spec sheet of the previous item, same quantity
            if items and amd is not None:
                items[-1] = items[-1][:4] + (max(items[-1][4] or 0, amd),)
            continue
        items.append((re.sub(r"\s+", " ", name), hq if hq is not None else cq,
                      sorted({pin_state(p) for p in pins} - {""}),
                      sorted({c for c in cities if c}), amd))
    return total, items


def item_amd(it):
    """1 the item's processor spec mentions AMD, 0 it doesn't, None no processor
    spec in the PDF (e.g. only an attached spec document) or not read."""
    return it[4] if len(it) > 4 else None


def bid_amd(entry):
    """'Y' an item's processor spec mentions AMD, 'N' processor spec found but no AMD,
    '' no processor spec found / not read."""
    f = [item_amd(it) for it in entry.get("items", [])]
    return "Y" if 1 in f else ("N" if 0 in f else "")


# --------------------------------------------------------------------------
# Delivery states (from the consignee addresses)
# --------------------------------------------------------------------------

_PIN = re.compile(r"(?<![\d.])([1-8]\d{5})(?!\d)")
# masked addresses show only the city: "*****Amritsar"
_MASKED = re.compile(r"\*{5,}\s*([A-Za-z][A-Za-z .()-]*?)(?=\s*\d|\s{2,}|\s*$)")
_END = re.compile(r"Special terms and conditions|Buyer Added|Bid Specific|Disclaimer|"
                  r"Terms and Conditions", re.I)
_CITY = {"balasore": "Odisha", "ganjam": "Odisha", "gorakhpur": "Uttar Pradesh",
         "allahabad": "Uttar Pradesh", "prayagraj": "Uttar Pradesh",
         "jabalpur": "Madhya Pradesh", "amritsar": "Punjab", "faridkot": "Punjab",
         "ajmer": "Rajasthan", "thiruvallur": "Tamil Nadu", "kanchipuram": "Tamil Nadu",
         "burdwan": "West Bengal", "bardhaman": "West Bengal", "leh": "Ladakh",
         "kargil": "Ladakh", "aizawl": "Mizoram", "tawang": "Arunachal Pradesh",
         "kannur": "Kerala"}
_PIN2 = {11: "Delhi", 12: "Haryana", 13: "Haryana", 14: "Punjab", 15: "Punjab",
         16: "Punjab", 17: "Himachal Pradesh", 18: "Jammu & Kashmir",
         19: "Jammu & Kashmir", 30: "Rajasthan", 31: "Rajasthan", 32: "Rajasthan",
         33: "Rajasthan", 34: "Rajasthan", 36: "Gujarat", 37: "Gujarat", 38: "Gujarat",
         39: "Gujarat", 40: "Maharashtra", 41: "Maharashtra", 42: "Maharashtra",
         43: "Maharashtra", 44: "Maharashtra", 45: "Madhya Pradesh",
         46: "Madhya Pradesh", 47: "Madhya Pradesh", 48: "Madhya Pradesh",
         49: "Chhattisgarh", 51: "Andhra Pradesh", 52: "Andhra Pradesh",
         53: "Andhra Pradesh", 56: "Karnataka", 57: "Karnataka", 58: "Karnataka",
         59: "Karnataka", 60: "Tamil Nadu", 61: "Tamil Nadu", 62: "Tamil Nadu",
         63: "Tamil Nadu", 64: "Tamil Nadu", 67: "Kerala", 68: "Kerala", 69: "Kerala",
         70: "West Bengal", 71: "West Bengal", 72: "West Bengal", 73: "West Bengal",
         74: "West Bengal", 75: "Odisha", 76: "Odisha", 77: "Odisha", 78: "Assam",
         80: "Bihar", 81: "Bihar", 82: "Bihar", 83: "Bihar", 84: "Bihar", 85: "Bihar"}


def pin_state(p):
    """State for an Indian PIN code (first 2-3 digits = postal circle)."""
    n, a = int(p[:3]), int(p[:2])
    if n == 160:
        return "Chandigarh"
    if n in (246, 247, 248, 249, 262, 263):
        return "Uttarakhand"
    if n == 194:
        return "Ladakh"
    if n == 403:
        return "Goa"
    if n == 737:
        return "Sikkim"
    if n == 744:
        return "Andaman & Nicobar"
    if n == 605:
        return "Puducherry"
    if 790 <= n <= 792:
        return "Arunachal Pradesh"
    if n in (793, 794):
        return "Meghalaya"
    if n == 795:
        return "Manipur"
    if n == 796:
        return "Mizoram"
    if n in (797, 798):
        return "Nagaland"
    if n == 799:
        return "Tripura"
    if 813 <= n <= 816 or 825 <= n <= 835:
        return "Jharkhand"
    if 500 <= n <= 509:
        return "Telangana"
    if 20 <= a <= 28:
        return "Uttar Pradesh"
    return _PIN2.get(a, "")


def city_state(c):
    c = re.sub(r"\s+", " ", c.lower().strip(" .,-"))
    c = re.sub(r"^(district|distt?\.?)\s+|\s+(district|distt?\.?)$", "", c)
    return (_CITY.get(c) or gem_districts.DISTRICTS.get(c)
            or gem_state.state_from_text(c)[0])


def item_states(it):
    """Delivery states of one cached item [name, qty, pin_states, cities].
    Consignee PIN codes win; masked addresses only show a city/district,
    which is looked up on every build so map improvements apply to the cache."""
    if len(it) > 2 and it[2]:
        return list(it[2])
    return sorted({s for s in (city_state(c) for c in (it[3] if len(it) > 3 else [])) if s})


def bid_states(entry):
    """Sorted delivery states of a cached bid (empty if unknown)."""
    return sorted({s for it in entry.get("items", []) for s in item_states(it)})


# --------------------------------------------------------------------------
# What kind of computer is an item?
# --------------------------------------------------------------------------

_NOT_HW = re.compile(r"sql\s*server|windows\s*server|operating\s*system|licen[cs]e|software|"
                     r"virtual\s*machine|\bcloud\b|\d+\s*x\s*\d+\s*(ft|feet)\b|double\s*box|"
                     r"^\s*(extended\s+)?warranty\b|^\s*additional\s+monitors?\b|^\s*(comprehensive\s+)?amc\b|"
                     r"pbx\b|pabx\b|\bvoip\b")


def item_kind(name, siblings=()):
    """'Desktop' | 'Laptop' | 'All-in-One' | 'Workstation' | 'Server' | ''."""
    n = name.lower()
    if _NOT_HW.search(n):
        return ""
    if (re.search(r"work\s*station", n) and not re.search(S.COMPUTE_HINT, n)
            and any(re.search(S.FURNITURE_HINT, s.lower()) for s in siblings)):
        return ""
    b = S.classify(name)[0] or S.classify(name.replace(",", " "))[0]
    if not b and re.search(r"\bservers?\b", n) and re.search(r"\brack\s*$", n):
        b = "Server"        # "Enterprise Server Tower Or Rack" - the rack rule skips it
    if not b:
        return ""
    if b == "All-in-One PC":
        return "All-in-One"
    if b == "Desktop" and re.search(r"work\s*station", n):
        return "Workstation"
    return b


def counts_for(items):
    """{kind: qty} for a parsed item list."""
    names = [i[0] for i in items]
    out = {}
    for it in items:
        k = item_kind(it[0], names)
        if k:
            out[k] = out.get(k, 0) + it[1]
    return out


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------

def load_cache():
    try:
        return json.load(open(CACHE_PATH, encoding="utf8"))
    except (OSError, ValueError):
        return {"bids": {}}


def save_cache(cache):
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(cache, f, indent=0, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, CACHE_PATH)


def fetch_pdf(url, tries=3):
    err = None
    for i in range(tries):
        if i:
            time.sleep(4 * i)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": S.UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            if data[:5] == b"%PDF-":
                return data
            err = "not a PDF ({} bytes)".format(len(data))
        except Exception as e:  # noqa: BLE001
            err = e
    raise RuntimeError(str(err))


# Buyer block on page 1: "<Hindi>/Ministry/State Name      Ministry Of Defence" etc.
_HDR_FIELDS = (("ms", r"Ministry/State Name"), ("dept", r"Department Name"),
               ("org", r"Organisation Name"), ("off", r"Office Name"),
               ("ra", r"Bid to RA enabled"))
_HDR_RE = [(k, re.compile(r"/\s*" + lab + r"\s+(\S.*?)\s*$", re.M | re.I)) for k, lab in _HDR_FIELDS]
_NULL = re.compile(r"^(n/?a|nil|none|-+|\*+)$", re.I)

# Only bids starting on/after this date are re-read just to get the header
# (newer bids get it anyway on their first read).
HDR_FROM = os.environ.get("GEM_HDR_FROM", "2026-11-01")
HDR_V = 2       # 2 = header + AMD flag per item; bump to re-read bids since HDR_FROM


def parse_header(txt):
    """{'ms','dept','org','off': str, 'ra': 'Y'|'N'|''} from the PDF's buyer block.
    Masked or 'N/a' values come back as ''."""
    h = {}
    for k, rx in _HDR_RE:
        m = rx.search(txt)
        v = m.group(1).strip() if m else ""
        v = "" if _NULL.match(v) else re.sub(r"\s{2,}", " ", v)[:120]
        if k == "ra":
            v = {"yes": "Y", "no": "N"}.get(v.split(" ")[0].lower() if v else "", "")
        h[k] = v
    return h


def analyse(data):
    txt = pdf_text(data)
    total, items = parse_items(txt)
    s = sum(i[1] for i in items)
    ok = bool(items) and (total is None or s == total)
    return {"total": total, "items": [list(i) for i in items], "ok": ok, "v": PARSER_VERSION,
            "h": parse_header(txt), "hv": HDR_V}


def wanted(rows, cache):
    """Bids in bids.csv (open and closed, bundled and single - the PDF gives
    the delivery states for all of them and exact item counts for bundles)
    whose PDF has not been read by the current parser version yet."""
    todo = []
    for r in rows:
        if not r.get("bid_url"):
            continue
        c = cache["bids"].get(r["bid_number"])
        if c and c.get("v", 0) >= PARSER_VERSION and (
                c.get("hv", 0) >= HDR_V or (r.get("bid_start_date") or "")[:10] < HDR_FROM):
            continue
        todo.append(r)
    # still-open bids first, newest first
    today = datetime.now(timezone.utc).date().isoformat()
    todo.sort(key=lambda r: ((r.get("bid_end_date") or "9")[:10] >= today,
                             r.get("bid_start_date", "")), reverse=True)
    return todo


PDF_DIR = os.path.join(HERE, "pdfs")
_BIDNO = re.compile(r"GEM/\d{4}/[A-Z]/\d+")


def _downloads_dir():
    d = os.environ.get("GEM_PDF_DOWNLOADS") or os.path.join(os.path.expanduser("~"), "Downloads")
    return d if os.path.isdir(d) else None


def _manual_candidates():
    """Any *.pdf in pdfs/, plus GeM bid PDFs ("GeM-Bidding-*.pdf", the name GeM
    gives them) in the user's Downloads folder, so a browser Ctrl+S is enough."""
    out = [os.path.join(PDF_DIR, fn) for fn in sorted(os.listdir(PDF_DIR))
           if fn.lower().endswith(".pdf")]
    dl = _downloads_dir()
    if dl:
        try:
            out += [os.path.join(dl, fn) for fn in sorted(os.listdir(dl))
                    if fn.lower().startswith("gem-bidding") and fn.lower().endswith(".pdf")]
        except OSError:
            pass
    return [p for p in out if os.path.isfile(p)]


def read_manual_pdfs(cache, rows):
    """Read bid PDFs the user saved by hand (pdfs/ or Downloads); returns how many were used."""
    import shutil
    os.makedirs(os.path.join(PDF_DIR, "done"), exist_ok=True)
    known = {r["bid_number"] for r in rows}
    used = 0
    for path in _manual_candidates():
        fn = os.path.basename(path)
        try:
            data = open(path, "rb").read()
            if data[:5] != b"%PDF-":
                raise ValueError("not a PDF file")
            m = _BIDNO.search(pdf_text(data)[:3000])
            if not m:
                raise ValueError("no Bid Number found inside")
            bn = m.group()
            res = analyse(data)
        except Exception as e:  # noqa: BLE001
            print("  ! manual PDF {}: {}".format(fn, e), flush=True)
            continue
        res["on"] = datetime.now(timezone.utc).date().isoformat()
        res["src"] = "manual"
        cache["bids"][bn] = res
        used += 1
        print("  manual PDF {} -> {}{}".format(fn, bn, "" if bn in known else " (not in bids.csv)"),
              flush=True)
        dest = os.path.join(PDF_DIR, "done", bn.replace("/", "_") + ".pdf")
        try:
            shutil.move(path, dest)     # Downloads may be on another drive (OneDrive)
        except OSError:
            pass
    if used:
        save_cache(cache)
    return used


def write_needed(rows, cache):
    """pdfs/needed.html: open bids whose PDF has not been read yet - bundled bids
    (item quantities unknown) first, then single-item bids (organisation,
    office, delivery states, RA and AMD unknown); biggest quantity first."""
    today = datetime.now(timezone.utc).date().isoformat()

    def unread(r):
        c = cache["bids"].get(r["bid_number"]) or {}
        if str(r.get("is_bundle")) == "1" and not c.get("ok"):
            return True
        return (r.get("bid_start_date") or "")[:10] >= HDR_FROM and c.get("hv", 0) < HDR_V
    need = [r for r in rows if r.get("bid_url") and (r.get("bid_end_date") or "9")[:10] >= today and unread(r)]
    need.sort(key=lambda r: (str(r.get("is_bundle")) != "1", -float(r.get("quantity") or 0)))
    esc = lambda v: (v or "").replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")

    def table(rs, cls):
        trs = "".join('<tr><td><a class="{}" href="{}" target="_blank">{}</a></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>'
                      .format(cls, esc(r["bid_url"]), esc(r["bid_number"]), esc(r.get("quantity")),
                              esc(r.get("matched_items") or r.get("item")), esc(r.get("department")),
                              esc((r.get("bid_end_date") or "")[:10])) for r in rs)
        return ("<table><tr><th>Bid</th><th>Bid total qty</th><th>Items</th><th>Department</th>"
                "<th>Closes</th></tr>" + trs + "</table>")
    bun = [r for r in need if str(r.get("is_bundle")) == "1"]
    sgl = [r for r in need if str(r.get("is_bundle")) != "1"]
    html = ("<!doctype html><meta charset='utf-8'><title>Bid PDFs needed</title>"
            "<style>body{font:14px Segoe UI,Arial;margin:24px}td,th{border-bottom:1px solid #ddd;"
            "padding:6px 10px;text-align:left}a.done{color:#999;text-decoration:line-through}"
            "button{font:inherit;padding:6px 14px;margin:4px 8px 12px 0;cursor:pointer}</style>"
            "<h2>Open bids still missing their PDF (" + str(len(need)) + ")</h2>"
            "<p>GeM answers the tracker's PDF downloads with a &ldquo;are you a human&rdquo; captcha, "
            "so exact counts need the PDF saved from your browser. Click a bid (or use the buttons), "
            "answer the captcha if asked and press <b>Ctrl+S</b> &mdash; your <b>Downloads</b> folder is "
            "fine (keep GeM's file name, GeM-Bidding-&hellip;.pdf). The next update run reads them, "
            "moves them to pdfs/done and the dashboard shows the exact counts.</p>"
            "<p>The buttons open the next 10 bids in new tabs &mdash; if only one opens, allow pop-ups "
            "for this page (icon at the right of the address bar) and click again.</p>"
            "<h3>1. Bundled bids &mdash; needed for the exact computer counts (" + str(len(bun)) + ")</h3>"
            "<button onclick=\"nxt('b')\">Open next 10 bundled bids</button>" + table(bun, "b") +
            "<h3>2. Single-item bids &mdash; count is already exact; the PDF adds organisation, office, "
            "delivery states, RA and AMD (" + str(len(sgl)) + ")</h3>"
            "<button onclick=\"nxt('s')\">Open next 10 single-item bids</button>" + table(sgl, "s") +
            "<script>document.addEventListener('click',e=>{if(e.target.tagName==='A')e.target.classList.add('done')});"
            "function nxt(c){[...document.querySelectorAll('a.'+c+':not(.done)')].slice(0,10)"
            ".forEach(a=>{window.open(a.href,'_blank');a.classList.add('done')})}</script>"
            )
    with open(os.path.join(PDF_DIR, "needed.html"), "w", encoding="utf8") as f:
        f.write(html)
    return len(need)


def main():
    try:
        sys.stdout.reconfigure(errors="replace")   # Windows console code pages
    except AttributeError:
        pass
    if len(sys.argv) > 2 and sys.argv[1] == "--test":
        data = open(sys.argv[2], "rb").read()
        txt = pdf_text(data)
        if "--text" in sys.argv:
            print(txt)
        total, items = parse_items(txt)
        print("total", total)
        for it in items:
            print("  {:>6}  {:<12} {}  [{}]".format(it[1], item_kind(it[0], [i[0] for i in items]) or "-",
                                                  it[0], ", ".join(item_states(it)) or "/".join(it[3])))
        print("counts", counts_for(items))
        print("header", parse_header(txt))
        print("AMD mentioned", {"Y": "yes", "N": "no", "": "no processor spec"}[
            bid_amd({"items": items})])
        return
    max_n = int(os.environ.get("GEM_PDF_MAX", "400"))
    delay = float(os.environ.get("GEM_PDF_DELAY", "0.6"))
    budget = float(os.environ.get("GEM_PDF_BUDGET", "0"))
    rows = list(csv.DictReader(open(S.CSV_PATH, newline="", encoding="utf8")))
    cache = load_cache()
    n_manual = read_manual_pdfs(cache, rows)
    if n_manual:
        print("manual PDFs read (pdfs\\ + Downloads): {}".format(n_manual), flush=True)
    todo = wanted(rows, cache)
    if os.environ.get("GEM_PDF_AUTO", "0") != "1":
        # automatic downloads are off (GeM captcha) - only hand-saved PDFs are read
        print("bids needing a PDF read: {} (automatic download off - save PDFs by hand, "
              "see pdfs\\needed.html)".format(len(todo)), flush=True)
        save_cache(cache)
        print("open bids still without a PDF: {}".format(write_needed(rows, cache)), flush=True)
        return
    print("bids needing a PDF read: {} (this run max {})".format(len(todo), max_n), flush=True)
    t0 = time.time()
    done = bad = failed = blocked = 0
    for r in todo[:max_n]:
        if blocked >= 5:
            print("  GeM is answering with a captcha page instead of PDFs - stopping downloads. "
                  "Save PDFs from the browser into Downloads or pdfs\\ (see pdfs\\needed.html).", flush=True)
            break
        if budget and time.time() - t0 > budget:
            print("  time budget reached", flush=True)
            break
        bn = r["bid_number"]
        try:
            data = fetch_pdf(r["bid_url"])
        except Exception as e:  # noqa: BLE001
            failed += 1
            blocked = blocked + 1 if "not a PDF" in str(e) else 0
            print("  ! {} download failed: {}".format(bn, e), flush=True)
            time.sleep(delay)
            continue
        try:
            res = analyse(data)
        except Exception as e:  # noqa: BLE001
            res = {"total": None, "items": [], "ok": False, "v": PARSER_VERSION,
                   "h": {}, "hv": HDR_V, "err": str(e)[:200]}
        blocked = 0
        res["on"] = datetime.now(timezone.utc).date().isoformat()
        cache["bids"][bn] = res
        done += 1
        if not res["ok"]:
            bad += 1
            print("  ? {} items did not add up ({} items, total {})".format(
                bn, len(res["items"]), res["total"]), flush=True)
        if done % 25 == 0:
            save_cache(cache)
            print("  ... {} read".format(done), flush=True)
        time.sleep(delay)
    save_cache(cache)
    print("open bids still without a PDF: {} (list: pdfs\\needed.html)".format(
        write_needed(rows, cache)), flush=True)
    print("PDFs read: {}, not reconciled: {}, download failed: {}, left for next run: {}".format(
        done, bad, failed, max(0, len(todo) - done - failed)), flush=True)


if __name__ == "__main__":
    main()
