const fs = require("node:fs/promises");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { pathToFileURL } = require("node:url");
const { chromium } = require("@playwright/test");

const root = path.resolve(__dirname, "..");
const docs = path.join(root, "docs");
const python = path.join(root, ".venv", process.platform === "win32" ? "Scripts" : "bin",
  process.platform === "win32" ? "python.exe" : "python");
const allGuides = [
  "AGENT_ARCHITECTURE", "EVALUATION_DEEP_DIVE", "S7_SENSOR_DEEP_DIVE",
  "S7_AGENT_INVESTIGATION_DEEP_DIVE", "S7_AGENT_INVESTIGATION_DEEP_DIVE_VI",
  "ONE_PAGE_BRIEF",
];
const generatedNames = new Set(allGuides);

const markdownRenderer = String.raw`
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit
from markdown_it import MarkdownIt

root = Path(sys.argv[1]).resolve()
docs = root / "docs"
parser = MarkdownIt("commonmark", {"html": True}).enable("table")
tokens = parser.parse(sys.stdin.read())
used = set()
for index, token in enumerate(tokens):
    for link in token.children or []:
        if link.type not in {"link_open", "image"}:
            continue
        attr = "src" if link.type == "image" else "href"
        href = link.attrGet(attr) or ""
        url = urlsplit(href)
        if url.scheme or url.netloc or not url.path:
            continue
        file = (docs / unquote(url.path)).resolve()
        if not file.is_relative_to(root):
            raise ValueError(f"Link leaves repository: {href}")
        if file.parent == docs and file.suffix in {".pdf", ".html"}:
            if not file.is_file() and not file.with_suffix(".md").is_file():
                raise ValueError(f"Missing generated document source: {href}")
            continue
        if not file.is_file():
            raise ValueError(f"Missing source: {href}")
        fragment = url.fragment
        if fragment.startswith("L"):
            match = re.fullmatch(r"L(\d+)(?:-L?(\d+))?", fragment)
            count = len(file.read_text(encoding="utf-8").splitlines())
            if not match or not 1 <= int(match[1]) <= int(match[2] or match[1]) <= count:
                raise ValueError(f"Invalid source line: {href}")
    if token.type == "heading_open":
        title = tokens[index + 1].content
        slug = re.sub(r"[^\w\s-]", "", title.lower())
        slug = re.sub(r"[\s_]+", "-", slug).strip("-")
        base, suffix = slug, 1
        while slug in used:
            slug, suffix = f"{base}-{suffix}", suffix + 1
        used.add(slug)
        token.attrSet("id", slug)
sys.stdout.write(parser.renderer.render(tokens, parser.options, {}))
`;

const pdfNormalizer = String.raw`
import re
import sys
from pathlib import Path
import pymupdf

docs = Path(sys.argv[1]).resolve()
for name in sys.argv[2:]:
    output = docs / (name + ".pdf")
    normalized = output.with_suffix(".normalized.pdf")
    document = pymupdf.open(output)
    for page in document:
        for link in page.get_links():
            if link["kind"] != pymupdf.LINK_LAUNCH:
                continue
            filename = re.sub(r"^/([A-Za-z]:)", r"\1", link["file"])
            filename, separator, fragment = filename.partition("#")
            target = Path(filename).resolve()
            if not target.is_file() or not target.is_relative_to(docs):
                raise ValueError(f"Missing or out-of-scope PDF target: {target}")
            if target == output:
                page.update_link({
                    "xref": link["xref"], "from": link["from"],
                    "kind": pymupdf.LINK_GOTO, "page": 0, "to": pymupdf.Point(0, 0),
                })
            else:
                relative = target.relative_to(docs).as_posix()
                page.update_link({**link, "file": relative + (separator + fragment)})
    document.save(normalized, garbage=4, deflate=True)
    document.close()
    normalized.replace(output)
    with pymupdf.open(output) as checked:
        if not checked.page_count:
            raise ValueError(f"Empty PDF: {output}")
        for page in checked:
            for link in page.get_links():
                if link["kind"] == pymupdf.LINK_LAUNCH and (
                    link["file"].startswith("/") or re.match(r"^[A-Za-z]:", link["file"])
                ):
                    raise ValueError(f"Machine-bound PDF link: {output}")
    print(name + ": PDF links normalized.")
`;

const css = `
  @page { size: A4; margin: 18mm 16mm; }
  * { box-sizing: border-box; }
  body { margin: 0; color: #172b4d; background: white; overflow-wrap: anywhere;
    font: 10.4pt/1.5 "Segoe UI", Arial, sans-serif; }
  main { max-width: 178mm; margin: 0 auto; padding: 16px; }
  h1 { font-size: 26pt; line-height: 1.2; color: #123952; margin: 0 0 16pt; }
  h2 { font-size: 17pt; line-height: 1.25; color: #075e55;
    border-bottom: 1px solid #b9d1cf; padding-bottom: 5pt; margin-top: 23pt; }
  h3 { font-size: 13pt; color: #123952; margin-top: 17pt; }
  h1, h2, h3, h4 { break-after: avoid; }
  p { margin: 7pt 0; orphans: 3; widows: 3; }
  a { color: #155e9b; text-decoration: none; overflow-wrap: anywhere; }
  blockquote { margin: 12pt 0; padding: 5pt 12pt; border-left: 4px solid #08765f; }
  ul, ol { padding-left: 20pt; }
  li { margin: 3pt 0; }
  pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f0f4f8;
    border: 1px solid #d5dfe8; border-radius: 5pt; padding: 10pt;
    font: 8.6pt/1.5 Consolas, "Courier New", monospace; }
  code { font: 0.88em Consolas, "Courier New", monospace; }
  table { width: 100%; border-collapse: collapse; font-size: 9pt; margin: 11pt 0; }
  th, td { padding: 6pt; border-bottom: 1px solid #ccd9e2; text-align: left;
    vertical-align: top; overflow-wrap: anywhere; }
  th { background: #e8f1f5; }
  tr { break-inside: avoid; }
  thead { display: table-header-group; }
  figure { margin: 14pt 0; text-align: center; break-inside: avoid; }
  figure svg, img { display: block; width: 100%; height: auto; max-height: 155mm; }
  figcaption, .edition-nav { color: #4b6172; font-size: 9pt; }
  .edition-nav { border-bottom: 1px solid #ccd9e2; padding-bottom: 8pt; margin-bottom: 18pt; }
  @media screen and (max-width: 600px) {
    body { font-size: 10pt; }
    h1 { font-size: 22pt; }
    table { display: block; overflow-x: auto; }
    figure { overflow-x: auto; }
    .diagram svg { min-width: 600px; }
  }
  @media print {
    main { padding: 0; }
    * { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  }
`;

function escape(value) {
  return value.replace(/[&<>"]/g, character =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[character]);
}

async function portableLinks(body) {
  const replacements = new Map();
  for (const match of body.matchAll(/href="([^"]+)"/g)) {
    const href = match[1].replace(/&amp;/g, "&");
    if (/^(?:https?:|mailto:|#)/.test(href)) continue;
    const [file, fragment] = href.split("#");
    const resolved = path.resolve(docs, ...decodeURIComponent(file).split("/"));
    const relative = path.relative(root, resolved);
    if (relative.startsWith("..") || path.isAbsolute(relative)) {
      throw new Error(`Document link leaves repository: ${href}`);
    }
    const name = path.basename(file, ".md");
    if (file.endsWith(".md") && generatedNames.has(name)) {
      replacements.set(match[1], `${name}.html${fragment ? `#${fragment}` : ""}`);
    } else if (file.startsWith("../") || file.startsWith("evidence/") ||
        file.endsWith(".md")) {
      await fs.access(resolved);
      const repositoryPath = relative.split(path.sep).map(encodeURIComponent).join("/");
      replacements.set(match[1], `https://github.com/ntnguyen-so/subsea-integrity-copilot/blob/main/${
        repositoryPath
      }${fragment ? `#${fragment}` : ""}`);
    } else if (!/\.(html|pdf)$/.test(file)) {
      await fs.access(resolved);
    }
  }
  body = body.replace(/href="([^"]+)"/g, (original, href) =>
    replacements.has(href) ? `href="${escape(replacements.get(href))}"` : original);
  for (const match of [...body.matchAll(/src="([^"]+)"/g)]) {
    const file = match[1];
    if (/^data:/.test(file)) continue;
    if (/^[a-z]+:/i.test(file)) throw new Error(`External image: ${file}`);
    const resolved = path.resolve(docs, ...decodeURIComponent(file).split("/"));
    if (!resolved.startsWith(docs + path.sep)) throw new Error(`Image leaves docs: ${file}`);
    const mime = { ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg" }[
      path.extname(resolved).toLowerCase()
    ];
    if (!mime) throw new Error(`Unsupported image: ${file}`);
    const bytes = await fs.readFile(resolved);
    body = body.replaceAll(`src="${file}"`, `src="data:${mime};base64,${bytes.toString("base64")}"`);
  }
  return body;
}

async function renderGuides(names) {
  for (const name of names) {
    if (!generatedNames.has(name)) throw new Error(`Unknown guide: ${name}`);
  }
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    for (const name of names) {
      const language = name.endsWith("_VI") ? "vi" : "en";
      const family = name.replace(/_VI$/, "");
      const alternate = language === "vi" ? family : `${family}_VI`;
      const source = await fs.readFile(path.join(docs, `${name}.md`), "utf8");
      const rendered = spawnSync(python, ["-X", "utf8", "-c", markdownRenderer, root], {
        input: source, encoding: "utf8", maxBuffer: 16 * 1024 * 1024,
      });
      if (rendered.error) throw rendered.error;
      if (rendered.status !== 0) throw new Error(rendered.stderr || "Markdown render failed");
      let markup = rendered.stdout;
      if (name === "ONE_PAGE_BRIEF") {
        markup = markup.replace(
          /<p>(<img [^>]+>)<\/p>\s*<p>(Figure \d+\.[\s\S]*?)<\/p>/g,
          '<figure class="brief-figure">$1<figcaption>$2</figcaption></figure>',
        );
      }
      const body = await portableLinks(markup);
      const briefCss = name === "ONE_PAGE_BRIEF" ? `
body { font: 10pt/1.25 Arial, sans-serif; }
h1 { font-size: 18pt; margin-bottom: 8pt; }
p { margin: 0 0 6pt; }
.brief-figure { display: grid; grid-template-columns: 45% 1fr;
  gap: 12pt; align-items: start; text-align: left; margin: 0 0 10pt; }
.edition-nav { display: none; }
@media screen and (max-width: 600px) {
  .brief-figure { grid-template-columns: 1fr; }
}` : "";
      const title = source.split(/\r?\n/, 1)[0].replace(/^# /, "");
      const alternateLink = generatedNames.has(alternate)
        ? ` · <a href="${alternate}.html">${language === "vi" ? "English" : "Tiếng Việt"}</a>` : "";
      const html = `<!doctype html><html lang="${language}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escape(title)}</title><style>${css}${briefCss}</style></head><body><main>
<nav class="edition-nav">Subsea Lens${alternateLink} · <a href="${name}.pdf">PDF</a>
 · <a href="https://github.com/ntnguyen-so/subsea-integrity-copilot">Project</a></nav>
${body}</main></body></html>`;
      const file = path.join(docs, `${name}.html`);
      await fs.writeFile(file, html, "utf8");
      const page = await browser.newPage({ viewport: { width: 1000, height: 900 } });
      await page.route(/^https?:/, route => route.abort());
      await page.goto(pathToFileURL(file).href);
      await page.evaluate(() => document.fonts.ready);
      const audit = await page.evaluate(() => {
        const ids = [...document.querySelectorAll("[id]")].map(node => node.id);
        return {
          broken: [...document.querySelectorAll('a[href^="#"]')]
            .map(link => decodeURIComponent(link.getAttribute("href").slice(1)))
            .filter(id => !document.getElementById(id)),
          duplicates: ids.filter((id, index) => ids.indexOf(id) !== index),
          missingImages: [...document.images].filter(image => !image.complete || !image.naturalWidth).length,
          overflow: document.documentElement.scrollWidth > window.innerWidth,
          headings: document.querySelectorAll("h2").length,
          diagrams: document.querySelectorAll("svg, img").length,
        };
      });
      if (audit.broken.length || audit.duplicates.length || audit.missingImages || audit.overflow) {
        throw new Error(`${name}: invalid document: ${JSON.stringify(audit)}`);
      }
      await fs.writeFile(file, await page.content(), "utf8");
      const pdf = await page.pdf({
        path: path.join(docs, `${name}.pdf`), format: "A4", printBackground: true,
        displayHeaderFooter: true, headerTemplate: "<span></span>",
        footerTemplate: `<div style="width:100%;margin:0 16mm;font:8px Arial;color:#62788a">
Subsea Lens · ${language.toUpperCase()} <span style="float:right"><span class="pageNumber"></span>
 / <span class="totalPages"></span></span></div>`,
        margin: { top: "18mm", bottom: "18mm", left: "16mm", right: "16mm" },
        tagged: true, outline: true,
      });
      const pages = (pdf.toString("latin1").match(/\/Type\s*\/Page\b/g) || []).length;
      if (!pages) throw new Error(`${name}: empty PDF`);
      if (name === "ONE_PAGE_BRIEF" && pages !== 1) {
        throw new Error(`ONE_PAGE_BRIEF must be one page, found ${pages}`);
      }
      await page.setViewportSize({ width: 390, height: 844 });
      if (await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)) {
        throw new Error(`${name}: mobile horizontal overflow`);
      }
      console.log(`${name}: ${pages} pages, ${audit.headings} headings, ${
        audit.diagrams
      } diagrams/images; anchors/images/layout checked.`);
      await page.close();
    }
    for (const name of names) {
      const html = await fs.readFile(path.join(docs, `${name}.html`), "utf8");
      for (const match of html.matchAll(/href="([^"#]+\.html)(?:#([^"]+))?"/g)) {
        if (/^[a-z]+:/i.test(match[1])) continue;
        const target = await fs.readFile(path.join(docs, match[1]), "utf8");
        if (match[2] && !target.includes(`id="${decodeURIComponent(match[2])}"`)) {
          throw new Error(`${name}: missing cross-document anchor ${match[0]}`);
        }
      }
    }
  } finally {
    await browser.close();
  }
  const normalized = spawnSync("uv", [
    "run", "--no-project", "--with", "pymupdf==2.1", "python", "-X", "utf8",
    "-c", pdfNormalizer, docs, ...names,
  ], { encoding: "utf8", maxBuffer: 16 * 1024 * 1024 });
  if (normalized.error) throw normalized.error;
  if (normalized.status !== 0) throw new Error(normalized.stderr || "PDF normalization failed");
  process.stdout.write(normalized.stdout);
}

module.exports = { renderGuides };
if (require.main === module) {
  const names = process.argv.includes("--all") ? allGuides : ["AGENT_ARCHITECTURE"];
  renderGuides(names).catch(error => { console.error(error); process.exitCode = 1; });
}
