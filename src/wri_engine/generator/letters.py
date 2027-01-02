"""Synthetic decision letters, as Word files and PDFs, for the classifier's text extraction.

A client's discipline file often holds the decision letter rather than a tidy row. The
classifier has to read the charge, the incident date, the decision date, the penalty and the
suspension days out of it. So a sample of the formal actions (not documented counseling) get
a letter, written in three layouts, each in both formats:

* **memo**: TO / FROM / DATE / RE, then paragraphs; dates written "March 3, 2025".
* **form**: a notice laid out as a table of labels and values; dates "03/03/2025".
* **letter**: a plain letter, the facts inside sentences; dates "the 3rd day of March, 2025".

The Word files are written as plain Office Open XML, so no new dependency is needed. The PDFs
use reportlab, which the reports already use. Both are byte-for-byte the same for the same
seed: the Word files carry a fixed timestamp, and the PDFs are written in reportlab's
invariant mode.

What each letter says is written to `truth/letters.csv`. A letter identifies the employee
by number only; no person is named.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from xml.sax.saxutils import escape

from wri_engine.generator.generate import _parse

KEY_COLUMNS = [
    "file",
    "ACTN_NBR",
    "layout",
    "format",
    "expected_category",
    "secondary_categories",
    "incident_date",
    "decision_date",
    "action_type",
    "suspension_days",
]
_FIXED_TIME = (1980, 1, 1, 0, 0, 0)
_NUMBERS = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
]
_TENS = {20: "twenty", 30: "thirty", 40: "forty"}


def _words(n: int) -> str:
    if n < len(_NUMBERS):
        return _NUMBERS[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens * 10] + (f"-{_NUMBERS[ones]}" if ones else "")


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _long(day: date) -> str:
    return f"{day.strftime('%B')} {day.day}, {day.year}"


def _penalty(action_type: str, days: int) -> str:
    if action_type.startswith("suspension"):
        return f"a suspension without pay of {_words(days)} ({days}) workdays"
    return {
        "written_reprimand": "a written reprimand, to be placed in your personnel file",
        "demotion": "demotion to the next lower classification",
        "removal": "removal from county service",
    }[action_type]


# ---------------------------------------------------------------------------
# what each layout says
# ---------------------------------------------------------------------------
def _content(layout: str, facts: dict) -> dict:
    """Headings, paragraphs and (for the form) a table, in reading order."""
    charge = facts["charge"]
    charge = charge[:1].upper() + charge[1:]
    if not charge.endswith("."):
        charge += "."
    incident, decided = facts["incident"], facts["decided"]
    penalty = _penalty(facts["action_type"], facts["days"])
    header = ["HARLOW COUNTY", facts["department"], "Office of Human Resources"]
    if layout == "memo":
        return {
            "header": header + ["MEMORANDUM"],
            "lines": [
                f"TO: Employee No. {facts['employee']}",
                "FROM: Department Head",
                f"DATE: {_long(decided)}",
                f"RE: Notice of Decision, Case {facts['action']}",
            ],
            "paragraphs": [
                "This memo confirms the decision in the matter above. The charge sustained "
                f"is as follows. {charge} The incident occurred on {_long(incident)}.",
                f"The penalty is {penalty}. You may have the right to appeal this decision "
                "under the applicable agreement or rules.",
            ],
            "table": [],
        }
    if layout == "form":
        return {
            "header": header + ["NOTICE OF DISCIPLINARY ACTION"],
            "lines": [],
            "paragraphs": ["The following action has been taken."],
            "table": [
                ("Case number", facts["action"]),
                ("Employee number", facts["employee"]),
                ("Date of incident", incident.strftime("%m/%d/%Y")),
                ("Charge", charge),
                ("Action taken", penalty[:1].upper() + penalty[1:]),
                ("Days of suspension", str(facts["days"])),
                ("Date of decision", decided.strftime("%m/%d/%Y")),
            ],
        }
    return {
        "header": header,
        "lines": [_long(decided), "", f"Employee No. {facts['employee']}", ""],
        "paragraphs": [
            f"Dear Employee No. {facts['employee']}:",
            f"On the {_ordinal(incident.day)} day of {incident.strftime('%B')}, "
            f"{incident.year}, the following occurred. {charge}",
            "After review of the record, the charge is sustained. You are hereby notified of "
            f"{penalty}. This decision was made on the {_ordinal(decided.day)} day of "
            f"{decided.strftime('%B')}, {decided.year} (case {facts['action']}).",
            "Human Resources Director",
        ],
        "table": [],
    }


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------
_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)
_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/>'
    "</Relationships>"
)


def _w_paragraph(text: str, bold: bool = False) -> str:
    props = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return f'<w:p><w:r>{props}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'


def _w_table(rows: list[tuple[str, str]]) -> str:
    cells = []
    for label, value in rows:
        cells.append(
            "<w:tr>"
            + "".join(
                f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/></w:tcPr>'
                f"{_w_paragraph(text, bold=bold)}</w:tc>"
                for text, width, bold in ((label, 3000, True), (value, 6000, False))
            )
            + "</w:tr>"
        )
    border = "".join(
        f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    return (
        f"<w:tbl><w:tblPr><w:tblBorders>{border}</w:tblBorders></w:tblPr>"
        '<w:tblGrid><w:gridCol w:w="3000"/><w:gridCol w:w="6000"/></w:tblGrid>'
        + "".join(cells)
        + "</w:tbl>"
    )


def docx_bytes(content: dict) -> bytes:
    body = [_w_paragraph(h, bold=True) for h in content["header"]]
    body += [_w_paragraph(line) for line in content["lines"]]
    body += [_w_paragraph(p) for p in content["paragraphs"]]
    if content["table"]:
        body.append(_w_table(content["table"]))
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>" + "".join(body) + "<w:sectPr/></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in (
            ("[Content_Types].xml", _CONTENT_TYPES),
            ("_rels/.rels", _RELS),
            ("word/document.xml", document),
        ):
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, text)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def pdf_bytes(content: dict) -> bytes:
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=letter, invariant=1)
    width, height = letter
    left, y = 72, height - 72
    for heading in content["header"]:
        page.setFont("Helvetica-Bold", 12)
        page.drawString(left, y, heading)
        y -= 16
    y -= 8
    page.setFont("Helvetica", 10.5)
    for line in content["lines"]:
        page.drawString(left, y, line)
        y -= 14
    for paragraph in content["paragraphs"]:
        y -= 6
        for line in simpleSplit(paragraph, "Helvetica", 10.5, width - 2 * left):
            page.drawString(left, y, line)
            y -= 14
    if content["table"]:
        y -= 10
        for label, value in content["table"]:
            lines = simpleSplit(value, "Helvetica", 10.5, width - 2 * left - 150)
            top = y + 11
            page.setFont("Helvetica-Bold", 10.5)
            page.drawString(left + 4, y, label)
            page.setFont("Helvetica", 10.5)
            for line in lines:
                page.drawString(left + 154, y, line)
                y -= 14
            page.rect(left, y + 11, width - 2 * left, top - (y + 11))
            page.line(left + 150, top, left + 150, y + 11)
            y -= 4
    page.showPage()
    page.save()
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# writing them
# ---------------------------------------------------------------------------
def write_letters(layers, clean: dict[str, str]) -> None:
    gen, rng = layers.gen, layers.rng
    spec = layers.s["letters"]
    action_of = gen.mapping["codes"]["action_type"]
    candidates = sorted(
        row["ACTN_NBR"]
        for row in gen.actions
        if row["EMP_NBR"] in gen.by_id and action_of[row["ACTN_CD"]] != "documented_counseling"
    )
    chosen = sorted(rng.sample(candidates, min(int(spec["count"]), len(candidates))))
    rows = {r["ACTN_NBR"]: r for r in gen.actions}
    layouts, formats = list(spec["layouts"]), list(spec["formats"])
    key_rows = []
    for index, action_id in enumerate(chosen):
        row = rows[action_id]
        emp = gen.by_id[row["EMP_NBR"]]
        layout = layouts[index % len(layouts)]
        fmt = formats[(index // len(layouts)) % len(formats)]
        facts = {
            "action": action_id,
            "employee": row["EMP_NBR"],
            "department": gen.org.departments[emp.role.department_id]["name"],
            "charge": clean[action_id],
            "incident": _parse(row["INCDT_DT"]),
            "decided": _parse(row["DECN_DT"]),
            "action_type": action_of[row["ACTN_CD"]],
            "days": int(row["SUSP_DAYS"] or 0),
        }
        content = _content(layout, facts)
        path = f"letters/{action_id}.{fmt}"
        layers.extra_files[path] = docx_bytes(content) if fmt == "docx" else pdf_bytes(content)
        expected = layers.expected[action_id]
        key_rows.append(
            {
                "file": path,
                "ACTN_NBR": action_id,
                "layout": layout,
                "format": fmt,
                "expected_category": expected["expected_category"],
                "secondary_categories": expected["secondary_categories"],
                "incident_date": facts["incident"].isoformat(),
                "decision_date": facts["decided"].isoformat(),
                "action_type": facts["action_type"],
                "suspension_days": facts["days"],
            }
        )
    from wri_engine.generator.ml_layers import csv_bytes

    layers.extra_files["truth/letters.csv"] = csv_bytes(KEY_COLUMNS, key_rows)
    layers.truth_notes["letters.csv"] = (
        "What each decision letter in letters/ says: its charge's category, dates, penalty "
        "and suspension days. For tests only."
    )
