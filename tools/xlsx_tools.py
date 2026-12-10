#!/usr/bin/env python3
"""Safe in-place edits of real .xlsx files at the XML level.

Only the parts that must change are rewritten; styles, column widths, print
settings, SharePoint metadata (customXml) and other sheets stay byte-identical.

Commands
  edit-cells IN OUT CHANGES.json
      CHANGES.json = {"cells": {"E17": "text", ...}, "formulas": {"F51": "SUM(F46:F50)"}}
      Text cells on the FIRST worksheet are replaced; formulas are rewritten.

  insert-po-row IN OUT ROW.json
      ROW.json = {"week": "W50", "services": "1. ...\\n2. ...", "hours": 5.25, "fee": 36.32}
      Inserts a new row at the top of the PO invoice table on the FIRST worksheet
      (the row under the "Services:" header), copying the styles of the current top row,
      shifts everything below it down one row, extends SUM ranges that start at the
      insert row, and asks Excel to recalculate on open. Refuses if the same week is
      already the top row.
"""
import html
import json
import math
import re
import sys
import zipfile

SHEET = 'xl/worksheets/sheet1.xml'


def load(path):
    z = zipfile.ZipFile(path)
    return z, {n: z.read(n) for n in z.namelist()}


def save(z, files, dst, drop=()):
    with zipfile.ZipFile(dst, 'w', zipfile.ZIP_DEFLATED) as out:
        for i in z.infolist():
            if i.filename not in drop:
                out.writestr(i, files[i.filename])


def esc(t):
    return html.escape(t, quote=False)


def shared_strings(files):
    ss = files['xl/sharedStrings.xml'].decode()
    n = len(re.findall(r'<si>.*?</si>|<si/>', ss, re.S))
    return ss, n


def add_strings(ss, n, texts):
    blocks = ''.join('<si><t xml:space="preserve">%s</t></si>' % esc(t) for t in texts)
    ss = ss.replace('</sst>', blocks + '</sst>')
    ss = re.sub(r'uniqueCount="\d+"', 'uniqueCount="%d"' % (n + len(texts)), ss)
    ss = re.sub(r' count="(\d+)"', lambda m: ' count="%d"' % (int(m.group(1)) + len(texts)), ss, count=1)
    return ss


def string_text(ss, idx):
    si = re.findall(r'<si>.*?</si>|<si/>', ss, re.S)[idx]
    return html.unescape(''.join(re.findall(r'<t[^>]*>(.*?)</t>', si, re.S)))


def force_recalc(files):
    wb = files['xl/workbook.xml'].decode()
    if '<calcPr' in wb:
        if 'fullCalcOnLoad' not in wb:
            wb = wb.replace('<calcPr', '<calcPr fullCalcOnLoad="1"', 1)
    else:
        wb = wb.replace('</workbook>', '<calcPr fullCalcOnLoad="1"/></workbook>')
    files['xl/workbook.xml'] = wb.encode()


def drop_calc_chain(files):
    """Remove calcChain (Excel rebuilds it) so stale cell references can't corrupt the file."""
    if 'xl/calcChain.xml' not in files:
        return ()
    rels = files['xl/_rels/workbook.xml.rels'].decode()
    files['xl/_rels/workbook.xml.rels'] = re.sub(r'<Relationship [^>]*calcChain[^>]*/>', '', rels).encode()
    ct = files['[Content_Types].xml'].decode()
    files['[Content_Types].xml'] = re.sub(r'<Override [^>]*calcChain[^>]*/>', '', ct).encode()
    return ('xl/calcChain.xml',)


def edit_cells(src, dst, changes):
    z, files = load(src)
    sheet = files[SHEET].decode()
    ss, n = shared_strings(files)
    texts = []
    for ref, text in changes.get('cells', {}).items():
        m = re.search(r'<c r="%s"([^>]*?)(/>|>(.*?)</c>)' % ref, sheet, re.S)
        if not m:
            sys.exit('cell not found: ' + ref)
        attrs = re.sub(r'\s*t="[^"]*"', '', m.group(1))
        if isinstance(text, (int, float)):  # numbers (e.g. hours) stay numbers
            sheet = sheet[:m.start()] + '<c r="%s"%s><v>%s</v></c>' % (ref, attrs, text) + sheet[m.end():]
            changes.setdefault('formulas', {})
            continue
        sheet = sheet[:m.start()] + '<c r="%s"%s t="s"><v>%d</v></c>' % (ref, attrs, n + len(texts)) + sheet[m.end():]
        texts.append(text)
    for ref, f in changes.get('formulas', {}).items():
        sheet, k = re.subn(r'(<c r="%s"[^>]*>\s*<f[^>]*>)[^<]*(</f>)' % ref, r'\g<1>%s\g<2>' % esc(f), sheet)
        if k != 1:
            sys.exit('formula cell not found: ' + ref)
    if texts:
        files['xl/sharedStrings.xml'] = add_strings(ss, n, texts).encode()
    files[SHEET] = sheet.encode()
    if 'formulas' in changes:
        force_recalc(files)
    save(z, files, dst)
    print('edited %d text cells, %d formulas' % (len(texts), len(changes.get('formulas', {}))))


def shift_ref(ref, at, keep_start=False):
    """Shift a cell ref like $F$34 down one row if its row >= at."""
    m = re.fullmatch(r'(\$?[A-Z]{1,3})(\$?)(\d+)', ref)
    if not m:
        return ref
    row = int(m.group(3))
    if row >= at and not (keep_start and row == at):
        row += 1
    return '%s%s%d' % (m.group(1), m.group(2), row)


def shift_formula(f, at):
    # ranges first: start == insert row stays put so the range grows to include the new row
    def rng(m):
        return shift_ref(m.group(1), at, keep_start=True) + ':' + shift_ref(m.group(2), at)
    f = re.sub(r'(\$?[A-Z]{1,3}\$?\d+):(\$?[A-Z]{1,3}\$?\d+)', rng, f)
    return re.sub(r'(?<![A-Z$:])(\$?[A-Z]{1,3}\$?\d+)(?![\d:(])', lambda m: shift_ref(m.group(1), at), f)


def insert_po_row(src, dst, row):
    z, files = load(src)
    sheet = files[SHEET].decode()
    ss, n = shared_strings(files)

    # header row = the row whose B cell is the "Services:" string
    hdr = None
    for m in re.finditer(r'<c r="B(\d+)"[^>]*t="s"[^>]*><v>(\d+)</v></c>', sheet):
        if string_text(ss, int(m.group(2))).strip().lower().startswith('services'):
            hdr = int(m.group(1))
            break
    if hdr is None:
        sys.exit('could not find the "Services:" header row')
    at = hdr + 1
    top = re.search(r'<row r="%d"[^>]*>.*?</row>' % at, sheet, re.S).group(0)
    m = re.search(r'<c r="A%d"[^>]*t="s"[^>]*><v>(\d+)</v>' % at, top)
    if m and string_text(ss, int(m.group(1))).strip() == row['week']:
        sys.exit('%s is already the top row; nothing inserted' % row['week'])
    styles = dict(re.findall(r'<c r="([A-Z]+)%d"[^>]*?s="(\d+)"' % at, top))

    # shift every row/cell/formula at or below the insert row
    def row_tag(m):
        r = int(m.group(1))
        return '<row r="%d"' % (r + 1 if r >= at else r)
    def cell_tag(m):
        return '<c r="%s"' % shift_ref(m.group(1), at)
    sheet = re.sub(r'<row r="(\d+)"', row_tag, sheet)
    sheet = re.sub(r'<c r="([A-Z]+\d+)"', cell_tag, sheet)
    sheet = re.sub(r'(<f[^>]*>)([^<]*)(</f>)', lambda m: m.group(1) + shift_formula(m.group(2), at) + m.group(3), sheet)
    sheet = re.sub(r'(<f[^>]*\sref=")([^"]+)(")', lambda m: m.group(1) + shift_formula(m.group(2), at + 1) + m.group(3), sheet)
    sheet = re.sub(r'(<mergeCell ref=")([^"]+)(")', lambda m: m.group(1) + shift_formula(m.group(2), at + 1) + m.group(3), sheet)
    sheet = re.sub(r'(sqref=")([^"]+)(")', lambda m: m.group(1) + ' '.join(shift_formula(p, at + 1) for p in m.group(2).split()) + m.group(3), sheet)
    sheet = re.sub(r'(<dimension ref=")([^"]+)(")', lambda m: m.group(1) + shift_formula(m.group(2), at + 1) + m.group(3), sheet)

    hours, fee = float(row['hours']), float(row['fee'])
    amount = round(hours * fee, 2)
    lines = sum(max(1, math.ceil(len(l) / 95)) for l in row['services'].split('\n'))
    ht = max(30, round(lines * 16.5 + 6, 2))
    st = lambda col: ' s="%s"' % styles[col] if col in styles else ''
    new = ('<row r="{r}" spans="1:6" ht="{ht}" customHeight="1">'
           '<c r="A{r}"{sa} t="s"><v>{i0}</v></c><c r="B{r}"{sb} t="s"><v>{i1}</v></c>'
           '<c r="C{r}"{sc}><v>{h}</v></c><c r="D{r}"{sd}><v>{fee}</v></c><c r="E{r}"{se}/>'
           '<c r="F{r}"{sf}><f>C{r}*D{r}</f><v>{amt}</v></c></row>').format(
        r=at, ht=ht, sa=st('A'), sb=st('B'), sc=st('C'), sd=st('D'), se=st('E'), sf=st('F'),
        i0=n, i1=n + 1, h=hours, fee=fee, amt=amount)
    sheet = re.sub(r'(<row r="%d"[^>]*>.*?</row>)' % hdr, lambda m: m.group(1) + new, sheet, count=1, flags=re.S)

    # update cached values of SUM totals that now include the new row (e.g. TOTAL INVOICED TO DATE)
    def bump(m):
        return '%s%s' % (m.group(1), repr(round(float(m.group(2)) + amount, 2)))
    sheet = re.sub(r'(<f>SUM\(F%d:F\d+\)</f><v>)([-\d.Ee]+)(?=</v>)' % at, bump, sheet)

    files['xl/sharedStrings.xml'] = add_strings(ss, n, [row['week'], row['services']]).encode()
    files[SHEET] = sheet.encode()
    force_recalc(files)
    drop = drop_calc_chain(files)
    save(z, files, dst, drop)
    print('inserted %s at row %d: %.2f h x %.2f = %.2f' % (row['week'], at, hours, fee, amount))


if __name__ == '__main__':
    cmd, src, dst, js = sys.argv[1:5]
    data = json.load(open(js))
    {'edit-cells': edit_cells, 'insert-po-row': insert_po_row}[cmd](src, dst, data)
