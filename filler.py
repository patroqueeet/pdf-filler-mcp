#!/usr/bin/env python3
"""
PDF Form Filler – Interactive browser-based PDF form filling helper.

Subcommands:
  render  <pdf> <output_dir> [--dpi 150]
            → Render all PDF pages to PNG. Returns JSON with paths + scale_factor.

  editor  <png> <fields_json_str> <output_html> [--page 1] [--total 1] [--font-size 10]
            → Generate self-contained HTML editor. Fields are draggable + editable.
              Users can also ADD new fields via the ➕ button.
            → Returns JSON with html path + file:// URL.

  fill    <pdf> <results_json_path> <output_pdf>
            → Insert text overlays into original PDF, save to output_pdf.
            → results_json format:
                {"scale_factor": 2.083, "pages": {"0": [<field>, ...], "1": [...]}}
              where each field: {name, value, x_px, y_px, font_size}

  memory  get <form_id>
  memory  set <form_id> <data_json_str>
  memory  list
            → Store/recall learned field positions per form type.
              Memory file: ~/.claude/pdf-filler/memory.json
"""

import argparse
import base64
import json
import sys
from pathlib import Path

MEMORY_PATH = Path.home() / ".claude" / "pdf-filler" / "memory.json"

# Node.js script run by the receiver to headlessly generate per-page PDFs.
# Called as: node <script> <playwright_path> <url> <n_pages> <fields_json_file> <output_base>
_PDF_GEN_JS = r"""
const { chromium } = require(process.argv[2]);
const fs = require('fs');
const url      = process.argv[3];
const nPages   = parseInt(process.argv[4]);
const fields   = JSON.parse(fs.readFileSync(process.argv[5], 'utf8'));
const outBase  = process.argv[6];

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page    = await browser.newPage();
  await page.goto(url, { waitUntil: 'networkidle' });
  // Restore user's field edits into the loaded HTML
  for (let i = 0; i < nPages; i++) {
    const flds = fields[String(i)] || [];
    await page.evaluate(({idx, flds}) => { PAGES[idx].fields = flds; }, {idx: i, flds: flds});
  }
  const pdfPaths = [];
  for (let i = 0; i < nPages; i++) {
    await page.evaluate((idx) => goTo(idx), i);
    await page.waitForTimeout(300);
    const pdfBytes = await page.pdf({
      width: '210mm', height: '297mm',
      margin: {top: 0, bottom: 0, left: 0, right: 0},
      printBackground: true, pageRanges: '1'
    });
    const outPath = nPages > 1 ? outBase + '_p' + i + '.pdf' : outBase;
    fs.writeFileSync(outPath, pdfBytes);
    pdfPaths.push(outPath);
  }
  await browser.close();
  process.stdout.write(JSON.stringify({pdf_paths: pdfPaths}) + '\n');
})().catch(e => { process.stderr.write(e.stack || e.message); process.exit(1); });
"""

_PLAYWRIGHT_NODE_PATH = "/opt/homebrew/lib/node_modules/playwright"


def _merge_pdfs(paths: list[str], output: str) -> None:
    """Merge per-page PDFs into a single file using pypdf."""
    try:
        from pypdf import PdfWriter
    except ImportError:
        sys.exit("ERROR: pypdf not installed. Run: pip3 install pypdf")
    writer = PdfWriter()
    for p in paths:
        writer.append(p)
    with open(output, "wb") as fh:
        writer.write(fh)


# ─────────────────────────────────── render ───────────────────────────────────


def cmd_render(args: argparse.Namespace) -> None:
    try:
        import fitz  # pymupdf
    except ImportError:
        sys.exit("ERROR: pymupdf not installed. Run: pip3 install pymupdf")

    pdf_path = Path(args.pdf)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    dpi = args.dpi
    scale = dpi / 72.0

    doc = fitz.open(str(pdf_path))
    mat = fitz.Matrix(scale, scale)
    pages = []

    for i in range(doc.page_count):
        page = doc[i]
        pix = page.get_pixmap(matrix=mat)
        out_path = output_dir / f"page_{i:02d}.png"
        pix.save(str(out_path))
        pages.append(
            {
                "index": i,
                "png": str(out_path),
                "width_px": pix.width,
                "height_px": pix.height,
                "width_pts": round(float(page.rect.width), 2),
                "height_pts": round(float(page.rect.height), 2),
            }
        )

    doc.close()
    print(
        json.dumps(
            {
                "page_count": len(pages),
                "scale_factor": round(scale, 4),
                "dpi": dpi,
                "pages": pages,
            },
            indent=2,
        )
    )


# ─────────────────────────────────── editor ───────────────────────────────────

# NOTE: All CSS/JS { } braces are doubled ({{ }}) for Python str.format() escaping.
# Python format fields use single braces: {page_num}, {img_b64}, {fields_json}, etc.
# JS template literals avoided — use string concatenation to sidestep ${{}} conflicts.
EDITOR_HTML = """\
<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8">
<title>PDF Editor \u2013 Seite {page_num}/{total_pages}</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#ccc;font-family:Arial,sans-serif;padding-bottom:72px;user-select:none}}
.wrapper{{position:relative;display:block;width:fit-content;margin:24px auto 90px}}
.page-img{{display:block;pointer-events:none;box-shadow:0 4px 24px rgba(0,0,0,.4)}}

/* \u2500\u2500 Field box \u2500\u2500 */
.field{{
  position:absolute;display:flex;align-items:center;gap:4px;
  background:transparent;border:none;border-radius:4px;
  padding:3px 8px 3px 3px;min-width:44px;
  z-index:10;cursor:default
}}
.field.dragging{{opacity:.7}}
/* checkbox-type field: compact, no min-width */
.field[data-type=checkbox]{{min-width:0;padding:3px 6px 3px 3px}}

/* Drag handle */
.handle{{
  cursor:grab;color:#78909C;font-size:20px;
  user-select:none;padding:0 3px;flex-shrink:0;line-height:1
}}
.handle:active{{cursor:grabbing}}

/* Field label above the box */
.lbl{{
  position:absolute;top:-16px;left:3px;
  font-size:10px;color:#1565C0;white-space:nowrap;
  pointer-events:none;font-weight:bold;letter-spacing:.3px
}}

/* Text field */
.txt{{
  outline:none;border:none;background:transparent;
  font-family:Helvetica,Arial,sans-serif;
  color:#111;min-width:60px;white-space:nowrap;padding:1px 0;
  user-select:text;cursor:text
}}

/* Checkbox toggle */
.cb{{
  font-size:18px;cursor:pointer;user-select:none;
  color:#111;line-height:1;padding:1px 0
}}

/* Delete \u2715 */
.del{{
  cursor:pointer;color:#bbb;font-size:11px;
  flex-shrink:0;margin-left:3px;line-height:1
}}
.del:hover{{color:#e53935}}

/* \u2500\u2500 Coordinate tracker (fixed top-right) \u2500\u2500 */
#coords{{
  position:fixed;top:10px;right:12px;
  background:rgba(0,0,0,.68);color:#ddd;
  font-size:12px;font-family:monospace;
  padding:5px 11px;border-radius:5px;
  z-index:500;pointer-events:none;letter-spacing:.5px
}}

/* \u2500\u2500 Sticky bar \u2500\u2500 */
.bar{{
  position:fixed;bottom:0;left:0;right:0;background:#1565C0;
  padding:10px 20px;display:flex;justify-content:space-between;
  align-items:center;z-index:100;box-shadow:0 -2px 12px rgba(0,0,0,.4)
}}
.bar-left{{display:flex;align-items:center;gap:14px}}
.bar-info{{color:rgba(255,255,255,.85);font-size:13px}}
.btn-add{{
  background:rgba(255,255,255,.2);color:#fff;
  border:1px solid rgba(255,255,255,.5);
  padding:7px 15px;font-size:13px;border-radius:4px;cursor:pointer
}}
.btn-add:hover{{background:rgba(255,255,255,.32)}}
.btn-save{{
  background:#fff;color:#1565C0;border:none;
  padding:10px 24px;font-size:15px;font-weight:bold;
  border-radius:4px;cursor:pointer
}}
.btn-save:hover{{background:#E3F2FD}}
.btn-save:disabled{{background:#90A4AE;color:#fff;cursor:default}}
body.done .bar{{background:#2E7D32}}
body.done .btn-add{{display:none}}

/* \u2500\u2500 Dialog \u2500\u2500 */
#overlay{{
  display:none;position:fixed;inset:0;
  background:rgba(0,0,0,.35);z-index:199
}}
#overlay.open{{display:block}}
#dlg{{
  display:none;position:fixed;top:50%;left:50%;
  transform:translate(-50%,-50%);
  background:#fff;border-radius:10px;padding:26px;width:350px;
  box-shadow:0 10px 36px rgba(0,0,0,.38);z-index:200
}}
#dlg.open{{display:block}}
#dlg h3{{font-size:16px;margin-bottom:18px;color:#1565C0}}
#dlg label{{font-size:12px;color:#555;display:block;margin-bottom:5px}}
#dlg input, #dlg select{{
  width:100%;padding:8px 11px;border:1px solid #ccc;
  border-radius:4px;font-size:13px;margin-bottom:14px
}}
#dlg-value-wrap{{transition:opacity .15s}}
.dlg-btns{{display:flex;gap:8px;justify-content:flex-end;margin-top:4px}}
.dlg-btn{{
  padding:8px 20px;border-radius:4px;
  border:none;cursor:pointer;font-size:13px
}}
.dlg-btn.primary{{background:#1565C0;color:#fff}}
.dlg-btn.primary:hover{{background:#0D47A1}}
.dlg-btn.cancel{{background:#eee;color:#333}}
.dlg-btn.cancel:hover{{background:#ddd}}

/* \u2500\u2500 Print CSS: Playwright page.pdf() \u2500\u2500 */
@media print{{
  @page{{margin:0;size:A4 portrait}}
  html,body{{
    margin:0!important;padding:0!important;
    background:white!important;
    overflow:hidden!important;
    height:{page_height_px}px!important
  }}
  .wrapper{{margin:0!important}}
  .page-img{{box-shadow:none!important}}
  .handle,.lbl,.del,#coords,.bar,#dlg,#overlay{{display:none!important}}
  .field{{
    border:none!important;background:transparent!important;
    box-shadow:none!important;padding:0!important;
    min-width:0!important;gap:0!important
  }}
}}
</style>
</head>
<body>

<div id="coords">x: \u2013, y: \u2013</div>

<div class="wrapper" id="W">
  <img class="page-img" id="IMG"
       src="data:image/png;base64,{img_b64}"
       draggable="false">
</div>

<div class="bar">
  <div class="bar-left">
    <span class="bar-info">
      Seite {page_num}&nbsp;/&nbsp;{total_pages}
      &nbsp;\u00b7&nbsp; Felder verschieben (\u2800) und bearbeiten
    </span>
    <button class="btn-add" onclick="openDlg()">&#xFF0B; Feld hinzuf\u00fcgen</button>
  </div>
  <button class="btn-save" id="BTN" onclick="save()">{btn_label}</button>
</div>

<div id="overlay" onclick="closeDlg()"></div>
<div id="dlg">
  <h3>Neues Feld hinzuf\u00fcgen</h3>

  <label>Typ</label>
  <select id="dlg-type" onchange="onTypeChange()">
    <option value="text">Text</option>
    <option value="checkbox">Checkbox (\u2713 / \u2610)</option>
  </select>

  <label>Feldname</label>
  <input id="dlg-name" type="text" placeholder="z.B. Telefon" autocomplete="off">

  <div id="dlg-value-wrap">
    <label>Wert</label>
    <input id="dlg-value" type="text" placeholder="z.B. +49 30 123456" autocomplete="off">
  </div>

  <label>Schriftgr\u00f6\u00dfe (Punkte)</label>
  <input id="dlg-fs" type="number" value="{font_size}" min="5" max="28">

  <div class="dlg-btns">
    <button class="dlg-btn cancel" onclick="closeDlg()">Abbrechen</button>
    <button class="dlg-btn primary" onclick="addFromDlg()">Hinzuf\u00fcgen</button>
  </div>
</div>

<script>
const INIT_FIELDS = {fields_json};
const DEFAULT_FS  = {font_size};
const W   = document.getElementById('W');
const IMG = document.getElementById('IMG');
let N = 0;

/* \u2500\u2500 Coordinate tracker \u2500\u2500 */
W.addEventListener('mousemove', function(e) {{
  var r = IMG.getBoundingClientRect();
  var x = Math.round(e.clientX - r.left);
  var y = Math.round(e.clientY - r.top);
  document.getElementById('coords').textContent = 'x: ' + x + ',  y: ' + y;
}});

/* \u2500\u2500 Click-to-create field \u2500\u2500 */
let _autoN = 0;
W.addEventListener('click', function(e) {{
  if (e.target.closest && e.target.closest('.field')) return;
  var r = IMG.getBoundingClientRect();
  var x_px = Math.round(e.clientX - r.left);
  var y_px = Math.round(e.clientY - r.top);
  if (x_px < 0 || y_px < 0 || x_px > IMG.offsetWidth || y_px > IMG.offsetHeight) return;
  var existingFs = W.querySelector('.txt[data-rawfs]');
  var clickFs = existingFs ? parseFloat(existingFs.dataset.rawfs) : DEFAULT_FS;
  var box = mkField({{
    name: 'Feld ' + (++_autoN),
    value: '',
    x_px: x_px,
    y_px: y_px,
    font_size: clickFs
  }});
  box.style.top = (y_px - Math.round(box.offsetHeight / 2)) + 'px';
  var txt = box.querySelector('.txt');
  if (txt) {{ txt.focus(); }}
}});

/* \u2500\u2500 Create field element \u2500\u2500 */
function mkField(f) {{
  var type = f.type || 'text';
  var box  = document.createElement('div');
  box.className  = 'field';
  box.dataset.type = type;
  box.style.left = ((f.x_px || 60) + 'px');
  box.style.top  = ((f.y_px || 60) + 'px');

  var lbl = document.createElement('div');
  lbl.className = 'lbl';
  lbl.textContent = f.name;

  var hdl = document.createElement('div');
  hdl.className = 'handle';
  hdl.textContent = '\u28FF';
  hdl.title = 'Verschieben';

  var del = document.createElement('span');
  del.className = 'del';
  del.textContent = '\u2715';
  del.onclick = function() {{ box.remove(); }};

  if (type === 'checkbox') {{
    var checked = (f.value === '\u2713' || f.value === 'X' || f.value === 'x' || !!f.checked);
    var cb = document.createElement('div');
    cb.className = 'cb';
    cb.dataset.name    = f.name;
    cb.dataset.fs      = f.font_size || DEFAULT_FS;
    cb.dataset.checked = checked ? '1' : '0';
    cb.textContent     = checked ? '\u2713' : '\u2610';
    cb.onclick = function() {{
      var c = this.dataset.checked === '1';
      this.dataset.checked = c ? '0' : '1';
      this.textContent     = c ? '\u2610' : '\u2713';
    }};
    box.append(lbl, hdl, cb, del);
  }} else {{
    var txt = document.createElement('div');
    txt.className = 'txt';
    txt.contentEditable = 'true';
    txt.textContent = f.value || '';
    txt.dataset.name = f.name;
    var fs = f.font_size || DEFAULT_FS;
    txt.dataset.rawfs = fs;
    txt.dataset.fs   = Math.round(fs * 1.15);
    txt.style.fontSize = Math.round(fs * 1.15) + 'px';
    box.append(lbl, hdl, txt, del);
  }}

  W.appendChild(box);
  drag(box, hdl);
  N++;
  return box;
}}

/* \u2500\u2500 Init \u2500\u2500 */
var _done = false;
function _init() {{
  if (_done) return; _done = true;
  INIT_FIELDS.forEach(function(f) {{ mkField(f); }});
}}
IMG.onload = _init;
if (IMG.complete) _init();

/* \u2500\u2500 Drag \u2500\u2500 */
function drag(el, hdl) {{
  var sx, sy, sl, st;
  hdl.addEventListener('mousedown', function(e) {{
    e.preventDefault();
    sx = e.clientX; sy = e.clientY;
    sl = parseInt(el.style.left) || 0;
    st = parseInt(el.style.top)  || 0;
    el.classList.add('dragging');
    function mv(e) {{
      el.style.left = (sl + e.clientX - sx) + 'px';
      el.style.top  = (st + e.clientY - sy) + 'px';
    }}
    function up() {{
      el.classList.remove('dragging');
      document.removeEventListener('mousemove', mv);
      document.removeEventListener('mouseup',   up);
    }}
    document.addEventListener('mousemove', mv);
    document.addEventListener('mouseup',   up);
  }});
}}

/* \u2500\u2500 Dialog \u2500\u2500 */
function openDlg() {{
  document.getElementById('overlay').classList.add('open');
  document.getElementById('dlg').classList.add('open');
  setTimeout(function() {{ document.getElementById('dlg-name').focus(); }}, 60);
}}
function closeDlg() {{
  document.getElementById('overlay').classList.remove('open');
  document.getElementById('dlg').classList.remove('open');
}}
function onTypeChange() {{
  var isChk = document.getElementById('dlg-type').value === 'checkbox';
  var wrap  = document.getElementById('dlg-value-wrap');
  wrap.style.opacity       = isChk ? '0.35' : '1';
  wrap.style.pointerEvents = isChk ? 'none' : '';
}}
document.addEventListener('keydown', function(e) {{
  if (e.key === 'Escape') closeDlg();
}});
['dlg-name','dlg-value','dlg-fs'].forEach(function(id) {{
  document.getElementById(id).addEventListener('keydown', function(e) {{
    if (e.key === 'Enter') addFromDlg();
  }});
}});

function addFromDlg() {{
  var name  = document.getElementById('dlg-name').value.trim();
  var type  = document.getElementById('dlg-type').value;
  var value = (type === 'checkbox') ? '' : document.getElementById('dlg-value').value.trim();
  var fs    = parseFloat(document.getElementById('dlg-fs').value) || DEFAULT_FS;
  if (!name) {{ document.getElementById('dlg-name').focus(); return; }}

  /* Place at centre of current viewport, clamped inside image bounds */
  var r   = IMG.getBoundingClientRect();
  var x_px = Math.min(IMG.offsetWidth  - 70,
               Math.max(10, Math.round(window.scrollX + window.innerWidth  / 2 - r.left - 80)));
  var y_px = Math.min(IMG.offsetHeight - 30,
               Math.max(10, Math.round(window.scrollY + window.innerHeight / 2 - r.top  - 10)));

  mkField({{name: name, type: type, value: value, x_px: x_px, y_px: y_px, font_size: fs}});
  closeDlg();
  document.getElementById('dlg-type').value  = 'text';
  document.getElementById('dlg-name').value  = '';
  document.getElementById('dlg-value').value = '';
  document.getElementById('dlg-fs').value    = DEFAULT_FS;
  onTypeChange();
}}

/* \u2500\u2500 Save \u2500\u2500 */
function save() {{
  var result = [];
  document.querySelectorAll('.field').forEach(function(box) {{
    var type = box.dataset.type || 'text';
    if (type === 'checkbox') {{
      var cb = box.querySelector('.cb');
      result.push({{
        name:      cb.dataset.name,
        type:      'checkbox',
        value:     cb.dataset.checked === '1' ? '\u2713' : '',
        x_px:      parseInt(box.style.left),
        y_px:      parseInt(box.style.top),
        font_size: parseFloat(cb.dataset.fs)
      }});
    }} else {{
      var txt = box.querySelector('.txt');
      result.push({{
        name:      txt.dataset.name,
        type:      'text',
        value:     txt.textContent.trim(),
        x_px:      parseInt(box.style.left),
        y_px:      parseInt(box.style.top),
        font_size: parseFloat(txt.dataset.fs)
      }});
    }}
  }});
  window.__page_result__ = result;
  var btn = document.getElementById('BTN');
  btn.textContent = '\u2713 Gespeichert';
  btn.disabled = true;
  document.body.classList.add('done');
}}
</script>
</body>
</html>
"""

# ── Multi-page editor HTML template ─────────────────────────────────────────
# Same field CSS/JS as EDITOR_HTML, but embeds ALL pages and adds navigation.
# Template variables: {pages_json}, {scale_factor}, {font_size}, {page_height_px}
MULTI_EDITOR_HTML = """\
<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8">
<title>PDF Editor</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#ccc;font-family:Arial,sans-serif;padding-bottom:72px;user-select:none}}
.wrapper{{position:relative;display:block;width:fit-content;margin:24px auto 90px}}
.page-img{{display:block;pointer-events:none;box-shadow:0 4px 24px rgba(0,0,0,.4)}}
.field{{
  position:absolute;display:flex;align-items:center;gap:4px;
  background:transparent;border:none;border-radius:4px;
  padding:3px 8px 3px 3px;min-width:44px;
  z-index:10;cursor:default
}}
.field.dragging{{opacity:.7}}
.field[data-type=checkbox]{{min-width:0;padding:3px 6px 3px 3px}}
.handle{{cursor:grab;color:#78909C;font-size:20px;user-select:none;padding:0 3px;flex-shrink:0;line-height:1}}
.handle:active{{cursor:grabbing}}
.lbl{{position:absolute;top:-16px;left:3px;font-size:10px;color:#1565C0;white-space:nowrap;pointer-events:none;font-weight:bold;letter-spacing:.3px}}
.txt{{outline:none;border:none;background:transparent;font-family:Helvetica,Arial,sans-serif;color:#111;min-width:60px;white-space:nowrap;padding:1px 0;user-select:text;cursor:text}}
.cb{{font-size:18px;cursor:pointer;user-select:none;color:#111;line-height:1;padding:1px 0}}
.del{{cursor:pointer;color:#bbb;font-size:11px;flex-shrink:0;margin-left:3px;line-height:1}}
.del:hover{{color:#e53935}}
#coords{{position:fixed;top:10px;right:12px;background:rgba(0,0,0,.68);color:#ddd;font-size:12px;font-family:monospace;padding:5px 11px;border-radius:5px;z-index:500;pointer-events:none;letter-spacing:.5px}}
/* \u2500\u2500 Nav bar \u2500\u2500 */
.bar{{position:fixed;bottom:0;left:0;right:0;background:#1565C0;padding:10px 20px;display:flex;justify-content:space-between;align-items:center;z-index:100;box-shadow:0 -2px 12px rgba(0,0,0,.4)}}
.bar-left,.bar-right{{display:flex;align-items:center;gap:8px}}
.bar-center{{color:rgba(255,255,255,.92);font-size:14px;font-weight:bold;letter-spacing:.3px}}
.btn-nav{{background:rgba(255,255,255,.2);color:#fff;border:1px solid rgba(255,255,255,.5);padding:7px 16px;font-size:13px;border-radius:4px;cursor:pointer}}
.btn-nav:hover:not(:disabled){{background:rgba(255,255,255,.32)}}
.btn-nav:disabled{{opacity:.35;cursor:default}}
.btn-add{{background:rgba(255,255,255,.15);color:#fff;border:1px solid rgba(255,255,255,.4);padding:7px 15px;font-size:13px;border-radius:4px;cursor:pointer}}
.btn-add:hover{{background:rgba(255,255,255,.28)}}
.btn-done{{background:#fff;color:#1565C0;border:none;padding:10px 24px;font-size:15px;font-weight:bold;border-radius:4px;cursor:pointer}}
.btn-done:hover{{background:#E3F2FD}}
.btn-done:disabled{{background:#90A4AE;color:#fff;cursor:default}}
#saved-flash{{color:rgba(255,255,255,.9);font-size:12px;font-weight:bold;opacity:0;transition:opacity .3s}}
#saved-flash.show{{opacity:1}}
body.all-done .bar{{background:#2E7D32}}
/* \u2500\u2500 Dialog \u2500\u2500 */
#overlay{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.35);z-index:199}}
#overlay.open{{display:block}}
#dlg{{display:none;position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);background:#fff;border-radius:10px;padding:26px;width:350px;box-shadow:0 10px 36px rgba(0,0,0,.38);z-index:200}}
#dlg.open{{display:block}}
#dlg h3{{font-size:16px;margin-bottom:18px;color:#1565C0}}
#dlg label{{font-size:12px;color:#555;display:block;margin-bottom:5px}}
#dlg input,#dlg select{{width:100%;padding:8px 11px;border:1px solid #ccc;border-radius:4px;font-size:13px;margin-bottom:14px}}
#dlg-value-wrap{{transition:opacity .15s}}
.dlg-btns{{display:flex;gap:8px;justify-content:flex-end;margin-top:4px}}
.dlg-btn{{padding:8px 20px;border-radius:4px;border:none;cursor:pointer;font-size:13px}}
.dlg-btn.primary{{background:#1565C0;color:#fff}}
.dlg-btn.primary:hover{{background:#0D47A1}}
.dlg-btn.cancel{{background:#eee;color:#333}}
.dlg-btn.cancel:hover{{background:#ddd}}
/* \u2500\u2500 PDF result overlay \u2500\u2500 */
#gen-overlay{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:300;align-items:center;justify-content:center}}
#gen-overlay.open{{display:flex}}
#gen-box{{background:#fff;border-radius:12px;padding:32px 36px;text-align:center;max-width:520px;width:90%}}
#gen-icon{{font-size:44px;color:#2E7D32;margin-bottom:10px}}
#gen-title{{font-size:17px;font-weight:bold;color:#1a1a1a;margin-bottom:14px}}
#gen-path{{display:block;background:#f5f5f5;padding:10px 14px;border-radius:6px;font-size:12px;word-break:break-all;margin-bottom:20px;color:#333;text-align:left}}
#gen-box button{{background:#1565C0;color:#fff;border:none;padding:10px 24px;border-radius:4px;font-size:14px;cursor:pointer}}
#gen-box button:hover{{background:#0D47A1}}
/* \u2500\u2500 Print: only current visible page \u2500\u2500 */
@media print{{
  @page{{margin:0;size:A4 portrait}}
  html,body{{margin:0!important;padding:0!important;background:white!important;overflow:hidden!important;height:{page_height_px}px!important}}
  .wrapper{{margin:0!important}}
  .page-img{{box-shadow:none!important}}
  .handle,.lbl,.del,#coords,.bar,#dlg,#overlay,#gen-overlay{{display:none!important}}
  .field{{border:none!important;background:transparent!important;box-shadow:none!important;padding:0!important;min-width:0!important;gap:0!important}}
}}
</style>
</head>
<body>

<div id="coords">x: \u2013, y: \u2013</div>

<div class="wrapper" id="W">
  <img class="page-img" id="IMG" src="" draggable="false">
</div>

<div class="bar">
  <div class="bar-left">
    <button class="btn-add" onclick="openDlg()">&#xFF0B; Feld</button>
    <button class="btn-nav" id="btn-back" onclick="goBack()" disabled>\u2190 Zur\u00fcck</button>
  </div>
  <div class="bar-center" id="page-label">Seite 1 / 1</div>
  <div class="bar-right">
    <span id="saved-flash">\u2713 Gespeichert</span>
    <button class="btn-nav" id="btn-next" onclick="goNext()">Weiter \u2192</button>
    <button class="btn-done" id="btn-done" onclick="done()" style="display:none">Fertig \u2713</button>
  </div>
</div>

<div id="overlay" onclick="closeDlg()"></div>
<div id="dlg">
  <h3>Neues Feld hinzuf\u00fcgen</h3>
  <label>Typ</label>
  <select id="dlg-type" onchange="onTypeChange()">
    <option value="text">Text</option>
    <option value="checkbox">Checkbox (\u2713 / \u2610)</option>
  </select>
  <label>Feldname</label>
  <input id="dlg-name" type="text" placeholder="z.B. Telefon" autocomplete="off">
  <div id="dlg-value-wrap">
    <label>Wert</label>
    <input id="dlg-value" type="text" placeholder="z.B. +49 30 123456" autocomplete="off">
  </div>
  <label>Schriftgr\u00f6\u00dfe (Punkte)</label>
  <input id="dlg-fs" type="number" value="{font_size}" min="5" max="28">
  <div class="dlg-btns">
    <button class="dlg-btn cancel" onclick="closeDlg()">Abbrechen</button>
    <button class="dlg-btn primary" onclick="addFromDlg()">Hinzuf\u00fcgen</button>
  </div>
</div>

<div id="gen-overlay">
  <div id="gen-box">
    <div id="gen-icon">\u2713</div>
    <div id="gen-title">PDF gespeichert</div>
    <code id="gen-path"></code>
    <button onclick="document.getElementById('gen-overlay').classList.remove('open')">\u00d7 Schlie\u00dfen</button>
  </div>
</div>

<script>
var PAGES       = {pages_json};   /* array of {{img_b64, fields: [...]}} */
var SCALE       = {scale_factor};
var DEFAULT_FS  = {font_size};
var current     = 0;
var W           = document.getElementById('W');
var IMG         = document.getElementById('IMG');
var N           = 0;

/* \u2500\u2500 Coordinate tracker \u2500\u2500 */
W.addEventListener('mousemove', function(e) {{
  var r = IMG.getBoundingClientRect();
  document.getElementById('coords').textContent =
    'x: ' + Math.round(e.clientX - r.left) + ',  y: ' + Math.round(e.clientY - r.top);
}});

/* \u2500\u2500 Click-to-create field \u2500\u2500 */
var _autoN = 0;
W.addEventListener('click', function(e) {{
  if (document.body.classList.contains('all-done')) return;
  if (e.target.closest && e.target.closest('.field')) return;
  var r = IMG.getBoundingClientRect();
  var x_px = Math.round(e.clientX - r.left);
  var y_px = Math.round(e.clientY - r.top);
  if (x_px < 0 || y_px < 0 || x_px > IMG.offsetWidth || y_px > IMG.offsetHeight) return;
  var existingFs = W.querySelector('.txt[data-rawfs]');
  var clickFs = existingFs ? parseFloat(existingFs.dataset.rawfs) : DEFAULT_FS;
  var box = mkField({{
    name: 'Feld ' + (++_autoN),
    value: '',
    x_px: x_px,
    y_px: y_px,
    font_size: clickFs
  }});
  box.style.top = (y_px - Math.round(box.offsetHeight / 2)) + 'px';
  var txt = box.querySelector('.txt');
  if (txt) {{ txt.focus(); }}
}});

/* \u2500\u2500 mkField \u2500\u2500 */
function mkField(f) {{
  var type = f.type || 'text';
  var box  = document.createElement('div');
  box.className = 'field';
  box.dataset.type = type;
  box.style.left = (f.x_px || 60) + 'px';
  box.style.top  = (f.y_px || 60) + 'px';
  var lbl = document.createElement('div');
  lbl.className = 'lbl';
  lbl.textContent = f.name;
  var hdl = document.createElement('div');
  hdl.className = 'handle';
  hdl.textContent = '\u28FF';
  hdl.title = 'Verschieben';
  var del = document.createElement('span');
  del.className = 'del';
  del.textContent = '\u2715';
  del.onclick = function() {{ box.remove(); }};
  if (type === 'checkbox') {{
    var checked = (f.value === '\u2713' || f.value === 'X' || f.value === 'x' || !!f.checked);
    var cb = document.createElement('div');
    cb.className = 'cb';
    cb.dataset.name    = f.name;
    cb.dataset.fs      = f.font_size || DEFAULT_FS;
    cb.dataset.checked = checked ? '1' : '0';
    cb.textContent     = checked ? '\u2713' : '\u2610';
    cb.onclick = function() {{
      var c = this.dataset.checked === '1';
      this.dataset.checked = c ? '0' : '1';
      this.textContent     = c ? '\u2610' : '\u2713';
    }};
    box.append(lbl, hdl, cb, del);
  }} else {{
    var txt = document.createElement('div');
    txt.className = 'txt';
    txt.contentEditable = 'true';
    txt.textContent = f.value || '';
    txt.dataset.name = f.name;
    var fs = f.font_size || DEFAULT_FS;
    txt.dataset.rawfs = fs;
    txt.dataset.fs   = Math.round(fs * 1.15);
    txt.style.fontSize = Math.round(fs * 1.15) + 'px';
    box.append(lbl, hdl, txt, del);
  }}
  W.appendChild(box);
  drag(box, hdl);
  N++;
  return box;
}}

/* \u2500\u2500 Drag \u2500\u2500 */
function drag(el, hdl) {{
  var sx, sy, sl, st;
  hdl.addEventListener('mousedown', function(e) {{
    e.preventDefault();
    sx = e.clientX; sy = e.clientY;
    sl = parseInt(el.style.left) || 0;
    st = parseInt(el.style.top)  || 0;
    el.classList.add('dragging');
    function mv(e) {{
      el.style.left = (sl + e.clientX - sx) + 'px';
      el.style.top  = (st + e.clientY - sy) + 'px';
    }}
    function up() {{
      el.classList.remove('dragging');
      document.removeEventListener('mousemove', mv);
      document.removeEventListener('mouseup',   up);
    }}
    document.addEventListener('mousemove', mv);
    document.addEventListener('mouseup',   up);
  }});
}}

/* \u2500\u2500 Serialize current page's fields \u2500\u2500 */
function collectFields() {{
  var result = [];
  document.querySelectorAll('.field').forEach(function(box) {{
    var type = box.dataset.type || 'text';
    if (type === 'checkbox') {{
      var cb = box.querySelector('.cb');
      result.push({{name: cb.dataset.name, type: 'checkbox',
        value: cb.dataset.checked === '1' ? '\u2713' : '',
        x_px: parseInt(box.style.left), y_px: parseInt(box.style.top),
        font_size: parseFloat(cb.dataset.fs)}});
    }} else {{
      var txt = box.querySelector('.txt');
      result.push({{name: txt.dataset.name, type: 'text',
        value: txt.textContent.trim(),
        x_px: parseInt(box.style.left), y_px: parseInt(box.style.top),
        font_size: parseFloat(txt.dataset.fs)}});
    }}
  }});
  return result;
}}

/* \u2500\u2500 Navigate to page idx — does NOT auto-save (call saveCurrent() before if needed) \u2500\u2500 */
function goTo(idx) {{
  current = idx;
  IMG.src = 'data:image/png;base64,' + PAGES[idx].img_b64;
  W.querySelectorAll('.field').forEach(function(el) {{ el.remove(); }});
  PAGES[idx].fields.forEach(function(f) {{ mkField(f); }});
  document.getElementById('btn-back').disabled = (idx === 0);
  var isLast = (idx === PAGES.length - 1);
  document.getElementById('btn-next').style.display = isLast ? 'none' : '';
  document.getElementById('btn-done').style.display = isLast ? '' : 'none';
  document.getElementById('page-label').textContent = 'Seite ' + (idx + 1) + ' / ' + PAGES.length;
  window.scrollTo(0, 0);
}}

/* \u2500\u2500 Save current page fields back into PAGES array \u2500\u2500 */
function saveCurrent() {{
  PAGES[current].fields = collectFields();
}}

/* \u2500\u2500 Flash "Saved" indicator \u2500\u2500 */
function flashSaved() {{
  var el = document.getElementById('saved-flash');
  el.classList.add('show');
  setTimeout(function() {{ el.classList.remove('show'); }}, 1400);
}}

function goNext() {{
  if (current >= PAGES.length - 1) return;
  saveCurrent();
  flashSaved();
  goTo(current + 1);
}}

function goBack() {{
  if (current <= 0) return;
  saveCurrent();
  goTo(current - 1);
}}

function done() {{
  saveCurrent();
  var pages = {{}};
  PAGES.forEach(function(p, i) {{ pages[String(i)] = p.fields; }});
  window.__final_result__ = {{scale_factor: SCALE, pages: pages}};
  var btn = document.getElementById('btn-done');
  btn.textContent = '\u23f3 PDF\u2026';
  btn.disabled = true;
  document.body.classList.add('all-done');
  fetch('http://127.0.0.1:7789/generate', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{url: window.location.href, n_pages: PAGES.length, fields: pages}})
  }}).then(function(r) {{ return r.json(); }})
    .then(function(data) {{
      if (data.status === 'error') throw new Error(data.message);
      btn.textContent = '\u2713 Fertig';
      document.getElementById('gen-path').textContent = data.output_path;
      document.getElementById('gen-overlay').classList.add('open');
    }}).catch(function(err) {{
      btn.textContent = 'Fertig \u2713';
      btn.disabled = false;
      document.body.classList.remove('all-done');
      alert('PDF-Fehler: ' + err.message);
    }});
}}

/* \u2500\u2500 Dialog \u2500\u2500 */
function openDlg() {{
  document.getElementById('overlay').classList.add('open');
  document.getElementById('dlg').classList.add('open');
  setTimeout(function() {{ document.getElementById('dlg-name').focus(); }}, 60);
}}
function closeDlg() {{
  document.getElementById('overlay').classList.remove('open');
  document.getElementById('dlg').classList.remove('open');
}}
function onTypeChange() {{
  var isChk = document.getElementById('dlg-type').value === 'checkbox';
  var wrap  = document.getElementById('dlg-value-wrap');
  wrap.style.opacity       = isChk ? '0.35' : '1';
  wrap.style.pointerEvents = isChk ? 'none' : '';
}}
document.addEventListener('keydown', function(e) {{
  if (e.key === 'Escape') closeDlg();
}});
['dlg-name','dlg-value','dlg-fs'].forEach(function(id) {{
  document.getElementById(id).addEventListener('keydown', function(e) {{
    if (e.key === 'Enter') addFromDlg();
  }});
}});
function addFromDlg() {{
  var name  = document.getElementById('dlg-name').value.trim();
  var type  = document.getElementById('dlg-type').value;
  var value = (type === 'checkbox') ? '' : document.getElementById('dlg-value').value.trim();
  var fs    = parseFloat(document.getElementById('dlg-fs').value) || DEFAULT_FS;
  if (!name) {{ document.getElementById('dlg-name').focus(); return; }}
  var r    = IMG.getBoundingClientRect();
  var x_px = Math.min(IMG.offsetWidth  - 70, Math.max(10, Math.round(window.scrollX + window.innerWidth  / 2 - r.left - 80)));
  var y_px = Math.min(IMG.offsetHeight - 30, Math.max(10, Math.round(window.scrollY + window.innerHeight / 2 - r.top  - 10)));
  mkField({{name: name, type: type, value: value, x_px: x_px, y_px: y_px, font_size: fs}});
  closeDlg();
  document.getElementById('dlg-type').value  = 'text';
  document.getElementById('dlg-name').value  = '';
  document.getElementById('dlg-value').value = '';
  document.getElementById('dlg-fs').value    = DEFAULT_FS;
  onTypeChange();
}}

/* \u2500\u2500 Init: load first page \u2500\u2500 */
goTo(0);
</script>

</body>
</html>
"""


def cmd_editor(args: argparse.Namespace) -> None:
    png_path = Path(args.png)
    fields = json.loads(args.fields)
    output_html = Path(args.output)
    page_num = args.page
    total = args.total
    font_size = args.font_size

    img_b64 = base64.b64encode(png_path.read_bytes()).decode()
    btn_label = (
        "Fertig ✓"
        if page_num >= total
        else f"Weiter → Seite {page_num + 1}\u202f/\u202f{total}"
    )

    # Read PNG dimensions for print CSS overflow clipping
    import struct
    raw = png_path.read_bytes()
    page_width_px = struct.unpack(">I", raw[16:20])[0]
    page_height_px = struct.unpack(">I", raw[20:24])[0]

    html = EDITOR_HTML.format(
        page_num=page_num,
        total_pages=total,
        img_b64=img_b64,
        fields_json=json.dumps(fields),
        btn_label=btn_label,
        font_size=font_size,
        page_width_px=page_width_px,
        page_height_px=page_height_px,
    )

    output_html.write_text(html, encoding="utf-8")
    print(json.dumps({"html": str(output_html), "url": output_html.as_uri()}))


# ──────────────────────────────── editor-multi ────────────────────────────────


def cmd_editor_multi(args: argparse.Namespace) -> None:
    """Generate a single multi-page editor HTML with back/forth navigation."""
    import struct

    output_html = Path(args.output)
    font_size = args.font_size
    scale_factor = args.scale_factor

    # Per-page fields: JSON mapping page_index (str) → field list
    page_fields: dict[str, list] = {}
    if args.page_fields:
        page_fields = json.loads(args.page_fields)

    pages = []
    page_height_px = 1123  # fallback
    for i, png_str in enumerate(args.pngs):
        png_path = Path(png_str)
        raw = png_path.read_bytes()
        pw = struct.unpack(">I", raw[16:20])[0]
        ph = struct.unpack(">I", raw[20:24])[0]
        if i == 0:
            page_height_px = ph
        img_b64 = base64.b64encode(raw).decode()
        fields = page_fields.get(str(i), [])
        pages.append({"img_b64": img_b64, "fields": fields, "width_px": pw, "height_px": ph})

    html = MULTI_EDITOR_HTML.format(
        pages_json=json.dumps(pages),
        scale_factor=scale_factor,
        font_size=font_size,
        page_height_px=page_height_px,
    )
    output_html.write_text(html, encoding="utf-8")
    print(json.dumps({
        "html": str(output_html),
        "url": output_html.as_uri(),
        "total_pages": len(pages),
        "scale_factor": scale_factor,
    }))


# ─────────────────────────────────── fill ─────────────────────────────────────


def cmd_fill(args: argparse.Namespace) -> None:
    try:
        import fitz  # pymupdf
    except ImportError:
        sys.exit("ERROR: pymupdf not installed. Run: pip3 install pymupdf")

    pdf_path = Path(args.pdf)
    data = json.loads(Path(args.results).read_text())
    output_pdf = Path(args.output)

    scale_factor = float(data["scale_factor"])
    font_map = {"Helvetica": "helv", "Times-Roman": "tiro", "Courier": "cour"}

    doc = fitz.open(str(pdf_path))

    for page_key, fields in data["pages"].items():
        page_idx = int(page_key)
        page = doc[page_idx]

        for f in fields:
            value = (f.get("value") or "").strip()
            if not value:
                continue

            x_px = f["x_px"]
            y_px = f["y_px"]
            font_size = float(f.get("font_size", 10))
            font_name = font_map.get(f.get("font", "Helvetica"), "helv")

            # x_px, y_px: pixels from top-left of rendered image.
            # fitz insert_text Point(x, y): x from left, y from top of page (fitz top-left origin).
            # The field box top edge is at y_px; text baseline is ~80% of font_size below the top.
            x_fitz = x_px / scale_factor
            y_fitz = y_px / scale_factor + font_size * 0.8

            page.insert_text(
                fitz.Point(x_fitz, y_fitz),
                value,
                fontname=font_name,
                fontsize=font_size,
                color=(0, 0, 0),
            )

    doc.save(str(output_pdf))
    doc.close()
    print(json.dumps({"success": True, "output_pdf": str(output_pdf)}))


# ─────────────────────────────────── memory ───────────────────────────────────


def cmd_memory(args: argparse.Namespace) -> None:
    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    mem: dict = json.loads(MEMORY_PATH.read_text()) if MEMORY_PATH.exists() else {}

    if args.action == "get":
        print(json.dumps(mem.get(args.form_id, {}), indent=2))

    elif args.action == "set":
        mem[args.form_id] = json.loads(args.data)
        MEMORY_PATH.write_text(json.dumps(mem, indent=2, ensure_ascii=False))
        print(json.dumps({"saved": True, "form_id": args.form_id}))

    elif args.action == "list":
        print(json.dumps(list(mem.keys()), indent=2))


# ─────────────────────────────────── main ─────────────────────────────────────


# ─────────────────────────────── receiver ─────────────────────────────────────


def cmd_receiver(args: argparse.Namespace) -> None:
    """One-shot HTTP server on port 7789.

    POST /save/N  (body: base64-encoded PDF bytes)
        → saves page N PDF to <output>_N.pdf (or <output> if total=1).
        → exits after receiving `total` pages.

    Claude uses Playwright MCP browser_run_code on the open editor page to
    generate per-page PDFs via page.pdf() with print CSS, then POSTs each
    page here, then calls `filler.py merge` to combine them.
    """
    import base64 as _b64
    import http.server
    import threading

    output_base = Path(args.output)
    port = args.port
    total = args.pages
    received: list[str] = []
    _done = threading.Event()

    def _cors(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        handler.send_header("Access-Control-Allow-Headers", "Content-Type")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_OPTIONS(self):  # noqa: N802
            self.send_response(204)
            _cors(self)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            import subprocess
            import tempfile

            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)

            if self.path.rstrip("/") == "/generate":
                data = json.loads(body)
                url = data["url"]
                n_pages = int(data["n_pages"])
                fields = data["fields"]

                fields_fd, fields_tmp = tempfile.mkstemp(suffix="_fields.json")
                script_fd, script_tmp = tempfile.mkstemp(suffix="_gen.js")
                import os; os.close(fields_fd); os.close(script_fd)
                fields_file = Path(fields_tmp)
                script_file = Path(script_tmp)
                fields_file.write_text(json.dumps(fields))
                script_file.write_text(_PDF_GEN_JS.strip())

                try:
                    result = subprocess.run(
                        ["node", str(script_file), _PLAYWRIGHT_NODE_PATH,
                         url, str(n_pages), str(fields_file), str(output_base)],
                        capture_output=True, text=True, timeout=120,
                    )
                finally:
                    fields_file.unlink(missing_ok=True)
                    script_file.unlink(missing_ok=True)

                if result.returncode != 0:
                    err_msg = result.stderr.strip() or "unknown error"
                    resp = json.dumps({"status": "error", "message": err_msg}).encode()
                    self.send_response(500)
                    _cors(self)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                gen = json.loads(result.stdout.strip().split("\n")[-1])
                pdf_paths = gen["pdf_paths"]
                final_path = str(output_base)
                if len(pdf_paths) > 1:
                    _merge_pdfs(pdf_paths, final_path)
                    for p in pdf_paths:
                        try:
                            Path(p).unlink()
                        except OSError:
                            pass

                resp = json.dumps({"status": "ok", "output_path": final_path}).encode()
                self.send_response(200)
                _cors(self)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                # Write sentinel so pdf_receiver_wait can unblock
                sentinel = Path(str(output_base) + ".done.json")
                sentinel.write_text(json.dumps({"output_path": final_path}))
                print(json.dumps({"generated": final_path}), flush=True)
                _done.set()
                return

            # /save/N mode — base64 PDF bytes from browser_run_code
            parts = self.path.strip("/").split("/")
            page_idx = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
            if total == 1:
                out = output_base
            else:
                out = output_base.parent / f"{output_base.name}_{page_idx}.pdf"
            out.write_bytes(_b64.b64decode(body))
            self.send_response(200)
            _cors(self)
            self.end_headers()
            self.wfile.write(b"ok")
            received.append(str(out))
            print(json.dumps({"saved": str(out), "page": page_idx, "size": out.stat().st_size}), flush=True)
            if len(received) >= total:
                _done.set()

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ready")

        def log_message(self, *_):
            pass

    server = http.server.HTTPServer(("0.0.0.0", port), _Handler)
    server.timeout = 1
    print(json.dumps({"listening": port, "output": str(output_base)}), flush=True)
    while not _done.is_set():
        server.handle_request()
    print(json.dumps({"done": True, "output_path": str(output_base)}), flush=True)


# ───────────────────────────────── merge ──────────────────────────────────────


def cmd_merge(args: argparse.Namespace) -> None:
    """Merge multiple per-page PDFs into a single PDF using pypdf."""
    output_path = Path(args.output)
    _merge_pdfs(args.inputs, str(output_path))
    try:
        from pypdf import PdfReader
        pages = len(PdfReader(str(output_path)).pages)
    except Exception:
        pages = len(args.inputs)
    print(json.dumps({"output": str(output_path), "pages": pages}))


# ─────────────────────────────── preview ──────────────────────────────────────


def cmd_preview(args: argparse.Namespace) -> None:
    """Render one PDF page with numbered marker dots at given pixel coordinates.

    Used for iterative field-placement verification:
      1. Claude Vision detects fields → proposes x_px/y_px per field
      2. preview renders dots at those positions
      3. Claude Vision re-evaluates the PNG → adjusts coords
      4. Repeat until all dots confirmed correct
    """
    try:
        import fitz  # pymupdf
    except ImportError:
        sys.exit("ERROR: pymupdf not installed. Run: pip3 install pymupdf")

    pdf_path = Path(args.pdf)
    page_idx = args.page
    markers = json.loads(args.markers)
    output = Path(args.output)
    dpi = args.dpi
    scale = dpi / 72.0

    # Distinct colours (RGB 0-1) cycling for up to ~12 markers
    PALETTE = [
        (0.9, 0.1, 0.1),   # red
        (0.0, 0.7, 0.2),   # green
        (0.1, 0.4, 0.9),   # blue
        (0.9, 0.5, 0.0),   # orange
        (0.6, 0.0, 0.8),   # purple
        (0.0, 0.7, 0.7),   # teal
        (0.8, 0.0, 0.5),   # pink
    ]

    doc = fitz.open(str(pdf_path))
    page = doc[page_idx]

    for i, m in enumerate(markers):
        x_pt = m["x_px"] / scale
        y_pt = m["y_px"] / scale
        color = PALETTE[i % len(PALETTE)]
        label = str(m.get("n", i + 1))
        r = 7.0  # dot radius in PDF points

        # White halo for contrast on any background
        page.draw_circle(fitz.Point(x_pt, y_pt), r + 1.5,
                         color=(1, 1, 1), fill=(1, 1, 1), width=0)
        # Coloured filled dot
        page.draw_circle(fitz.Point(x_pt, y_pt), r,
                         color=color, fill=color, width=0)
        # Number centred in dot (white text)
        fs = 7.0
        tx = x_pt - fs * 0.3 * len(label)
        ty = y_pt + fs * 0.35
        page.insert_text(fitz.Point(tx, ty), label,
                         fontsize=fs, color=(1, 1, 1))
        # Field name to the right
        name = m.get("name", "")
        if name:
            page.insert_text(fitz.Point(x_pt + r + 3, y_pt + 3.5),
                             name, fontsize=7.0, color=color)

    mat = fitz.Matrix(scale, scale)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    pix.save(str(output))

    print(json.dumps({
        "output": str(output),
        "page": page_idx,
        "scale_factor": scale,
        "markers": len(markers),
    }))


# ─────────────────────────────── serve (MCP) ──────────────────────────────────


_MCP_TOOLS = [
    {
        "name": "pdf_render",
        "description": (
            "Render all pages of a PDF to PNG images. "
            "Returns page count, PNG paths, and scale_factor for coordinate conversion."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Absolute path to the PDF."},
                "output_dir": {"type": "string", "description": "Directory to write PNGs into."},
                "dpi": {"type": "integer", "default": 96, "description": "Render DPI (default 96)."},
            },
            "required": ["pdf_path", "output_dir"],
        },
    },
    {
        "name": "pdf_preview",
        "description": (
            "Render one PDF page with numbered coloured marker dots at given PIXEL coordinates "
            "(top-left origin, at 96 DPI by default). Use this to iteratively verify field "
            "placement: propose positions → render preview → evaluate visually → adjust → repeat. "
            "Returns the output PNG path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Absolute path to the PDF."},
                "page": {"type": "integer", "default": 0, "description": "0-based page index."},
                "markers": {
                    "type": "array",
                    "description": 'Marker list, e.g. [{"n":1,"name":"Vorname","x_px":125,"y_px":171}]',
                    "items": {
                        "type": "object",
                        "properties": {
                            "n": {"type": "integer"},
                            "name": {"type": "string"},
                            "x_px": {"type": "integer"},
                            "y_px": {"type": "integer"},
                        },
                        "required": ["x_px", "y_px"],
                    },
                },
                "output": {"type": "string", "description": "Output PNG path. Defaults to /tmp/preview_pN.png."},
                "dpi": {"type": "integer", "default": 96},
            },
            "required": ["pdf_path", "markers"],
        },
    },
    {
        "name": "pdf_editor_multi",
        "description": (
            "Generate a self-contained multi-page HTML editor for a PDF form. "
            "Embeds all page images as base64. Open it in a browser at http://127.0.0.1:7788/<filename> "
            "(requires `python3 -m http.server 7788 --directory /tmp` running), "
            "drag/edit fields, click Fertig → PDF is auto-generated via Node.js. "
            "Returns the HTML file path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pngs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Rendered PNG paths in page order (from pdf_render at 96 DPI).",
                },
                "output": {"type": "string", "description": "Output HTML path, e.g. /tmp/editor.html"},
                "scale_factor": {"type": "number", "default": 1.3333},
                "page_fields": {
                    "type": "object",
                    "description": 'Pre-filled fields per page: {"0":[{"name":"X","value":"Y","x_px":100,"y_px":200,"font_size":9}]}',
                },
                "font_size": {"type": "integer", "default": 12},
            },
            "required": ["pngs", "output"],
        },
    },
    {
        "name": "pdf_fill",
        "description": "Apply text overlays to a PDF and save the filled copy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Original PDF path."},
                "results": {
                    "type": "object",
                    "description": (
                        'Results object: {"scale_factor": 1.3333, "pages": {"0": '
                        '[{"name":"X","value":"Y","x_px":100,"y_px":200,"font_size":9}]}}'
                    ),
                },
                "output_pdf": {"type": "string", "description": "Output filled PDF path."},
            },
            "required": ["pdf_path", "results", "output_pdf"],
        },
    },
    {
        "name": "pdf_merge",
        "description": "Merge multiple per-page PDFs into a single PDF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inputs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Input PDF paths in order.",
                },
                "output": {"type": "string", "description": "Output merged PDF path."},
            },
            "required": ["inputs", "output"],
        },
    },
    {
        "name": "pdf_memory_get",
        "description": (
            "Retrieve saved field layout (positions + names) for a known form type. "
            "Returns the stored page_fields JSON ready for pdf_editor_multi."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "form_id": {"type": "string", "description": "Form identifier, e.g. 'commerzbank_selbstauskunft'"},
            },
            "required": ["form_id"],
        },
    },
    {
        "name": "pdf_memory_set",
        "description": (
            "Save verified field layout (positions + names) for a form type. "
            "Call after iterative preview confirms all marker positions are correct."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "form_id": {"type": "string", "description": "Form identifier."},
                "layout": {
                    "type": "object",
                    "description": 'page_fields object: {"0":[{"name":"X","x_px":100,"y_px":200,"font_size":9}]}',
                },
            },
            "required": ["form_id", "layout"],
        },
    },
    {
        "name": "pdf_receiver_start",
        "description": (
            "Start the PDF receiver HTTP server on port 7789 in the background. "
            "The receiver accepts POST /generate from the editor's Fertig button and "
            "auto-generates the final PDF via Node.js. Returns the server PID. "
            "The server exits automatically after PDF generation. "
            "Call pdf_receiver_wait after this to block until the user clicks Fertig."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "output": {"type": "string", "description": "Output PDF path, e.g. /tmp/filled.pdf"},
                "port": {"type": "integer", "default": 7789},
            },
            "required": ["output"],
        },
    },
    {
        "name": "pdf_receiver_wait",
        "description": (
            "Block until the user clicks Fertig in the editor and the PDF is generated. "
            "Call this right after pdf_receiver_start and pdf_editor_multi — it will return "
            "automatically with the output path once the PDF is ready. "
            "Timeout defaults to 600 seconds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "output": {"type": "string", "description": "Same output PDF path passed to pdf_receiver_start."},
                "timeout": {"type": "integer", "default": 600, "description": "Max seconds to wait."},
            },
            "required": ["output"],
        },
    },
]


def _mcp_call_tool(name: str, arguments: dict) -> str:
    """Dispatch a tool call and return the result as a JSON string."""
    import io
    import tempfile
    from contextlib import redirect_stdout

    # Tools that don't print but return directly
    if name == "pdf_memory_get":
        mem = json.loads(MEMORY_PATH.read_text()) if MEMORY_PATH.exists() else {}
        return json.dumps({"form_id": arguments["form_id"], "layout": mem.get(arguments["form_id"], {})}, indent=2)

    if name == "pdf_memory_set":
        MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        mem = json.loads(MEMORY_PATH.read_text()) if MEMORY_PATH.exists() else {}
        mem[arguments["form_id"]] = arguments["layout"]
        MEMORY_PATH.write_text(json.dumps(mem, indent=2, ensure_ascii=False))
        return json.dumps({"saved": True, "form_id": arguments["form_id"]})

    if name == "pdf_receiver_start":
        import subprocess
        sentinel = Path(str(arguments["output"]) + ".done.json")
        if sentinel.exists():
            sentinel.unlink()
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()),
             "receiver", arguments["output"],
             "--port", str(arguments.get("port", 7789))],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        raw = proc.stdout.readline().decode().strip() if proc.stdout else ""
        result = json.loads(raw) if raw else {}
        result["pid"] = proc.pid
        return json.dumps(result, indent=2)

    if name == "pdf_receiver_wait":
        import time
        sentinel = Path(str(arguments["output"]) + ".done.json")
        timeout = int(arguments.get("timeout", 600))
        deadline = time.time() + timeout
        while time.time() < deadline:
            if sentinel.exists():
                data = json.loads(sentinel.read_text())
                sentinel.unlink(missing_ok=True)
                return json.dumps({"done": True, "output_path": data["output_path"]})
            time.sleep(1)
        return json.dumps({"done": False, "error": "timeout"})

    # Tools that print JSON to stdout — capture via redirect
    buf = io.StringIO()
    with redirect_stdout(buf):
        if name == "pdf_render":
            cmd_render(argparse.Namespace(
                pdf=arguments["pdf_path"],
                output_dir=arguments["output_dir"],
                dpi=int(arguments.get("dpi", 96)),
            ))

        elif name == "pdf_preview":
            page = int(arguments.get("page", 0))
            cmd_preview(argparse.Namespace(
                pdf=arguments["pdf_path"],
                page=page,
                markers=json.dumps(arguments["markers"]),
                output=arguments.get("output", f"/tmp/preview_p{page}.png"),
                dpi=int(arguments.get("dpi", 96)),
            ))

        elif name == "pdf_editor_multi":
            pf = arguments.get("page_fields")
            cmd_editor_multi(argparse.Namespace(
                pngs=arguments["pngs"],
                output=arguments["output"],
                scale_factor=float(arguments.get("scale_factor", 1.3333)),
                page_fields=json.dumps(pf) if pf else None,
                font_size=int(arguments.get("font_size", 12)),
            ))
            # Append HTTP server note
            result = json.loads(buf.getvalue().strip())
            fname = Path(result["html"]).name
            result["url"] = f"http://127.0.0.1:7788/{fname}"
            result["note"] = "Ensure HTTP server: python3 -m http.server 7788 --directory /tmp"
            return json.dumps(result, indent=2)

        elif name == "pdf_fill":
            results_data = arguments["results"]
            fd, tmp = tempfile.mkstemp(suffix=".json")
            import os; os.close(fd)
            try:
                Path(tmp).write_text(json.dumps(results_data))
                cmd_fill(argparse.Namespace(
                    pdf=arguments["pdf_path"],
                    results=tmp,
                    output=arguments["output_pdf"],
                ))
            finally:
                Path(tmp).unlink(missing_ok=True)

        elif name == "pdf_merge":
            cmd_merge(argparse.Namespace(
                inputs=arguments["inputs"],
                output=arguments["output"],
            ))

        else:
            raise ValueError(f"Unknown tool: {name}")

    return buf.getvalue().strip()


def cmd_serve(_args: argparse.Namespace) -> None:
    """MCP stdio server (JSON-RPC 2.0, newline-delimited)."""

    def _send(msg: dict) -> None:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    def _respond(req_id, result: dict) -> None:
        _send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _error(req_id, code: int, message: str) -> None:
        _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            continue

        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method == "initialize":
            _respond(req_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pdf-filler", "version": "1.0"},
            })

        elif method in ("notifications/initialized", "initialized"):
            pass  # notification — no response

        elif method == "tools/list":
            _respond(req_id, {"tools": _MCP_TOOLS})

        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                text = _mcp_call_tool(tool_name, tool_args)
                _respond(req_id, {"content": [{"type": "text", "text": text}]})
            except Exception as exc:
                _respond(req_id, {"content": [{"type": "text", "text": json.dumps({"error": str(exc)})}]})

        elif req_id is not None:
            _error(req_id, -32601, f"Method not found: {method}")


# ──────────────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="PDF Form Filler Helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # ── render
    r = sub.add_parser("render", help="Render PDF pages to PNG")
    r.add_argument("pdf", help="Input PDF path")
    r.add_argument("output_dir", help="Directory for output PNGs")
    r.add_argument("--dpi", type=int, default=96, help="Render resolution (default 96 = browser print DPI, fits A4 in Playwright PDF without scaling)")

    # ── editor
    e = sub.add_parser("editor", help="Generate self-contained HTML editor for one page")
    e.add_argument("png", help="Rendered PNG path for this page")
    e.add_argument("fields", help='JSON string: [{"name","value","x_px","y_px","font_size"}]')
    e.add_argument("output", help="Output HTML file path")
    e.add_argument("--page", type=int, default=1, help="1-based page number (display only)")
    e.add_argument("--total", type=int, default=1, help="Total page count (display only)")
    e.add_argument("--font-size", type=int, default=12, help="Default font size in pts")

    # ── editor-multi
    em = sub.add_parser("editor-multi", help="Generate multi-page editor HTML (all pages, back/forth navigation)")
    em.add_argument("pngs", nargs="+", help="Rendered PNG paths in page order")
    em.add_argument("--output", required=True, help="Output HTML file path")
    em.add_argument("--scale-factor", type=float, default=1.3333, help="scale_factor from render (default 1.3333 for 96 DPI)")
    em.add_argument("--page-fields", default=None, help='JSON object mapping page index (str) → fields array, e.g. {"0":[...],"1":[...]}')
    em.add_argument("--font-size", type=int, default=12, help="Default font size in pts")

    # ── fill
    f = sub.add_parser("fill", help="Create filled PDF from collected results")
    f.add_argument("pdf", help="Original PDF path")
    f.add_argument("results", help='Path to results JSON file (see format in module docstring)')
    f.add_argument("output", help="Output PDF path")

    # ── memory
    m = sub.add_parser("memory", help="Store/recall field positions per form type")
    m.add_argument("action", choices=["get", "set", "list"])
    m.add_argument("form_id", nargs="?", help="Form identifier")
    m.add_argument("data", nargs="?", help="JSON string (for 'set' action)")

    # ── receiver: one-shot HTTP server to receive a Playwright-generated PDF
    rcv = sub.add_parser("receiver", help="Start one-shot HTTP server on port 7789 to receive Playwright PDF bytes (base64 POST)")
    rcv.add_argument("output", help="Output PDF path (also used as stem for _result.json)")
    rcv.add_argument("--port", type=int, default=7789, help="Port to listen on (default 7789)")
    rcv.add_argument("--pages", type=int, default=1, help="Legacy /save/N mode: number of pages to expect")

    # ── merge: combine per-page PDFs into one
    mg = sub.add_parser("merge", help="Merge per-page PDFs into a single PDF")
    mg.add_argument("inputs", nargs="+", help="Input PDF paths (in order)")
    mg.add_argument("output", help="Output merged PDF path")

    # ── preview: render page with marker dots for iterative field placement
    pv = sub.add_parser("preview", help="Render PDF page with numbered marker dots at given pixel coords")
    pv.add_argument("pdf", help="Input PDF path")
    pv.add_argument("--page", type=int, default=0, help="0-based page index (default 0)")
    pv.add_argument("--markers", required=True,
                    help='JSON array: [{"n":1,"name":"Vorname","x_px":125,"y_px":171}, ...]')
    pv.add_argument("--output", required=True, help="Output PNG path")
    pv.add_argument("--dpi", type=int, default=96, help="Render DPI (default 96, matches editor)")

    # ── serve: MCP stdio server
    sub.add_parser("serve", help="Run as MCP stdio server (JSON-RPC 2.0)")

    args = parser.parse_args()

    if args.cmd == "render":
        cmd_render(args)
    elif args.cmd == "editor":
        cmd_editor(args)
    elif args.cmd == "editor-multi":
        cmd_editor_multi(args)
    elif args.cmd == "fill":
        cmd_fill(args)
    elif args.cmd == "memory":
        cmd_memory(args)
    elif args.cmd == "receiver":
        cmd_receiver(args)
    elif args.cmd == "merge":
        cmd_merge(args)
    elif args.cmd == "preview":
        cmd_preview(args)
    elif args.cmd == "serve":
        cmd_serve(args)


if __name__ == "__main__":
    main()
