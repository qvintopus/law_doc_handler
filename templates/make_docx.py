"""Builds templates/banned-items-policy/template.docx (run once; edit the DOCX in Word afterwards if you like).

docxtpl syntax: {{ var }}, {%p for x in list %} … {%p endfor %} (paragraph-level loops).
"""
from pathlib import Path

from docx import Document
from docx.shared import Pt, RGBColor

out = Path(__file__).parent / "banned-items-policy" / "template.docx"
d = Document()
st = d.styles["Normal"]
st.font.name, st.font.size = "Calibri", Pt(11)

warn = d.add_paragraph()
r = warn.add_run("DRAFT generated {{ generated_on }} (template v{{ template_version }}) — requires lawyer review before use.")
r.bold, r.font.color.rgb = True, RGBColor(0xB0, 0x00, 0x00)

d.add_heading("{{ platform_name }} — Banned and restricted items policy", 0)
d.add_paragraph("Operator: {{ company_name }}{% if company_address %}, {{ company_address }}{% endif %}")
d.add_paragraph("Effective from: {{ effective_date }}")

d.add_heading("1. Purpose", 1)
d.add_paragraph("This policy tells partner sellers which car parts may not be listed on {{ platform_name }} and which "
                "may be listed only under conditions. It forms part of the seller terms.")

d.add_heading("2. Items that may never be listed", 1)
d.add_paragraph("{%p for b in banned_items %}")
p = d.add_paragraph(style="List Bullet")
p.add_run("{{ b.item }}").bold = True
p.add_run(" — {{ b.reason }}")
d.add_paragraph("{%p endfor %}")

d.add_paragraph("{%p if restricted_items %}")
d.add_heading("3. Items allowed only under conditions", 1)
d.add_paragraph("{%p for x in restricted_items %}")
p = d.add_paragraph(style="List Bullet")
p.add_run("{{ x.item }}").bold = True
p.add_run(" — {{ x.condition }}")
d.add_paragraph("{%p endfor %}")
d.add_paragraph("{%p endif %}")

d.add_heading("4. Enforcement", 1)
d.add_paragraph("{% if enforcement %}{{ enforcement }}{% else %}Listings that break this policy are removed. "
                "The seller is told which listing was removed and why, and may ask for a review. Repeated breaches "
                "may lead to suspension.{% endif %}")
d.add_paragraph("{% if contact_email %}Questions and reports of illegal listings: {{ contact_email }}{% endif %}")

d.add_heading("5. Legal basis", 1)
d.add_paragraph("{%p for c in legal_basis %}")
p = d.add_paragraph()
p.add_run("{{ c.citation }}").bold = True
d.add_paragraph("{{ c.text }}")
d.add_paragraph("{%p endfor %}")
d.add_paragraph("{%p for c in clauses %}")
p = d.add_paragraph()
p.add_run("{{ c.citation }}").bold = True
d.add_paragraph("{{ c.text }}")
d.add_paragraph("{%p endfor %}")

out.parent.mkdir(parents=True, exist_ok=True)
d.save(out)
print(f"wrote {out}")
