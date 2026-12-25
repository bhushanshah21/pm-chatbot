"""Generate the PM advisor sample PDF set and its ground-truth manifest.

Usage: python3 generate_sample_pdfs.py [output_dir]
Default output: /mnt/project-files/pm-advisor/sample-pdfs
"""
import csv
import json
import shutil
import sys
from decimal import Decimal as D
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sample_data as sd  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/mnt/project-files/pm-advisor/sample-pdfs")
FOOTER = "SAMPLE DATA - fictional names and figures for ingestion testing only"

ss = getSampleStyleSheet()
S = {
    "body": ParagraphStyle("body", parent=ss["BodyText"], fontName="Helvetica", fontSize=9.5, leading=12.5),
    "small": ParagraphStyle("small", parent=ss["BodyText"], fontName="Helvetica", fontSize=8, leading=10),
    "h1": ParagraphStyle("h1", parent=ss["Title"], fontName="Helvetica-Bold", fontSize=17, leading=21, spaceAfter=4),
    "h1c": ParagraphStyle("h1c", parent=ss["Title"], fontName="Times-Bold", fontSize=18, leading=22, alignment=TA_CENTER),
    "h2": ParagraphStyle("h2", parent=ss["Heading2"], fontName="Helvetica-Bold", fontSize=11.5, leading=14, spaceBefore=10, spaceAfter=4, textColor=colors.HexColor("#1F3A5F")),
    "h2t": ParagraphStyle("h2t", parent=ss["Heading2"], fontName="Times-Bold", fontSize=11.5, leading=14, spaceBefore=9, spaceAfter=3),
    "bodyt": ParagraphStyle("bodyt", parent=ss["BodyText"], fontName="Times-Roman", fontSize=10.5, leading=13.5),
    "cell": ParagraphStyle("cell", fontName="Helvetica", fontSize=8.5, leading=10.5),
    "cellb": ParagraphStyle("cellb", fontName="Helvetica-Bold", fontSize=8.5, leading=10.5),
    "cellr": ParagraphStyle("cellr", fontName="Helvetica", fontSize=8.5, leading=10.5, alignment=TA_RIGHT),
    "center": ParagraphStyle("center", parent=ss["BodyText"], fontName="Times-Roman", fontSize=10.5, alignment=TA_CENTER),
}
NAVY = colors.HexColor("#1F3A5F")
LIGHT = colors.HexColor("#E8EEF5")
GRID = colors.HexColor("#9AA7B5")


def money(x, cents=True):
    x = D(x)
    s = f"{abs(x):,.2f}" if cents else f"{abs(x):,.0f}"
    return f"(${s})" if x < 0 else f"${s}"


def qty(x):
    x = D(x)
    return f"{x:,.0f}" if x == x.to_integral_value() else f"{x:,.2f}"


def long_date(dt):
    return dt.strftime("%B %d, %Y").replace(" 0", " ")


def us_date(dt):
    return dt.strftime("%m/%d/%Y")


def P(text, style="cell"):
    return Paragraph(text, S[style])


class NumberedCanvas(rl_canvas.Canvas):
    """Adds 'Page X of Y', a document id and the sample-data footer to every page."""

    def __init__(self, *args, doc_id="", **kwargs):
        super().__init__(*args, **kwargs)
        self._saved = []
        self.doc_id = doc_id

    def showPage(self):
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved)
        for state in self._saved:
            self.__dict__.update(state)
            self.setFont("Helvetica", 7.5)
            self.setFillColor(colors.HexColor("#666666"))
            self.drawString(0.75 * inch, 0.45 * inch, FOOTER)
            self.drawRightString(7.75 * inch, 0.45 * inch, f"{self.doc_id}  |  Page {self._pageNumber} of {total}")
            super().showPage()
        super().save()


def build_pdf(path, story, doc_id, title, landscape_size=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=letter, leftMargin=0.75 * inch, rightMargin=0.75 * inch,
                            topMargin=0.7 * inch, bottomMargin=0.75 * inch, title=title, author=sd.GC["name"] + " (sample)",
                            subject=FOOTER)
    doc.build(story, canvasmaker=lambda *a, **k: NumberedCanvas(*a, doc_id=doc_id, **k))


def grid_style(header=True, zebra=True, n_rows=0, right_cols=()):
    cmds = [("GRID", (0, 0), (-1, -1), 0.5, GRID), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("FONTNAME", (0, 0), (-1, -1), "Helvetica"), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
    if header:
        cmds += [("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                 ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]
    if zebra:
        for r in range(2, n_rows, 2):
            cmds.append(("BACKGROUND", (0, r), (-1, r), colors.HexColor("#F4F6F9")))
    for c in right_cols:
        cmds.append(("ALIGN", (c, 0), (c, -1), "RIGHT"))
    return TableStyle(cmds)


def kv_table(pairs, col_widths=(1.6 * inch, 5.4 * inch)):
    rows = [[P(f"<b>{k}</b>"), P(v)] for k, v in pairs]
    t = Table(rows, colWidths=col_widths)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, GRID), ("BACKGROUND", (0, 0), (0, -1), LIGHT),
                           ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    return t


# ---------------------------------------------------------------- project summary
def project_pdf(p, path):
    pm = p["pm"]
    band = Table([[P(f"<font color='white' size='9'>{sd.GC['name']}  |  PROJECT SUMMARY</font>"),
                   P(f"<font color='white' size='9'>Project No. <b>{p['project_number']}</b></font>", "cellr")]],
                 colWidths=[4.5 * inch, 2.5 * inch])
    band.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), NAVY), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story = [band, Spacer(1, 8), Paragraph(p["name"], S["h1"]),
             Paragraph(f"Issued {long_date(p['start_date'])}  -  Revision 0", S["small"]), Spacer(1, 8)]

    left = [("Project number", p["project_number"]), ("Project name", p["name"]), ("Location", p["location"]),
            ("Owner", p["owner"]), ("Owner representative", p["owner_rep"]), ("Delivery method", p["delivery_method"]),
            ("Facility", p["building_type"])]
    story += [Paragraph("1. Project Information", S["h2"]), kv_table(left)]

    team = [["Role", "Name", "Contact"],
            ["Project Manager", f"{pm['name']} ({pm['pm_id']})", f"{pm['email']}  {pm['phone']}"],
            ["Project Executive", f"{p['project_executive']['name']} ({p['project_executive']['pm_id']})", p['project_executive']['email']],
            ["Superintendent", p["superintendent"], "-"],
            ["Owner Representative", p["owner_rep"].split(",")[0], p["owner"]]]
    t = Table([[P(c) if i else c for c in r] for i, r in enumerate(team)], colWidths=[1.5 * inch, 2.2 * inch, 3.3 * inch])
    t.setStyle(grid_style(n_rows=len(team)))
    story += [Paragraph("2. Project Team", S["h2"]), t]

    story += [Paragraph("3. Scope Summary", S["h2"]), Paragraph(p["description"], S["body"])]

    key = [["Approved budget", "Start date", "Substantial completion", "Duration"],
           [money(p["budget"], cents=False), us_date(p["start_date"]), us_date(p["substantial_completion"]),
            f"{(p['substantial_completion'] - p['start_date']).days} calendar days"]]
    t = Table(key, colWidths=[1.75 * inch] * 4)
    t.setStyle(grid_style(zebra=False))
    t.setStyle(TableStyle([("FONTSIZE", (0, 1), (-1, 1), 10.5), ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"), ("ALIGN", (0, 0), (-1, -1), "CENTER")]))
    story += [Paragraph("4. Budget and Schedule", S["h2"]), t, Spacer(1, 8)]

    rows = [["Cost code", "Description", "Budget", "Committed"]]
    for l in p["budget_lines"]:
        rows.append([l["cost_code"], l["description"], money(l["budget"], False), money(l["committed"], False) if l["committed"] else "-"])
    rows.append(["", "TOTAL", money(p["budget"], False), money(sum(l["committed"] for l in p["budget_lines"]), False)])
    t = Table(rows, colWidths=[0.9 * inch, 3.7 * inch, 1.2 * inch, 1.2 * inch], repeatRows=1)
    t.setStyle(grid_style(n_rows=len(rows), right_cols=(2, 3)))
    t.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), LIGHT)]))
    story += [Paragraph("Table 4.1 - Budget by cost code", S["small"]), t]

    rows = [["#", "Milestone", "Target date"]] + [[str(i + 1), n, us_date(dt)] for i, (n, dt) in enumerate(p["milestones"])]
    t = Table(rows, colWidths=[0.4 * inch, 4.6 * inch, 2.0 * inch])
    t.setStyle(grid_style(n_rows=len(rows)))
    story += [Paragraph("5. Key Milestones", S["h2"]), t]

    rows = [["Contract no.", "Vendor", "Scope", "Original value"]]
    for c in p["contracts"]:
        rows.append([c["contract_number"], P(c["vendor"]["name"]), P(c["scope"]), money(c["value"], False)])
    rows.append(["", "", P("<b>Total committed</b>"), money(sum(c["value"] for c in p["contracts"]), False)])
    t = Table(rows, colWidths=[1.0 * inch, 2.3 * inch, 2.5 * inch, 1.2 * inch], repeatRows=1)
    t.setStyle(grid_style(n_rows=len(rows), right_cols=(3,)))
    story += [Paragraph("6. Subcontract Register", S["h2"]), t, Spacer(1, 10),
              Paragraph("Access to this project's records is limited to the assigned Project Manager and Project Executive listed in Section 2.", S["small"])]
    build_pdf(path, story, p["project_number"], f"{p['project_number']} Project Summary - {p['name']}")


# ---------------------------------------------------------------- contract layout A
def contract_a_pdf(c, p, path):
    v = c["vendor"]
    story = [Paragraph(sd.GC["name"].upper(), S["center"]), Paragraph(sd.GC["address"], S["center"]), Spacer(1, 10),
             Paragraph("SUBCONTRACT AGREEMENT", S["h1c"]),
             Paragraph(f"Subcontract No. <b>{c['contract_number']}</b>", S["center"]), Spacer(1, 10)]
    hdr = [["Project", f"{p['project_number']} - {p['name']}"], ["Project location", p["location"]], ["Owner", p["owner"]],
           ["Contractor", f"{sd.GC['name']}, {sd.GC['address']}"],
           ["Subcontractor", f"{v['name']}, {v['address']} (License {v['license']})"],
           ["Subcontractor contact", f"{v['contact']}, {v['phone']}, {v['email']}"],
           ["Agreement date", long_date(c["executed"])]]
    story += [kv_table(hdr), Spacer(1, 6)]
    ret = c["retainage_pct"]
    art = [
        ("ARTICLE 1 - THE WORK", f"Subcontractor shall furnish all labor, materials, equipment and supervision to complete the following scope: <b>{c['scope']}</b>, as described in the Contract Documents and Exhibit A, for project {p['project_number']}."),
        ("ARTICLE 2 - SUBCONTRACT SUM", f"Contractor shall pay Subcontractor for performance of the Work the sum of <b>{money(c['value'])}</b> (the \"Subcontract Sum\"), subject to additions and deductions by Change Order. The Subcontract Sum is allocated in the Schedule of Values in Exhibit A."),
        ("ARTICLE 3 - TIME", f"Subcontractor shall commence the Work on <b>{long_date(c['start'])}</b> and shall achieve completion of the Work no later than <b>{long_date(c['completion'])}</b>, subject to adjustments by Change Order. Time is of the essence."),
        ("ARTICLE 4 - PAYMENT", f"4.1 Progress payments shall be made monthly on approved applications for payment. Payment terms: <b>{c['payment_terms']}</b>.<br/>"
                                f"4.2 Retainage of <b>{ret}%</b> shall be withheld from each progress payment and released upon final completion and acceptance, receipt of lien releases and close-out documents.<br/>"
                                "4.3 Contractor may withhold payment for defective work, unpaid lower-tier claims or failure to maintain the schedule."
                                + ("<br/>4.4 Material escalation: if the mill price for structural shapes increases by more than 3% between bid date and mill order, the documented increase is payable by Change Order." if c["template"] == "steel_long" else "")),
        ("ARTICLE 5 - CHANGES IN THE WORK", f"Contractor may order changes in the Work without invalidating this Subcontract. Subcontractor shall give written notice of any claim for additional cost or time within <b>{c['notice_days']} calendar days</b> of the event giving rise to the claim. No change shall be paid unless authorized by a written Change Order signed by Contractor."),
        ("ARTICLE 6 - DELAYS AND LIQUIDATED DAMAGES", f"If Subcontractor fails to complete the Work by the completion date, as adjusted, Subcontractor shall pay liquidated damages of <b>{money(c['ld_per_day'])} per calendar day</b> of delay attributable to Subcontractor. Subcontractor is responsible at its own cost for any acceleration needed to recover delays it caused."),
        ("ARTICLE 7 - INSURANCE AND INDEMNITY", "Subcontractor shall maintain commercial general liability insurance of not less than $2,000,000 per occurrence and $4,000,000 aggregate, automobile liability of $1,000,000, and workers' compensation as required by law, naming Contractor and Owner as additional insureds."),
        ("ARTICLE 8 - WARRANTY", f"Subcontractor warrants the Work against defects in materials and workmanship for <b>{c['warranty_months']} months</b> from substantial completion of the Project."),
        ("ARTICLE 9 - TERMINATION", "Contractor may terminate this Subcontract for cause upon seven (7) days' written notice if Subcontractor fails to cure a default, or for convenience upon payment for Work properly performed plus reasonable demobilization costs."),
        ("ARTICLE 10 - DISPUTES", "Disputes shall first be submitted to negotiation between senior representatives, then to mediation, before any litigation in the county where the Project is located."),
    ]
    for h, body in art:
        story += [Paragraph(h, S["h2t"]), Paragraph(body, S["bodyt"])]

    story += [Spacer(1, 14)]
    sig = Table([[P("<b>CONTRACTOR</b>"), P("<b>SUBCONTRACTOR</b>")],
                 [P(sd.GC["name"]), P(v["name"])],
                 [P("By: Helena Brooks, Project Executive"), P(f"By: {v['contact']}, Authorized Representative")],
                 [P(f"Date: {us_date(c['executed'])}"), P(f"Date: {us_date(c['executed'])}")],
                 [P("<i>Sample document - not signed</i>"), P("<i>Sample document - not signed</i>")]], colWidths=[3.5 * inch, 3.5 * inch])
    sig.setStyle(TableStyle([("LINEABOVE", (0, 2), (-1, 2), 0.5, colors.black), ("TOPPADDING", (0, 0), (-1, -1), 4)]))
    story += [KeepTogether(sig)]

    story += [Spacer(1, 14), Paragraph(f"EXHIBIT A - SCHEDULE OF VALUES ({c['contract_number']})", S["h2t"])]
    rows = [["Item", "Description of work", "Scheduled value", "% of total"]]
    for r in c["sov"]:
        rows.append([r["item"], r["description"], money(r["amount"]), f"{(r['amount'] / c['value'] * 100):.1f}%"])
    rows.append(["", "TOTAL SUBCONTRACT SUM", money(c["value"]), "100.0%"])
    t = Table(rows, colWidths=[0.5 * inch, 4.1 * inch, 1.4 * inch, 1.0 * inch], repeatRows=1)
    t.setStyle(grid_style(n_rows=len(rows), right_cols=(2, 3)))
    t.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), LIGHT)]))
    story.append(t)
    build_pdf(path, story, c["contract_number"], f"Subcontract {c['contract_number']} - {v['name']}")


# ---------------------------------------------------------------- contract layout B
def contract_b_pdf(c, p, path):
    v = c["vendor"]
    title = Table([[P("<font size='15'><b>SUBCONTRACT WORK ORDER</b></font>"), P(f"<b>{c['contract_number']}</b><br/>{us_date(c['executed'])}", "cellr")]],
                  colWidths=[4.8 * inch, 2.2 * inch])
    title.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), 2, NAVY), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story = [title, Spacer(1, 8)]
    g = [[P("<b>Issued by</b>"), P(f"{sd.GC['name']}<br/>{sd.GC['address']}"), P("<b>Vendor</b>"), P(f"{v['name']}<br/>{v['address']}<br/>Vendor ID {v['vendor_id']}")],
         [P("<b>Project</b>"), P(f"{p['project_number']}<br/>{p['name']}"), P("<b>Vendor contact</b>"), P(f"{v['contact']}<br/>{v['email']}")],
         [P("<b>Project Manager</b>"), P(f"{p['pm']['name']}"), P("<b>Work period</b>"), P(f"{us_date(c['start'])} to {us_date(c['completion'])}")],
         [P("<b>Scope</b>"), P(c["scope"]), P("<b>Order value</b>"), P(f"<b>{money(c['value'])}</b>")]]
    t = Table(g, colWidths=[1.0 * inch, 2.5 * inch, 1.1 * inch, 2.4 * inch])
    t.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 1, NAVY), ("INNERGRID", (0, 0), (-1, -1), 0.25, GRID),
                           ("BACKGROUND", (0, 0), (0, -1), LIGHT), ("BACKGROUND", (2, 0), (2, -1), LIGHT), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [t, Spacer(1, 10), Paragraph("Pricing Schedule", S["h2"])]
    rows = [["Line", "Description", "Qty", "Unit", "Unit price", "Extended"]]
    for r in c["sov"]:
        rows.append([r["item"], P(r["description"]), qty(r["quantity"]), r["unit"], money(r["unit_price"]), money(r["amount"])])
    rows.append(["", P("<b>Total order value</b>"), "", "", "", money(c["value"])])
    t = Table(rows, colWidths=[0.45 * inch, 3.05 * inch, 0.65 * inch, 0.5 * inch, 1.1 * inch, 1.25 * inch], repeatRows=1)
    t.setStyle(grid_style(n_rows=len(rows), right_cols=(2, 4, 5)))
    t.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), LIGHT)]))
    story += [t, Spacer(1, 6), Paragraph("Terms and Conditions", S["h2"])]
    terms = [
        f"<b>Payment.</b> {c['payment_terms']}. Retainage: {c['retainage_pct']}% of each invoice, released at final acceptance.",
        f"<b>Schedule.</b> Work shall start {us_date(c['start'])} and be complete by {us_date(c['completion'])}. Late completion caused by Vendor is subject to liquidated damages of {money(c['ld_per_day'])} per day.",
        f"<b>Changes.</b> Claims for added cost or time must be submitted in writing within {c['notice_days']} days. Only a written Change Order signed by {sd.GC['name']} changes the order value or time.",
        f"<b>Warranty.</b> {c['warranty_months']} months parts and labor from acceptance.",
        "<b>General conditions.</b> The Summit Peak Builders Standard Subcontract Terms (rev. 2024) are incorporated by reference, including insurance, indemnity, termination and dispute provisions.",
    ]
    for i, tx in enumerate(terms, 1):
        story.append(Paragraph(f"{i}. {tx}", S["body"]))
    story += [Spacer(1, 14)]
    sig = Table([["Authorized for " + sd.GC["name"], "Accepted for " + v["name"]],
                 [p["pm"]["name"] + ", Project Manager", v["contact"]],
                 ["Sample document - not signed", "Sample document - not signed"]], colWidths=[3.5 * inch, 3.5 * inch])
    sig.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8.5), ("LINEABOVE", (0, 1), (-1, 1), 0.5, colors.black), ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Oblique")]))
    story.append(KeepTogether(sig))
    build_pdf(path, story, c["contract_number"], f"Work Order {c['contract_number']} - {v['name']}")


# ---------------------------------------------------------------- change order
STATUS_COLORS = {"Approved": "#1E7B34", "Pending": "#B26A00", "Rejected": "#B00020"}


def co_pdf(co, c, p, path):
    st = co["status"]
    head = Table([[P(f"<font size='16'><b>CHANGE ORDER</b></font><br/>{sd.GC['name']}"),
                   P(f"<font size='12'><b>{co['co_number']}</b></font>", "cellr"),
                   P(f"<font color='white'><b>{st.upper()}</b></font>", "cellr")]], colWidths=[3.9 * inch, 1.6 * inch, 1.5 * inch])
    head.setStyle(TableStyle([("BACKGROUND", (2, 0), (2, 0), colors.HexColor(STATUS_COLORS[st])), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                              ("LINEBELOW", (0, 0), (-1, 0), 1.5, NAVY), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story = [head, Spacer(1, 8)]
    info = [[P("<b>Project No.</b>"), P(p["project_number"]), P("<b>Change Order No.</b>"), P(co["co_number"])],
            [P("<b>Project</b>"), P(p["name"]), P("<b>Date issued</b>"), P(us_date(co["issued"]))],
            [P("<b>Subcontract No.</b>"), P(c["contract_number"]), P("<b>Reason code</b>"), P(co["reason_category"])],
            [P("<b>Subcontractor</b>"), P(c["vendor"]["name"]), P("<b>Project Manager</b>"), P(p["pm"]["name"])]]
    t = Table(info, colWidths=[1.15 * inch, 2.55 * inch, 1.3 * inch, 2.0 * inch])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, GRID), ("BACKGROUND", (0, 0), (0, -1), LIGHT), ("BACKGROUND", (2, 0), (2, -1), LIGHT), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [t, Paragraph("Description of Change", S["h2"]), Paragraph(f"<b>{co['title']}.</b> {co['description']}", S["body"]),
              Paragraph("Cost Breakdown", S["h2"])]
    rows = [["No.", "Description", "Qty", "Unit", "Unit cost", "Amount"]]
    for li in co["line_items"]:
        rows.append([str(li["item"]), P(li["description"]), qty(li["quantity"]), li["unit"], money(li["unit_price"]), money(li["amount"])])
    rows.append(["", P("<b>Total this Change Order</b>"), "", "", "", money(co["amount"])])
    t = Table(rows, colWidths=[0.4 * inch, 3.1 * inch, 0.7 * inch, 0.5 * inch, 1.05 * inch, 1.25 * inch])
    t.setStyle(grid_style(n_rows=len(rows), right_cols=(2, 4, 5)))
    t.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), LIGHT)]))
    story.append(t)

    word = {"Approved": "", "Pending": " (if approved)", "Rejected": " (not adopted)"}[st]
    summ = [["Contract Sum", "Amount"],
            ["Original Subcontract Sum", money(co["original_contract_value"])],
            ["Net change by previously approved Change Orders", money(co["prior_approved_changes"])],
            ["Subcontract Sum prior to this Change Order", money(co["contract_value_prior"])],
            ["Subcontract Sum will be " + ("increased" if co["amount"] >= 0 else "decreased") + " by this Change Order", money(co["amount"])],
            ["New Subcontract Sum including this Change Order" + word, money(co["revised_contract_value"])]]
    summ = [summ[0]] + [[P(a, "cellb" if i == len(summ) - 2 else "cell"), b] for i, (a, b) in enumerate(summ[1:])]
    t1 = Table(summ, colWidths=[3.2 * inch, 1.3 * inch])
    t1.setStyle(grid_style(zebra=False, right_cols=(1,)))
    t1.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]))
    sch = [["Contract Time", "Value"],
           ["Original completion", us_date(co["original_completion"])],
           ["Prior approved extensions", f"{co['prior_approved_days']} days"],
           ["This Change Order", f"{co['schedule_days']:+d} days" if co["schedule_days"] else "0 days"],
           ["Revised completion" + word, us_date(co["revised_completion"])]]
    sch = [sch[0]] + [[P(a, "cellb" if i == len(sch) - 2 else "cell"), b] for i, (a, b) in enumerate(sch[1:])]
    t2 = Table(sch, colWidths=[1.6 * inch, 0.8 * inch])
    t2.setStyle(grid_style(zebra=False, right_cols=(1,)))
    t2.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]))
    both = Table([[t1, t2]], colWidths=[4.6 * inch, 2.4 * inch])
    both.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [Paragraph("Contract Sum and Time", S["h2"]), both]

    if st == "Approved":
        dec = f"Status: <b>APPROVED</b> on {us_date(co['status_date'])} by {co['decided_by']}."
    elif st == "Rejected":
        dec = f"Status: <b>REJECTED</b> on {us_date(co['status_date'])} by {co['decided_by']}.<br/>Reason: {co['rejection_reason']}"
    else:
        dec = f"Status: <b>PENDING</b> - submitted {us_date(co['issued'])}, awaiting Owner review. Not valid for payment until approved."
    story += [Paragraph("Approval", S["h2"]), Paragraph(dec, S["body"]), Spacer(1, 12)]
    sig = Table([["Subcontractor", "Contractor", "Owner"],
                 [c["vendor"]["contact"], p["pm"]["name"], p["owner_rep"].split(",")[0]],
                 ["Sample - not signed"] * 3], colWidths=[2.33 * inch] * 3)
    sig.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8.5), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                             ("LINEBELOW", (0, 1), (-1, 1), 0.5, colors.black), ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Oblique"), ("TOPPADDING", (0, 1), (-1, 1), 14)]))
    story.append(KeepTogether(sig))
    build_pdf(path, story, co["co_number"], f"Change Order {co['co_number']} - {p['name']}")


# ---------------------------------------------------------------- manifest
def jsonable(x):
    if isinstance(x, D):
        return float(x)
    if hasattr(x, "isoformat"):
        return x.isoformat()
    if isinstance(x, dict):
        return {k: jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    return x


def short(name):
    return name.split(",")[0].replace("&", "and").replace(".", "").split()[:2]


def main():
    projects, contracts, cos = sd.build()
    if OUT.exists():
        for child in OUT.iterdir():
            if child.is_dir() and child.name.startswith("PRJ-"):
                shutil.rmtree(child)
    OUT.mkdir(parents=True, exist_ok=True)
    files = []
    for p in projects.values():
        base = OUT / f"{p['project_number']}_{p['slug']}"
        fp = base / "01_project" / f"{p['project_number']}_Project-Summary.pdf"
        project_pdf(p, fp)
        p["file"] = fp.relative_to(OUT).as_posix()
        files.append(("project", p["project_number"], fp))
        for c in p["contracts"]:
            fc = base / "02_contracts" / f"{c['contract_number']}_{'-'.join(short(c['vendor']['name']))}.pdf"
            (contract_a_pdf if c["layout"] == "A" else contract_b_pdf)(c, p, fc)
            c["file"] = fc.relative_to(OUT).as_posix()
            files.append(("contract", c["contract_number"], fc))
        for co in p["change_orders"]:
            c = contracts[co["contract_number"]]
            fco = base / "03_change-orders" / f"{co['co_number']}_{co['status']}.pdf"
            co_pdf(co, c, p, fco)
            co["file"] = fco.relative_to(OUT).as_posix()
            files.append(("change_order", co["co_number"], fco))

    # Nested JSON manifest
    man = {"_note": "Ground truth for the SAMPLE PDF set. All names and figures are fictional.",
           "general_contractor": sd.GC, "pms": list(sd.PMS.values()), "project_executive": sd.PROJECT_EXECUTIVE,
           "access_map": {pid: [p["project_number"] for p in projects.values() if p["pm_id"] == pid] for pid in sd.PMS}
                          | {sd.PROJECT_EXECUTIVE["pm_id"]: list(projects)},
           "projects": []}
    for p in projects.values():
        pj = {k: p[k] for k in ("project_number", "name", "location", "owner", "owner_rep", "pm_id", "superintendent", "budget",
                                "start_date", "substantial_completion", "delivery_method", "building_type", "description", "file")}
        pj["pm_name"] = p["pm"]["name"]
        pj["milestones"] = [{"name": n, "date": dt} for n, dt in p["milestones"]]
        pj["budget_lines"] = p["budget_lines"]
        pj["contracts"] = []
        for c in p["contracts"]:
            cj = {k: c[k] for k in ("contract_number", "project_number", "layout", "scope", "value", "executed", "start", "completion",
                                    "payment_terms", "retainage_pct", "ld_per_day", "notice_days", "warranty_months",
                                    "approved_change_total", "pending_change_total", "current_contract_value", "current_completion", "file")}
            cj["contract_value"] = cj.pop("value")
            cj["vendor"] = c["vendor"]
            cj["schedule_of_values"] = c["sov"]
            cj["change_orders"] = []
            for co in c["change_orders"]:
                cj["change_orders"].append({k: co[k] for k in ("co_number", "project_number", "contract_number", "vendor_name", "issued", "reason_category",
                                                                 "title", "description", "line_items", "amount", "schedule_days", "status", "status_date",
                                                                 "decided_by", "rejection_reason", "original_contract_value", "prior_approved_changes",
                                                                 "contract_value_prior", "revised_contract_value", "original_completion",
                                                                 "prior_approved_days", "revised_completion", "file")})
            pj["contracts"].append(cj)
        man["projects"].append(pj)
    (OUT / "manifest.json").write_text(json.dumps(jsonable(man), indent=2))

    # Flat CSVs for quick accuracy checks
    mdir = OUT / "manifest-csv"
    mdir.mkdir(exist_ok=True)

    def wcsv(name, rows):
        with open(mdir / name, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            for r in rows:
                w.writerow({k: (str(v) if isinstance(v, D) else (v.isoformat() if hasattr(v, "isoformat") else v)) for k, v in r.items()})

    wcsv("projects.csv", [{"project_number": p["project_number"], "name": p["name"], "location": p["location"], "owner": p["owner"],
                           "pm_id": p["pm_id"], "pm_name": p["pm"]["name"], "budget": p["budget"], "start_date": p["start_date"],
                           "substantial_completion": p["substantial_completion"], "contract_count": len(p["contracts"]),
                           "change_order_count": len(p["change_orders"]), "file": p["file"]} for p in projects.values()])
    wcsv("contracts.csv", [{"contract_number": c["contract_number"], "project_number": c["project_number"], "vendor_id": c["vendor_id"],
                            "vendor_name": c["vendor"]["name"], "scope": c["scope"], "layout": c["layout"], "contract_value": c["value"],
                            "executed": c["executed"], "start": c["start"], "completion": c["completion"], "payment_terms": c["payment_terms"],
                            "retainage_pct": c["retainage_pct"], "ld_per_day": c["ld_per_day"], "notice_days": c["notice_days"],
                            "warranty_months": c["warranty_months"], "sov_line_count": len(c["sov"]),
                            "approved_change_total": c["approved_change_total"], "current_contract_value": c["current_contract_value"],
                            "file": c["file"]} for c in contracts.values()])
    wcsv("change_orders.csv", [{"co_number": x["co_number"], "project_number": x["project_number"], "contract_number": x["contract_number"],
                                "vendor_name": x["vendor_name"], "issued": x["issued"], "reason_category": x["reason_category"], "title": x["title"],
                                "amount": x["amount"], "schedule_days": x["schedule_days"], "status": x["status"], "status_date": x["status_date"] or "",
                                "contract_value_prior": x["contract_value_prior"], "revised_contract_value": x["revised_contract_value"],
                                "revised_completion": x["revised_completion"], "line_item_count": len(x["line_items"]), "file": x["file"]} for x in cos])
    wcsv("sov_lines.csv", [{"contract_number": c["contract_number"], **r} for c in contracts.values() for r in c["sov"]])
    wcsv("co_line_items.csv", [{"co_number": x["co_number"], **li} for x in cos for li in x["line_items"]])
    wcsv("pm_access.csv", [{"user_id": k, "name": (sd.PMS.get(k) or sd.PROJECT_EXECUTIVE)["name"], "project_number": pn}
                           for k, v in man["access_map"].items() for pn in v])
    print(f"Wrote {len(files)} PDFs to {OUT}")


if __name__ == "__main__":
    main()
