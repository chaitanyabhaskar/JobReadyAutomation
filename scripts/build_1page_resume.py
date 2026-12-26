"""Generate a crisp, ATS-safe, single-page resume (.docx + .pdf via Word COM).

Design goals (benchmarking and surpassing the reference Amazon-selected 1-page layout):
- A4 portrait, balanced tight margins (0.40" L/R, 0.30" T/B) for strict 1-page density.
- Authoritative deep steel-blue palette (#0B57B5) + crisp charcoal text (#111827).
- Clean Calibri hierarchy with right-aligned tab-stop dates and hairline section rules.
- Real clickable XML hyperlinks (mailto, LinkedIn, GitHub, LeetCode, Portfolio).
- Zero fluff: cuts Soft Skills / Methodologies / High School XII / duplicate Qualifications.
- 100% truthful facts sourced from resume/base_resume.docx and this repository.
- Reads personal contact details from config.json / environment (never hardcoded).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor

APP_ROOT = Path(__file__).resolve().parents[1]
OUT_DOCX = APP_ROOT / "resume" / "Chaitanya_Chalapaka_Resume_1Page.docx"
OUT_PDF = APP_ROOT / "resume" / "Chaitanya_Chalapaka_Resume_1Page.pdf"

ACCENT_HEX = "0B57B5"
RULE_HEX = "1D6FD1"
ACCENT = RGBColor(0x0B, 0x57, 0xB5)
DARK = RGBColor(0x11, 0x18, 0x27)
BODY = RGBColor(0x1F, 0x29, 0x37)
MUTED = RGBColor(0x47, 0x55, 0x69)

FONT_NAME = "Calibri"
CONTENT_WIDTH_IN = 8.27 - 0.80  # A4 (8.27") minus 0.40" left & 0.40" right


def _load_contact() -> dict[str, str]:
    cfg_path = APP_ROOT / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    email = (os.environ.get("EMAIL_USER") or "").strip()
    if not email:
        # Read email from base_resume.docx header line without hardcoding.
        base = APP_ROOT / "resume" / "base_resume.docx"
        if base.is_file():
            bd = Document(str(base))
            for p in bd.paragraphs[:6]:
                m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", p.text)
                if m:
                    email = m.group(0)
                    break
    linkedin = str(cfg.get("candidate_linkedin") or "linkedin.com/in/chaitanya-bhaskar").strip()
    github = str(cfg.get("candidate_github") or "github.com/chaitanyabhaskar").strip()
    if not linkedin.startswith("http"):
        linkedin = "https://" + linkedin
    if not github.startswith("http"):
        github = "https://" + github
    portfolio = (
        os.environ.get("PORTFOLIO_PUBLIC_URL")
        or os.environ.get("RENDER_DASHBOARD_URL")
        or "https://chaitanya-portfolio-dashboard.onrender.com/portfolio"
    ).strip().rstrip("/")
    if not portfolio.endswith("/portfolio") and "onrender.com" in portfolio:
        portfolio += "/portfolio"
    return {
        "name": str(cfg.get("candidate_name") or "Chaitanya Chalapaka").strip(),
        "phone": str(cfg.get("candidate_phone") or "").strip(),
        "email": email,
        "linkedin": linkedin,
        "github": github,
        "leetcode": "https://leetcode.com/u/chalapakachaitanya20/",
        "portfolio": portfolio,
    }


def _set_para_border_bottom(paragraph, color_hex: str = RULE_HEX, sz: str = "8", space: str = "1") -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pBdr = parse_xml(
        f'<w:pBdr {nsdecls("w")}>'
        f'  <w:bottom w:val="single" w:sz="{sz}" w:space="{space}" w:color="{color_hex}"/>'
        f"</w:pBdr>"
    )
    pPr.append(pBdr)


def _add_run(p, text: str, *, size: float = 8.4, bold: bool = False, italic: bool = False, color: RGBColor = BODY):
    r = p.add_run(text)
    r.font.name = FONT_NAME
    r._element.rPr.rFonts.set(qn("w:eastAsia"), FONT_NAME)
    r.font.size = Pt(size)
    r.bold = bold
    r.italic = italic
    r.font.color.rgb = color
    return r


def _add_hyperlink(paragraph, text: str, url: str, *, size: float = 8.3, bold: bool = False, underline: bool = False):
    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
    hl = OxmlElement("w:hyperlink")
    hl.set(qn("r:id"), r_id)

    new_run = OxmlElement("w:r")
    rPr = OxmlElement("w:rPr")
    rFonts = OxmlElement("w:rFonts")
    rFonts.set(qn("w:ascii"), FONT_NAME)
    rFonts.set(qn("w:hAnsi"), FONT_NAME)
    rPr.append(rFonts)

    col = OxmlElement("w:color")
    col.set(qn("w:val"), ACCENT_HEX)
    rPr.append(col)

    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(int(size * 2)))
    rPr.append(sz)
    szCs = OxmlElement("w:szCs")
    szCs.set(qn("w:val"), str(int(size * 2)))
    rPr.append(szCs)

    if bold:
        rPr.append(OxmlElement("w:b"))
    if underline:
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "single")
        rPr.append(u)
    else:
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "none")
        rPr.append(u)

    new_run.append(rPr)
    t = OxmlElement("w:t")
    t.text = text
    new_run.append(t)
    hl.append(new_run)
    paragraph._p.append(hl)


def _set_compact(p, *, before: float = 0, after: float = 0, line: float = 1.07, keep_with_next: bool = False) -> None:
    pf = p.paragraph_format
    pf.space_before = Pt(before)
    pf.space_after = Pt(after)
    pf.line_spacing = line
    pf.keep_with_next = keep_with_next


def _add_section_header(doc: Document, title: str, *, space_before: float = 7.0) -> None:
    p = doc.add_paragraph()
    _set_compact(p, before=space_before, after=2.5, line=1.0, keep_with_next=True)
    _add_run(p, title.upper(), size=9.6, bold=True, color=ACCENT)
    _set_para_border_bottom(p, color_hex=RULE_HEX, sz="8", space="1")


def _add_bullet(doc: Document, segments: list[tuple[str, bool]], *, size: float = 8.2, after: float = 1.3, indent: float = 0.16) -> None:
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.left_indent = Inches(indent)
    pf.first_line_indent = Inches(-0.11)
    pf.space_before = Pt(0)
    pf.space_after = Pt(after)
    pf.line_spacing = 1.07
    _add_run(p, "•  ", size=size, bold=True, color=ACCENT)
    for txt, is_bold in segments:
        _add_run(p, txt, size=size, bold=is_bold, color=DARK if is_bold else BODY)


def _add_dated_row(
    doc: Document,
    left_parts: list[tuple[str, bool, bool, RGBColor]],
    right_text: str,
    *,
    before: float = 3.5,
    after: float = 1.2,
    size: float = 8.6,
    keep_with_next: bool = True,
) -> None:
    p = doc.add_paragraph()
    _set_compact(p, before=before, after=after, line=1.05, keep_with_next=keep_with_next)
    p.paragraph_format.tab_stops.add_tab_stop(Inches(CONTENT_WIDTH_IN), WD_TAB_ALIGNMENT.RIGHT)
    for txt, b, it, col in left_parts:
        _add_run(p, txt, size=size, bold=b, italic=it, color=col)
    _add_run(p, "\t" + right_text, size=size - 0.3, italic=True, color=MUTED)


def _add_skill_row(doc: Document, label: str, items: str, *, after: float = 1.3) -> None:
    p = doc.add_paragraph()
    _set_compact(p, before=0, after=after, line=1.06)
    p.paragraph_format.left_indent = Inches(1.48)
    p.paragraph_format.first_line_indent = Inches(-1.48)
    p.paragraph_format.tab_stops.add_tab_stop(Inches(1.48), WD_TAB_ALIGNMENT.LEFT)
    _add_run(p, label + "\t", size=8.2, bold=True, color=DARK)
    _add_run(p, items, size=8.2, color=BODY)


def build_resume(
    *,
    body_size: float = 8.2,
    section_before: float = 6.5,
    bullet_after: float = 1.4,
    margin_tb: float = 0.32,
) -> Path:
    contact = _load_contact()
    doc = Document()

    # Configure default style font cleanly.
    normal = doc.styles["Normal"]
    normal.font.name = FONT_NAME
    normal.font.size = Pt(body_size)

    # Set A4 portrait with balanced crisp margins.
    sec = doc.sections[0]
    sec.page_width = Inches(8.27)
    sec.page_height = Inches(11.69)
    sec.left_margin = Inches(0.40)
    sec.right_margin = Inches(0.40)
    sec.top_margin = Inches(margin_tb)
    sec.bottom_margin = Inches(margin_tb - 0.02)
    sec.header_distance = Inches(0.1)
    sec.footer_distance = Inches(0.1)

    # === HEADER ===
    p_name = doc.add_paragraph()
    _set_compact(p_name, before=0, after=1.5, line=1.0)
    _add_run(p_name, contact["name"].upper(), size=16.5, bold=True, color=ACCENT)

    p_tag = doc.add_paragraph()
    _set_compact(p_tag, before=0, after=1.5, line=1.05)
    _add_run(
        p_tag,
        "Java · Spring Boot · Microservices · Kafka · SQL · AWS · AI/LLM Engineering  |  Backend & Distributed Systems  |  30 Days Notice",
        size=8.6,
        bold=True,
        color=BODY,
    )

    p_meta = doc.add_paragraph()
    _set_compact(p_meta, before=0, after=1.5, line=1.05)
    meta_bits = []
    if contact["phone"]:
        meta_bits.append(f"Phone: {contact['phone']}")
    if contact["email"]:
        meta_bits.append(f"Email: {contact['email']}")
    meta_bits.extend(["Hyderabad, India (Open to India & Remote)", "Experience: 3+ Years"])
    _add_run(p_meta, "  |  ".join(meta_bits), size=8.1, color=MUTED)

    p_links = doc.add_paragraph()
    _set_compact(p_links, before=0, after=3.5, line=1.05)
    links = [
        ("LinkedIn", contact["linkedin"]),
        ("GitHub", contact["github"]),
        ("LeetCode", contact["leetcode"]),
        ("Portfolio", contact["portfolio"]),
    ]
    for idx, (label, url) in enumerate(links):
        if idx > 0:
            _add_run(p_links, "  |  ", size=8.2, color=MUTED)
        _add_hyperlink(p_links, label, url, size=8.2, bold=True, underline=True)
    _set_para_border_bottom(p_links, color_hex=ACCENT_HEX, sz="12", space="3")

    # === PROFESSIONAL SUMMARY ===
    _add_section_header(doc, "Professional Summary", space_before=4.5)
    p_sum = doc.add_paragraph()
    _set_compact(p_sum, before=0.5, after=1.5, line=1.09)
    _add_run(p_sum, "Software Engineer with ", size=body_size)
    _add_run(p_sum, "3+ years", size=body_size, bold=True, color=DARK)
    _add_run(p_sum, " building large-scale, ", size=body_size)
    _add_run(p_sum, "multi-tenant SaaS", size=body_size, bold=True, color=DARK)
    _add_run(p_sum, " backend systems in ", size=body_size)
    _add_run(p_sum, "Java, Spring Boot, Microservices, and SQL", size=body_size, bold=True, color=DARK)
    _add_run(
        p_sum,
        ". Proven track record in distributed debugging, JVM/G1 GC forensics, SQL performance tuning, "
        "and cloud-hosted production reliability. Hands-on shipping ",
        size=body_size,
    )
    _add_run(p_sum, "LLM-powered workflows and MCP automation tooling", size=body_size, bold=True, color=DARK)
    _add_run(p_sum, " that eliminate toil and cut incident resolution time.", size=body_size)

    # === TECHNICAL SKILLS ===
    _add_section_header(doc, "Technical Skills", space_before=section_before)
    _add_skill_row(doc, "Languages:", "Java, SQL, Python, JavaScript", after=bullet_after)
    _add_skill_row(
        doc,
        "Backend & Messaging:",
        "Spring Boot, Hibernate / JPA, REST APIs, Microservices, JDBC, Apache Kafka, JWT / RBAC, HikariCP",
        after=bullet_after,
    )
    _add_skill_row(
        doc,
        "Databases & Tuning:",
        "Oracle, Microsoft SQL Server, PostgreSQL, MySQL, MongoDB, Query Optimization, Indexing, T-SQL / PL-SQL",
        after=bullet_after,
    )
    _add_skill_row(
        doc,
        "AI & LLM Engineering:",
        "OpenAI-Compatible APIs, Gemini / Groq (Llama 3.3), Prompt Engineering, Structured-Output & Confidence Routing, Multi-Turn Context, AI Agents, MCP Tooling",
        after=bullet_after,
    )
    _add_skill_row(
        doc,
        "Cloud & DevOps:",
        "AWS (EC2, S3, RDS), Docker, Docker Compose, Jenkins, Maven, CI/CD, Git / SVN",
        after=bullet_after,
    )
    _add_skill_row(
        doc,
        "Observability & Core:",
        "Sumo Logic, JVM / G1 GC Tuning, Thread & Heap Dump Forensics, Distributed Systems, Multi-Tenant SaaS, OpenAPI / Swagger, Postman, Jira",
        after=bullet_after,
    )

    # === WORK EXPERIENCE ===
    _add_section_header(doc, "Work Experience", space_before=section_before)
    _add_dated_row(
        doc,
        [
            ("Software Engineer  |  ", True, False, DARK),
            ("INFOR", True, False, ACCENT),
            ("  —  Hyderabad, India  ", False, False, MUTED),
            ("(Promoted from Associate Software Engineer)", False, True, MUTED),
        ],
        "Aug 2023 – Present",
        before=1.5,
        after=1.0,
        size=8.8,
    )
    p_plat = doc.add_paragraph()
    _set_compact(p_plat, before=0, after=2.0, line=1.04, keep_with_next=True)
    _add_run(p_plat, "▸  Infor WMS — Multi-Tenant SaaS Warehouse Management Platform (Spring Boot, Cloud-Hosted)", size=8.1, bold=True, color=ACCENT)

    exp_bullets = [
        [
            ("Engineered and delivered backend features for ", False),
            ("Infor WMS", True),
            (", a ", False),
            ("multi-tenant SaaS", True),
            (" warehouse platform built on ", False),
            ("Spring Boot", True),
            (" for cloud-hosted deployments across global customer farms.", False),
        ],
        [
            ("Optimized SQL across ", False),
            ("Oracle and SQL Server", True),
            (", eliminating ", False),
            ("N+1 query patterns", True),
            (" for a ", False),
            ("30% query speedup", True),
            ("; designed caching strategies that cut DB load and improved response times by ", False),
            ("60%+", True),
            (".", False),
        ],
        [
            ("Resolved ", False),
            ("150+ production issues", True),
            (" with ", False),
            ("90% SLA adherence", True),
            (", driving root-cause analysis across distributed workflows using ", False),
            ("Sumo Logic", True),
            (" log analytics.", False),
        ],
        [
            ("Led ", False),
            ("P1/P2 incident forensics", True),
            (", diagnosing ", False),
            ("JVM G1 heap-exhaustion", True),
            (" and ", False),
            ("Full-GC death-spiral", True),
            (" outages via GC logs and thread/heap-dump analysis, minimizing customer downtime.", False),
        ],
        [
            ("Built internal ", False),
            ("MCP-based AI automation tooling", True),
            (" for cloud monitoring, log triage, and diff/document generation, reducing repetitive investigation effort and standardizing incident workflows.", False),
        ],
        [
            ("Developed and maintained tenant-aware ", False),
            ("RESTful APIs", True),
            (" for multi-tenant deployments, improving deployment flexibility and cross-service integration.", False),
        ],
        [
            ("Owned ", False),
            ("SVN release branch merges", True),
            (" and conflict resolution for staged releases across concurrent feature streams, partnering with globally distributed teams on regression stability.", False),
        ],
    ]
    for segs in exp_bullets:
        _add_bullet(doc, segs, size=body_size, after=bullet_after)

    # === KEY ENGINEERING PROJECTS ===
    _add_section_header(doc, "Key Engineering Projects", space_before=section_before)

    # Project 1: LifeOS
    _add_dated_row(
        doc,
        [
            ("▸  LifeOS — AI Life-Tracking Platform  |  ", True, False, ACCENT),
            ("Node.js, Express, PostgreSQL, React Native, Llama 3.3 / Groq, JWT, Docker, Jest", False, True, MUTED),
        ],
        "2025",
        before=1.8,
        after=1.0,
        size=8.4,
    )
    for segs in [
        [
            ("Built a full-stack AI app converting a ", False),
            ("single natural-language sentence", True),
            (" into structured entries across expense, nutrition, task, and workout modules.", False),
        ],
        [
            ("Engineered a provider-agnostic ", False),
            ("LLM smart-input pipeline", True),
            (" (OpenAI-compatible; ", False),
            ("Llama 3.3 70B via Groq", True),
            (") with ", False),
            ("confidence-threshold routing", True),
            (" and a low-confidence clarification loop to prevent mislogging.", False),
        ],
        [
            ("Designed a per-user, per-day ", False),
            ("multi-turn chat context window", True),
            (" with bounded LLM history and cold-start reconstruction from ", False),
            ("PostgreSQL", True),
            (".", False),
        ],
        [
            ("Implemented a modular REST backend (repository pattern, DTO validation, ", False),
            ("JWT auth, SMTP OTP reset", True),
            (", versioned migrations, OpenAPI) hardened with ", False),
            ("unit & property-based test suites", True),
            (".", False),
        ],
    ]:
        _add_bullet(doc, segs, size=body_size, after=bullet_after)

    # Project 2: Gold Finance
    _add_dated_row(
        doc,
        [
            ("▸  Gold Finance Backend System (Fintech)  |  ", True, False, ACCENT),
            ("Java, Spring Boot, Kafka, PostgreSQL, MongoDB, Docker Compose, HikariCP", False, True, MUTED),
        ],
        "Feb 2024 – Aug 2024",
        before=3.2,
        after=1.0,
        size=8.4,
    )
    for segs in [
        [
            ("Architected scalable ", False),
            ("fintech microservices", True),
            (" (Auth, User, Transaction) in ", False),
            ("Java & Spring Boot", True),
            (" with event-driven updates over ", False),
            ("Apache Kafka", True),
            (".", False),
        ],
        [
            ("Implemented ", False),
            ("JWT authentication with RBAC", True),
            (" and OTP verification to protect transactional endpoints.", False),
        ],
        [
            ("Designed a ", False),
            ("dual-database architecture (PostgreSQL + MongoDB)", True),
            (" with distributed ID generation across services.", False),
        ],
        [
            ("Containerized services with ", False),
            ("Docker Compose", True),
            (" and tuned throughput via ", False),
            ("HikariCP connection pooling", True),
            (" and query optimization.", False),
        ],
    ]:
        _add_bullet(doc, segs, size=body_size, after=bullet_after)

    # Project 3: JobReadyAutomation
    _add_dated_row(
        doc,
        [
            ("▸  JobReadyAutomation — AI Job Intelligence & Command Center  |  ", True, False, ACCENT),
            ("Python, FastAPI, React, Gemini API, Playwright, Neon Postgres", False, True, MUTED),
        ],
        "2026",
        before=3.2,
        after=1.0,
        size=8.4,
    )
    for segs in [
        [
            ("Built an automation platform polling ", False),
            ("100+ live public ATS boards", True),
            (" (Greenhouse, Lever, Ashby, SmartRecruiters) and remote feeds with company/level anti-spam guards and ", False),
            ("Gemini fit scoring", True),
            (".", False),
        ],
        [
            ("Engineered read-only ", False),
            ("IMAP email tracking", True),
            (", draft-first hirer follow-ups, tailored ", False),
            (".docx resume generation", True),
            (", and a Playwright Q&A assistant with strict safety stops.", False),
        ],
        [
            ("Shipped a ", False),
            ("FastAPI + React", True),
            (" web app (signed ", False),
            ("HttpOnly cookie auth", True),
            (", public portfolio, analytics charts) persisted to ", False),
            ("Neon PostgreSQL", True),
            (" and deployable on Render.", False),
        ],
    ]:
        _add_bullet(doc, segs, size=body_size, after=bullet_after)

    # === EDUCATION ===
    _add_section_header(doc, "Education", space_before=section_before)
    _add_dated_row(
        doc,
        [
            ("B.TECH IN COMPUTER SCIENCE & ENGINEERING  |  ", True, False, DARK),
            ("MVGR College of Engineering, Vizianagaram", False, False, BODY),
        ],
        "2019 – 2023",
        before=1.2,
        after=0.6,
        size=8.4,
        keep_with_next=False,
    )
    p_gpa = doc.add_paragraph()
    _set_compact(p_gpa, before=0, after=1.0, line=1.05)
    _add_run(p_gpa, "GPA: 9.0 / 10", size=8.2, bold=True, color=ACCENT)
    _add_run(p_gpa, "  |  ", size=8.2, color=MUTED)
    _add_run(p_gpa, "Dean’s List — All Semesters", size=8.2, bold=True, color=DARK)

    # === ACHIEVEMENTS & CERTIFICATIONS ===
    _add_section_header(doc, "Achievements & Certifications", space_before=section_before)
    _add_bullet(
        doc,
        [
            ("Promoted to Software Engineer", True),
            (" from Associate Software Engineer at ", False),
            ("Infor", True),
            (" for ownership across Infor WMS backend delivery and SLA reliability.", False),
        ],
        size=body_size,
        after=1.1,
    )
    _add_bullet(
        doc,
        [
            ("Certifications: ", True),
            ("AWS Cloud Technical Essentials (edX)  ·  AI For Everyone (Coursera)  ·  RPA Virtual Internship — Blue Prism (AICTE)", False),
        ],
        size=body_size,
        after=0.0,
    )

    OUT_DOCX.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(OUT_DOCX))
    return OUT_DOCX


def export_pdf_via_word(docx_path: Path, pdf_path: Path) -> int:
    """Export DOCX -> PDF using Microsoft Word COM and return exact page count."""
    import subprocess

    ps = rf"""
$word = New-Object -ComObject Word.Application
$word.Visible = $false
$word.DisplayAlerts = 0
try {{
    $doc = $word.Documents.Open('{str(docx_path.resolve())}', $false, $true)
    $doc.Repaginate()
    $pages = $doc.ComputeStatistics(2)
    $doc.ExportAsFixedFormat('{str(pdf_path.resolve())}', 17)
    $doc.Close([ref]$false)
    Write-Output "PAGES=$pages"
}} finally {{
    $word.Quit()
}}
"""
    out = subprocess.check_output(["powershell", "-NoProfile", "-Command", ps], text=True)
    for line in out.splitlines():
        if line.startswith("PAGES="):
            return int(line.split("=", 1)[1].strip())
    raise RuntimeError(f"Could not read page count from Word: {out}")


def main() -> None:
    # Start comfortable and gently tighten only if Word reports > 1 page.
    presets = [
        (8.6, 8.0, 2.0, 0.36),
        (8.4, 7.2, 1.6, 0.33),
        (8.2, 6.5, 1.4, 0.31),
        (8.0, 5.8, 1.1, 0.28),
        (7.8, 5.0, 0.9, 0.26),
    ]
    for body_sz, sec_bef, bul_aft, margin_tb in presets:
        docx_path = build_resume(
            body_size=body_sz,
            section_before=sec_bef,
            bullet_after=bul_aft,
            margin_tb=margin_tb,
        )
        pages = export_pdf_via_word(docx_path, OUT_PDF)
        print(f"Preset body={body_sz} sec={sec_bef} bul={bul_aft} m={margin_tb} -> pages={pages}")
        if pages == 1:
            print(f"SUCCESS: 1-page resume saved to:\n  DOCX: {OUT_DOCX}\n  PDF : {OUT_PDF}")
            return
    raise SystemExit("ERROR: Resume exceeded 1 page even at tightest preset.")


if __name__ == "__main__":
    main()
