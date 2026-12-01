"""Excel job tracker: data/job-tracker.xlsx, rebuilt from the ledger after every background cycle (`ap tracker`).

Sheets: Summary (formulas over the Applications sheet), Applications (one row per job sent), Needs You (open
items). The Response, Interview date and My notes columns on Applications are yours: each rebuild reads them back
from the existing file (matched by Job ID) and keeps them, so editing in Excel is safe. Close the file or reopen it
to see new rows; Excel does not reload a file that changed on disk while it is open.
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path

from . import db
from .config import data_path, settings

FONT = "Arial"
RESPONSES = ["Waiting", "Rejected", "Online assessment", "Phone screen", "Interview", "Offer", "Withdrawn"]
APP_COLS = [  # (header, width, yours)
    ("Job ID", 8, False), ("Applied", 17, False), ("Company", 26, False), ("Role", 42, False),
    ("Location", 22, False), ("Applied via", 14, False), ("Sent", 12, False), ("Match score", 11, False),
    ("Posting", 12, False), ("Confirmation", 50, False),
    ("Response", 18, True), ("Interview date", 15, True), ("My notes", 40, True),
]
USER_COLS = [h for h, _, yours in APP_COLS if yours]
CHANNEL_NAMES = {"other": "Company site", "linkedin": "LinkedIn", "indeed": "Indeed", "greenhouse": "Greenhouse",
                 "lever": "Lever", "ashby": "Ashby", "workday": "Workday", "smartrecruiters": "SmartRecruiters",
                 "bamboohr": "BambooHR", "icims": "iCIMS", "paylocity": "Paylocity", "taleo": "Taleo",
                 "jobvite": "Jobvite", "rippling": "Rippling", "successfactors": "SuccessFactors"}


def tracker_path() -> Path:
    p = (settings().section("tracker") or {}).get("path")
    return Path(os.path.expanduser(p)) if p else data_path("job-tracker.xlsx")


def _dt(ms):
    return datetime.fromtimestamp(ms / 1000) if ms else None


def _clean(text: str | None, limit: int = 300) -> str:
    t = " ".join((text or "").split())
    return t.removeprefix("page says: ")[:limit]


def _existing_user_values(path: Path) -> dict[int, dict]:
    """Response / Interview date / My notes the person typed, keyed by Job ID."""
    if not path.exists():
        return {}
    from openpyxl import load_workbook

    try:
        wb = load_workbook(path)
    except Exception:
        return {}
    if "Applications" not in wb.sheetnames:
        return {}
    ws = wb["Applications"]
    header = [c.value for c in ws[1]]
    try:
        id_col = header.index("Job ID")
    except ValueError:
        return {}
    cols = {h: header.index(h) for h in USER_COLS if h in header}
    out: dict[int, dict] = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or row[id_col] is None:
            continue
        vals = {h: row[i] for h, i in cols.items() if row[i] not in (None, "")}
        if vals:
            out[int(row[id_col])] = vals
    return out


def _rows(conn):
    apps = conn.execute(
        """SELECT j.id, a.finished_at, j.company, j.title, j.location, a.channel, a.result, j.score, j.url,
                  a.confirmation
           FROM applications a JOIN jobs j ON j.id = a.job_id
           WHERE a.result IN ('applied', 'unconfirmed')
             AND a.id = (SELECT MAX(a2.id) FROM applications a2 WHERE a2.job_id = j.id
                         AND a2.result IN ('applied', 'unconfirmed'))
           ORDER BY a.finished_at DESC"""
    ).fetchall()
    needs = conn.execute(
        """SELECT n.id, n.created_at, n.kind, j.company, j.title, n.message, COALESCE(j.apply_url, j.url) url
           FROM needs_user n LEFT JOIN jobs j ON j.id = n.job_id
           WHERE n.resolved_at IS NULL ORDER BY n.id DESC"""
    ).fetchall()
    return apps, needs


def build(path: Path | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.workbook.properties import CalcProperties
    from openpyxl.worksheet.datavalidation import DataValidation

    path = path or tracker_path()
    keep = _existing_user_values(path)
    conn = db.connect()
    apps, needs = _rows(conn)

    base = Font(name=FONT, size=10)
    bold = Font(name=FONT, size=10, bold=True)
    head_font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", start_color="1F3864")
    yours_fill = PatternFill("solid", start_color="FFF2CC")
    link_font = Font(name=FONT, size=10, color="0563C1", underline="single")
    thin = Border(bottom=Side(style="thin", color="D9D9D9"))

    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    ws = wb.create_sheet("Applications")
    nw = wb.create_sheet("Needs You")

    # ---------------------------------------------------------------- Applications
    for c, (h, w, yours) in enumerate(APP_COLS, 1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.font, cell.fill = head_font, head_fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.row_dimensions[1].height = 28
    col = {h: i for i, (h, _, _) in enumerate(APP_COLS, 1)}
    for r, a in enumerate(apps, 2):
        mine = keep.get(a["id"], {})
        values = {
            "Job ID": a["id"], "Applied": _dt(a["finished_at"]), "Company": a["company"], "Role": a["title"],
            "Location": a["location"] or "", "Applied via": CHANNEL_NAMES.get(a["channel"], (a["channel"] or "").title()),
            "Sent": "Confirmed" if a["result"] == "applied" else "Unconfirmed",
            "Match score": a["score"], "Posting": "Open" if a["url"] else "",
            "Confirmation": _clean(a["confirmation"]),
            "Response": mine.get("Response", "Waiting"), "Interview date": mine.get("Interview date"),
            "My notes": mine.get("My notes", ""),
        }
        for h, v in values.items():
            cell = ws.cell(row=r, column=col[h], value=v)
            cell.font, cell.border = base, thin
            cell.alignment = Alignment(vertical="top", wrap_text=h in ("Role", "Confirmation", "My notes"))
        ws.cell(row=r, column=col["Applied"]).number_format = "yyyy-mm-dd hh:mm"
        ws.cell(row=r, column=col["Interview date"]).number_format = "yyyy-mm-dd"
        ws.cell(row=r, column=col["Match score"]).number_format = "0"
        if a["url"]:
            link = ws.cell(row=r, column=col["Posting"])
            link.hyperlink, link.font = a["url"], link_font
        for h in USER_COLS:
            ws.cell(row=r, column=col[h]).fill = yours_fill
    last = max(len(apps) + 1, 2)
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(APP_COLS))}{last}"
    resp_col = get_column_letter(col["Response"])
    dv = DataValidation(type="list", formula1='"' + ",".join(RESPONSES) + '"', allow_blank=True,
                        showErrorMessage=False)
    ws.add_data_validation(dv)
    dv.add(f"{resp_col}2:{resp_col}5000")
    for word, color in (("Offer", "C6EFCE"), ("Interview", "DDEBF7"), ("Phone screen", "DDEBF7"),
                        ("Online assessment", "DDEBF7"), ("Rejected", "F2F2F2")):
        ws.conditional_formatting.add(f"{resp_col}2:{resp_col}5000",
                                      FormulaRule(formula=[f'${resp_col}2="{word}"'],
                                                  fill=PatternFill("solid", start_color=color)))

    # ---------------------------------------------------------------- Needs You
    ncols = [("Item", 7), ("Since", 17), ("What", 16), ("Company", 24), ("Role", 36), ("Details", 80), ("Link", 10)]
    for c, (h, w) in enumerate(ncols, 1):
        cell = nw.cell(row=1, column=c, value=h)
        cell.font, cell.fill = head_font, head_fill
        nw.column_dimensions[get_column_letter(c)].width = w
    for r, n in enumerate(needs, 2):
        vals = [n["id"], _dt(n["created_at"]), n["kind"].replace("_", " "), n["company"] or "", n["title"] or "",
                _clean(n["message"], 500), "Open" if n["url"] else ""]
        for c, v in enumerate(vals, 1):
            cell = nw.cell(row=r, column=c, value=v)
            cell.font, cell.border = base, thin
            cell.alignment = Alignment(vertical="top", wrap_text=c in (5, 6))
        nw.cell(row=r, column=2).number_format = "yyyy-mm-dd hh:mm"
        if n["url"]:
            link = nw.cell(row=r, column=7)
            link.hyperlink, link.font = n["url"], link_font
    nw.freeze_panes = "A2"
    nw.auto_filter.ref = f"A1:G{max(len(needs) + 1, 2)}"
    note = nw.cell(row=len(needs) + 3, column=1,
                   value="Fix with: ap needs list / ap needs open <item> / ap needs code <item> <CODE> / "
                         "ap needs retry <item>")
    note.font = Font(name=FONT, size=9, italic=True, color="808080")

    # ---------------------------------------------------------------- Summary (formulas)
    A = "Applications"
    applied, sent, via, response = (f"{A}!${get_column_letter(col[h])}$2:${get_column_letter(col[h])}$5000"
                                    for h in ("Applied", "Sent", "Applied via", "Response"))
    goal = int((settings().section("apply").get("daily_cap") or {}).get("total", 30))
    summary.column_dimensions["A"].width = 30
    summary.column_dimensions["B"].width = 14
    summary.column_dimensions["C"].width = 4
    summary.column_dimensions["D"].width = 22
    summary.column_dimensions["E"].width = 12
    t = summary.cell(row=1, column=1, value="Job search tracker")
    t.font = Font(name=FONT, size=14, bold=True)
    summary.cell(row=2, column=1, value="Rebuilt automatically by the autopilot; last update:").font = \
        Font(name=FONT, size=9, color="808080")
    stamp = summary.cell(row=2, column=2, value=datetime.now())
    stamp.font, stamp.number_format = Font(name=FONT, size=9, color="808080"), "yyyy-mm-dd hh:mm"

    rows = [
        ("Applications sent (total)", f"=COUNTA({A}!$A$2:$A$5000)", "0"),
        ("  confirmed by the site", f'=COUNTIF({sent},"Confirmed")', "0"),
        ("  sent, not confirmed", f'=COUNTIF({sent},"Unconfirmed")', "0"),
        ("Sent today", f"=COUNTIFS({applied},\">=\"&TODAY(),{applied},\"<\"&TODAY()+1)", "0"),
        ("Daily goal", goal, "0"),
        ("Today vs goal", "=IF(B8=0,0,B7/B8)", "0%"),
        ("Sent in the last 7 days", f"=COUNTIFS({applied},\">=\"&TODAY()-6)", "0"),
        ("Responses so far (not Waiting)", f'=COUNTA({response})-COUNTIF({response},"Waiting")', "0"),
        ("Response rate", "=IF(B4=0,0,B11/B4)", "0.0%"),
        ("Open needs-you items", "=COUNT('Needs You'!$A$2:$A$5000)", "0"),
    ]
    for i, (label, value, fmt) in enumerate(rows, 4):
        lc = summary.cell(row=i, column=1, value=label)
        lc.font = bold if not label.startswith("  ") else base
        vc = summary.cell(row=i, column=2, value=value)
        vc.font, vc.number_format = base, fmt
    summary.cell(row=8, column=2).font = Font(name=FONT, size=10, color="0000FF")
    summary.cell(row=8, column=3, value="from your settings (apply.daily_cap.total)").font = \
        Font(name=FONT, size=9, color="808080")

    summary.cell(row=4, column=4, value="By response").font = bold
    for i, word in enumerate(RESPONSES, 5):
        summary.cell(row=i, column=4, value=word).font = base
        c = summary.cell(row=i, column=5, value=f'=COUNTIF({response},D{i})')
        c.font, c.number_format = base, "0"
    start = 5 + len(RESPONSES) + 1
    summary.cell(row=start, column=4, value="By where you applied").font = bold
    channels = sorted({CHANNEL_NAMES.get(a["channel"], (a["channel"] or "").title()) for a in apps})
    for i, ch in enumerate(channels, start + 1):
        summary.cell(row=i, column=4, value=ch).font = base
        c = summary.cell(row=i, column=5, value=f'=COUNTIF({via},D{i})')
        c.font, c.number_format = base, "0"

    legend_row = max(start + len(channels) + 2, 16)
    summary.cell(row=legend_row, column=1, value="How to use").font = bold
    for k, line in enumerate([
        "Applications: one row per job the autopilot sent, newest first. Click Open to see the posting.",
        "Yellow columns are yours: set Response from the list, add an interview date and notes.",
        "Your entries are kept when the autopilot rebuilds the file (it matches rows by Job ID).",
        "Excel doesn't reload a file that changed while open: close and reopen to see new rows.",
    ], legend_row + 1):
        summary.cell(row=k, column=1, value=line).font = Font(name=FONT, size=9, color="595959")

    wb.calculation = CalcProperties(fullCalcOnLoad=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
    os.close(fd)
    wb.save(tmp)
    os.replace(tmp, path)  # atomic: never a half-written file
    return path
