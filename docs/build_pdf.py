"""Build docs/Interview_Guide.pdf from the repository's markdown, with Mermaid diagrams rendered.

    pip install -r docs/requirements-docs.txt
    python docs/build_pdf.py

Markdown -> one HTML file (Mermaid loaded from the jsDelivr CDN) -> headless Microsoft Edge / Chrome
--print-to-pdf. Needs network access for the Mermaid script.
"""
from __future__ import annotations

import html
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parent.parent
OUT_HTML = ROOT / "docs" / "build" / "Interview_Guide.html"
OUT_PDF = ROOT / "docs" / "Interview_Guide.pdf"
REPO_URL = "https://github.com/smartai4u/multiagent-claims-triage-foundry"

PARTS = [
    ("Part 1", "Solution overview", ROOT / "README.md"),
    ("Part 2", "Architecture and workflow", ROOT / "docs" / "ARCHITECTURE.md"),
    ("Part 3", "Azure setup: every step", ROOT / "AZURE_SETUP_GUIDE.md"),
    ("Part 4", "Interview demo walkthrough", ROOT / "docs" / "DEMO_WALKTHROUGH.md"),
    ("Part 5", "Interview questions and answers", ROOT / "docs" / "INTERVIEW_QA.md"),
]

CSS = """
@page { size: A4; margin: 16mm 14mm 16mm 14mm; }
* { box-sizing: border-box; }
body { font-family: "Segoe UI", Arial, sans-serif; font-size: 10.2pt; line-height: 1.45; color: #1f2328; }
h1 { font-size: 20pt; color: #0b3d91; border-bottom: 3px solid #0b3d91; padding-bottom: 4px; margin-top: 0; }
h2 { font-size: 14pt; color: #0b3d91; margin-top: 18px; border-bottom: 1px solid #d0d7de; padding-bottom: 2px; }
h3 { font-size: 11.5pt; color: #24292f; margin-top: 14px; }
h2, h3 { break-after: avoid; }
p, li { orphans: 3; widows: 3; }
.part { break-before: page; }
.part-label { font-size: 10pt; letter-spacing: 2px; text-transform: uppercase; color: #57606a; margin-bottom: 2px; }
table { border-collapse: collapse; width: 100%; margin: 8px 0 12px; font-size: 9pt; }
th, td { border: 1px solid #d0d7de; padding: 4px 6px; vertical-align: top; text-align: left; }
th { background: #eef3fb; }
tr { break-inside: avoid; }
code { font-family: Consolas, "Courier New", monospace; font-size: 8.8pt; background: #f3f4f6; padding: 0 3px; border-radius: 3px; }
pre { background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 5px; padding: 7px 9px; white-space: pre-wrap; word-break: break-word; break-inside: avoid; }
pre code { background: none; padding: 0; }
blockquote { border-left: 4px solid #0b3d91; margin: 8px 0; padding: 4px 10px; background: #f3f7ff; color: #24292f; }
.mermaid { text-align: center; margin: 10px 0 14px; break-inside: avoid; }
@page wide { size: A4 landscape; margin: 12mm; }
.mermaid.wide { page: wide; break-before: page; break-after: page; }
.mermaid.wide svg { max-height: 180mm; width: 100% !important; }
.mermaid svg { max-width: 100% !important; height: auto; max-height: 235mm; }
a { color: #0b5cd6; text-decoration: none; }
.cover { height: 255mm; display: flex; flex-direction: column; justify-content: center; }
.cover h1 { font-size: 28pt; border: none; }
.cover .sub { font-size: 14pt; color: #57606a; margin-bottom: 28px; }
.cover table { width: auto; font-size: 10.5pt; }
.toc li { margin: 4px 0; font-size: 11pt; }
"""


def md_to_html(text: str) -> str:
    """Markdown -> HTML; ```mermaid fences become <div class="mermaid"> for client-side rendering."""
    blocks: list[str] = []

    def keep(match: re.Match) -> str:
        blocks.append(match.group(1))
        return f"\n\nMERMAIDBLOCK{len(blocks) - 1}\n\n"

    text = re.sub(r"```mermaid\n(.*?)```", keep, text, flags=re.S)
    out = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    for i, block in enumerate(blocks):
        first = block.strip().splitlines()[0].strip()
        wide = first.startswith("sequenceDiagram")  # many participants: give it a landscape page
        cls = "mermaid wide" if wide else "mermaid"
        out = out.replace(f"<p>MERMAIDBLOCK{i}</p>", f'<div class="{cls}">{html.escape(block)}</div>')
    # Checklist boxes from GitHub markdown
    out = out.replace("[ ] ", "&#9744; ")
    return out


def build_html() -> str:
    sections = []
    for label, title, path in PARTS:
        if not path.exists():  # optional parts may not be in every checkout
            continue
        body = md_to_html(path.read_text(encoding="utf-8"))
        sections.append(f'<section class="part"><div class="part-label">{label}: {title}</div>{body}</section>')
    toc = "".join(f"<li><b>{label}</b> &nbsp; {title}</li>" for label, title, path in PARTS if path.exists())
    cover = f"""
    <div class="cover">
      <h1>Multi-Agent Insurance Claims Triage Assistant</h1>
      <div class="sub">Azure AI Foundry Agent Service &middot; Azure AI Search &middot; Application Insights<br/>
      Solution guide, demo walkthrough and interview Q&amp;A</div>
      <table>
        <tr><th>Repository</th><td><a href="{REPO_URL}">{REPO_URL}</a></td></tr>
        <tr><th>Stack</th><td>Python 3.13 &middot; azure-ai-agents &middot; azure-ai-projects &middot; azure-search-documents &middot; OpenTelemetry</td></tr>
        <tr><th>Models</th><td>gpt-4.1-mini, gpt-4.1-nano, text-embedding-3-small</td></tr>
        <tr><th>Generated</th><td>{date.today():%d %B %Y}</td></tr>
      </table>
      <h2>Contents</h2>
      <ol class="toc" style="list-style:none;padding-left:0">{toc}</ol>
    </div>"""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Claims Triage Assistant - Interview Guide</title>
<style>{CSS}</style>
<script src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"></script>
</head><body>
{cover}
{''.join(sections)}
<script>
  mermaid.initialize({{ startOnLoad: false, theme: "neutral", securityLevel: "loose",
                       flowchart: {{ useMaxWidth: true, htmlLabels: true }}, sequence: {{ useMaxWidth: true }} }});
  mermaid.run({{ querySelector: ".mermaid" }}).then(() => document.body.setAttribute("data-mermaid", "done"))
    .catch(e => {{ document.body.setAttribute("data-mermaid", "error"); console.error(e); }});
</script>
</body></html>"""


def find_browser() -> str:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge") or "", shutil.which("google-chrome") or "", shutil.which("chromium") or "",
    ]
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise SystemExit("No Edge/Chrome found for printing to PDF")


def main() -> int:
    OUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    OUT_HTML.write_text(build_html(), encoding="utf-8")
    browser = find_browser()
    profile = OUT_HTML.parent / "browser-profile"
    cmd = [browser, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={profile}",
           "--virtual-time-budget=60000", "--no-pdf-header-footer", f"--print-to-pdf={OUT_PDF}", OUT_HTML.as_uri()]
    if OUT_PDF.exists():
        OUT_PDF.unlink()
    subprocess.run(cmd, timeout=240, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not OUT_PDF.exists():
        raise SystemExit("the browser did not write the PDF; run the command printed below by hand:\n" + " ".join(cmd))
    shutil.rmtree(profile, ignore_errors=True)
    print(f"HTML: {OUT_HTML}\nPDF:  {OUT_PDF} ({OUT_PDF.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
