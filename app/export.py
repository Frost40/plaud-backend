"""Note downloads. The dashboard's own reading view (dashboard.html, ?export=) is the only renderer: a headless
Edge/Chrome opens it, then prints it (PDF), saves it (HTML) or hands its elements to the small Word writer below."""
import base64
import html
import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from websockets.sync.client import connect

from app.config import cfg

TYPES = {"md": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8", "pdf": "application/pdf",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
SCALE = 0.8            # paper is narrower than the screen: 80% keeps the on-screen proportions
PAGE_W, MARGIN = 794, 45   # A4 width and the 12 mm @page margin, in CSS pixels


def markdown(rec: dict, label: str, body: str) -> str:
    body = re.sub(r"^\s*From \[\[[^\]\n]*\]\][ \t]*\n", "", body).strip()
    meta = " · ".join(str(x) for x in (rec["date"], rec["duration"], label) if x)
    return f"# {rec['title']}\n\n*{meta}*\n\n{body}\n"


# ---- headless browser, driven over the DevTools protocol ----

def _browser() -> str:
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for tail in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
        for root in filter(None, roots):
            if (exe := Path(root) / tail).is_file():
                return str(exe)
    if exe := next(filter(None, map(shutil.which, ("msedge", "chrome", "google-chrome", "chromium"))), None):
        return exe
    raise RuntimeError("PDF, Word and web-page downloads need Microsoft Edge or Google Chrome on the server PC")


class _Page:
    """One export page in a throwaway browser profile."""

    def __init__(self, url: str, timeout: float = 45):
        self.url, self.deadline = url, time.monotonic() + timeout

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="plaud-export-", ignore_cleanup_errors=True)
        self.ws, self.ids = None, itertools.count(1)
        self.proc = subprocess.Popen(
            [_browser(), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self.tmp.name}",
             "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--hide-scrollbars", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            port_file = Path(self.tmp.name) / "DevToolsActivePort"
            while True:
                try:
                    if len(lines := port_file.read_text().split()) == 2:
                        break
                except OSError:   # not written yet, or still locked by the browser
                    pass
                if time.monotonic() > self.deadline:
                    raise RuntimeError("the browser did not start")
                time.sleep(0.05)
            self.ws = connect(f"ws://127.0.0.1:{lines[0]}{lines[1]}", max_size=None, proxy=None)
            target = self.call("Target.createTarget", url="about:blank")["targetId"]
            self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
            # lay the page out at the width it will have on paper, so mind maps are drawn to fit
            self.call("Emulation.setDeviceMetricsOverride", width=round((PAGE_W - 2 * MARGIN) / SCALE), height=1200,
                      deviceScaleFactor=1, mobile=False)
            self.call("Page.enable")
            self.call("Page.navigate", url=self.url)
            while self._recv().get("method") != "Page.loadEventFired":
                pass
            self.js("window.exportReady.then(() => document.fonts.ready).then(() => true)")
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        try:
            if self.ws:
                self.session = None
                self.call("Browser.close")
                self.ws.close()
            self.proc.wait(5)
        except Exception:
            pass
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(5)
            self.tmp.cleanup()

    session = None

    def _recv(self) -> dict:
        try:
            return json.loads(self.ws.recv(timeout=max(0.1, self.deadline - time.monotonic())))
        except TimeoutError:
            raise RuntimeError("drawing the note took too long") from None

    def call(self, method: str, **params) -> dict:
        i = next(self.ids)
        self.ws.send(json.dumps({"id": i, "method": method, "params": params}
                                | ({"sessionId": self.session} if self.session else {})))
        while (msg := self._recv()).get("id") != i:
            pass
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error'].get('message')}")
        return msg["result"]

    def js(self, code: str):
        res = self.call("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True)
        if err := res.get("exceptionDetails"):
            raise RuntimeError(err.get("exception", {}).get("description") or err.get("text") or "page error")
        return res["result"].get("value")

    def pdf(self) -> bytes:
        res = self.call("Page.printToPDF", printBackground=True, preferCSSPageSize=True, scale=SCALE,
                        generateTaggedPDF=True, generateDocumentOutline=True)
        return base64.b64decode(res["data"])

    def shot(self, box: dict) -> bytes:
        res = self.call("Page.captureScreenshot", format="png", captureBeyondViewport=True, clip=box | {"scale": 2})
        return base64.b64decode(res["data"])


def build(rec: dict, file: str, fmt: str) -> bytes:
    try:
        return _build(rec, file, fmt)
    except Exception:   # a browser start can fail once in a while
        logging.getLogger(__name__).warning("Export to %s failed, trying once more", fmt, exc_info=True)
        return _build(rec, file, fmt)


def _build(rec: dict, file: str, fmt: str) -> bytes:
    url = f"http://{cfg['host']}:{cfg['port']}/?export={quote(rec['id'] + '/' + file, safe='')}"
    with _Page(url) as page:
        if fmt == "pdf":
            return page.pdf()
        if fmt == "html":
            return page.js("""`<!doctype html>\n<html lang="en" data-theme="light">\n<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>${esc(document.title)}</title>
<style>${document.querySelector("style").textContent}</style>\n${document.querySelector("main").outerHTML}\n</html>\n`""").encode()
        got = page.js(_COLLECT)
        shots = [page.shot(b) for b in got["figures"]]
        return docx(got["html"], got["colours"], list(zip(shots, got["figures"])), rec.get("language"))


# Word knows neither oklch() nor var(): let the browser resolve every colour to plain hex.
_COLLECT = r"""(() => {
  const cx = Object.assign(document.createElement("canvas"), { width:1, height:1 }).getContext("2d", { willReadFrequently:true });
  const hex = (c) => { cx.clearRect(0, 0, 1, 1); cx.fillStyle = c; cx.fillRect(0, 0, 1, 1);
    return [...cx.getImageData(0, 0, 1, 1).data].slice(0, 3).map(v => v.toString(16).padStart(2, "0")).join("").toUpperCase(); };
  const main = document.querySelector("main"), root = getComputedStyle(document.documentElement);
  const colours = Object.fromEntries(["bg", "card", "sunk", "line", "ink", "mute", "acc", "acc-soft"].map(k => [k, hex(root.getPropertyValue("--" + k))]));
  for (const c of main.querySelectorAll(".callout")) { const s = getComputedStyle(c); c.dataset.c = hex(s.getPropertyValue("--c")); c.dataset.bg = hex(s.backgroundColor); }
  for (const c of main.querySelectorAll(".sec, .topic")) { const s = getComputedStyle(c.firstElementChild, "::before"); c.dataset.c = hex(s.backgroundColor); c.dataset.on = hex(s.color); }
  for (const c of main.querySelectorAll("tr:first-child > *")) c.dataset.w = Math.round(c.getBoundingClientRect().width);
  const figures = [...main.querySelectorAll("figure:not(.bad)")].map((f, i) => {
    f.dataset.fig = i; const b = f.getBoundingClientRect();
    return { x:b.x + scrollX, y:b.y + scrollY, width:b.width, height:b.height };
  });
  return { html:main.outerHTML, colours, figures };
})()"""


# ---- Word: the rendered elements as WordprocessingML ----

class _Node:
    def __init__(self, tag, attrs=(), parent=None):
        self.tag, self.attrs, self.parent, self.kids = tag, dict(attrs), parent, []
        self.cls = (self.attrs.get("class") or "").split()

    def find(self, tag):
        for k in self.kids:
            if isinstance(k, _Node):
                if k.tag == tag:
                    yield k
                yield from k.find(tag)

    def text(self) -> str:
        return "".join(k if isinstance(k, str) else "\n" if k.tag == "br" else k.text() for k in self.kids)


class _Tree(HTMLParser):
    VOID = {"br", "hr", "img", "input", "meta", "link", "wbr"}

    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.root = self.at = _Node("root")
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.at)
        self.at.kids.append(node)
        if tag not in self.VOID:
            self.at = node

    def handle_startendtag(self, tag, attrs):   # SVG shapes
        self.at.kids.append(_Node(tag, attrs, self.at))

    def handle_endtag(self, tag):
        node = self.at
        while node.parent and node.tag != tag:
            node = node.parent
        if node.parent:
            self.at = node.parent

    def handle_data(self, data):
        self.at.kids.append(data)


INLINE = {"span", "strong", "b", "em", "i", "code", "mark", "s", "del", "a", "br", "input", "img", "sub", "sup"}
SERIF, SANS, MONO = "Cambria", "Segoe UI", "Consolas"
PT = 0.68            # CSS px -> points: 15.5 px body text becomes 10.5 pt
WIDTH = 9866         # text width of A4 with 18 mm margins, in twentieths of a point


def _x(s) -> str:
    return html.escape(re.sub(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "", str(s)))


class _Word:
    def __init__(self, colours: dict, figures: list):
        self.c, self.figures = colours, figures
        self.links, self.lists = [], []

    # -- text runs --
    def run(self, text: str, f: dict) -> str:
        fonts = "".join(f' w:{a}="{f["font"]}"' for a in ("ascii", "hAnsi", "cs")) if f.get("font") else ""
        props = (f"<w:rFonts{fonts}/>" if fonts else "") + ("<w:b/>" if f.get("b") else "") + ("<w:i/>" if f.get("i") else "") \
            + ("<w:caps/>" if f.get("caps") else "") + ("<w:strike/>" if f.get("strike") else "") \
            + (f'<w:color w:val="{f["color"]}"/>' if f.get("color") else "") \
            + (f'<w:spacing w:val="{f["track"]}"/>' if f.get("track") else "") \
            + (f'<w:sz w:val="{round(f["px"] * PT * 2)}"/><w:szCs w:val="{round(f["px"] * PT * 2)}"/>' if f.get("px") else "") \
            + ('<w:u w:val="single"/>' if f.get("u") else "") \
            + (f'<w:shd w:val="clear" w:color="auto" w:fill="{f["fill"]}"/>' if f.get("fill") else "") \
            + (f'<w:vertAlign w:val="{f["vert"]}"/>' if f.get("vert") else "")
        inner = "<w:br/>".join(f'<w:t xml:space="preserve">{_x(t)}</w:t>' if t else "" for t in text.split("\n"))
        return f"<w:r><w:rPr>{props}</w:rPr>{inner}</w:r>"

    def inline(self, kids: list, f: dict) -> str:
        """Runs for inline nodes, with HTML's whitespace rules (a "\\n" piece is a real line break)."""
        pieces: list[tuple[str, dict]] = []

        def walk(nodes, f):
            for k in nodes:
                if isinstance(k, str):
                    pieces.append((re.sub(r"[ \t\r\n]+", " ", k), f))
                elif k.tag == "br":
                    pieces.append(("\n", f))
                elif k.tag == "input":
                    done = "checked" in k.attrs
                    pieces.append(("☑" if done else "☐", f | {"font": "Segoe UI Symbol", "color": self.c["acc" if done else "mute"], "px": 17}))
                    pieces.append(("\t", f))
                elif "hid" in k.cls:   # the number or brackets the badge and time line stand for
                    continue
                elif k.tag == "img":
                    pieces.append((k.attrs.get("alt") or "image", f))
                elif "math" in k.cls:   # Word gets the readable LaTeX source, not a drawn formula
                    pieces.append((re.sub(r"\s+", " ", k.attrs["data-md"]), f | {"font": MONO, "fill": self.c["sunk"], "px": 13.3}))
                elif "ts-chip" in k.cls:
                    pieces.append((k.text(), f | {"color": self.c["mute"], "px": 13}))
                elif "callout-title" in k.cls:
                    walk(k.kids, f | {"b": 1, "color": f.get("title")})
                    pieces.append(("\n", f))
                elif k.tag == "em" and f.get("task"):   # the owner of a task
                    pieces.append((f"\u00a0{k.text()}\u00a0", f | {"fill": self.c["sunk"], "color": self.c["ink"], "px": 12.5}))
                else:
                    more = {"strong": {"b": 1}, "b": {"b": 1}, "em": {"i": not f.get("i")}, "i": {"i": 1},
                            "code": {"font": MONO, "fill": self.c["sunk"], "px": 13.3}, "mark": {"fill": self.c["mark"]},
                            "s": {"strike": 1}, "del": {"strike": 1}, "sub": {"vert": "subscript"}, "sup": {"vert": "superscript"},
                            "a": {"u": 1, "href": k.attrs.get("href")}}.get(k.tag, {})
                    if "band" in k.cls:   # a topic written as a list item
                        more = {"b": 1}
                    elif "wiki" in k.cls:
                        more = {"b": 1, "color": self.c["acc"]}
                    elif "embed" in k.cls:
                        more = {"color": self.c["mute"], "px": 13}
                    elif "when" in k.cls:
                        pieces.append(("   ", f))
                        more = {"b": 0, "color": self.c["mute"], "px": 13}
                    walk(k.kids, f | more)

        walk(kids, f)
        while pieces and not pieces[-1][0].strip(" \n"):
            pieces.pop()
        out, start = [], True
        for text, g in pieces:
            if start and text not in ("\n", "\t"):
                text = text.lstrip(" ")
            if not text:
                continue
            start = text in ("\n", "\t") or text.endswith(" ")
            xml = "<w:r><w:tab/></w:r>" if text == "\t" else self.run(text, g)
            if (href := g.get("href")) and re.match(r"(https?|mailto):", href, re.I):
                self.links.append(href)
                xml = f'<w:hyperlink r:id="link{len(self.links)}">{xml}</w:hyperlink>'
            out.append(xml)
        return "".join(out)

    # -- paragraphs and boxes --
    @staticmethod
    def para(runs: str, style="", num=None, left=0, hang=0, before=0, after=100, border="", jc="", keep=False, line=300) -> str:
        return ("<w:p><w:pPr>" + (f'<w:pStyle w:val="{style}"/>' if style else "") + ("<w:keepNext/>" if keep else "")
                + (f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>' if num else "")
                + (f"<w:pBdr>{border}</w:pBdr>" if border else "")
                + (f'<w:tabs><w:tab w:val="left" w:pos="{left}"/></w:tabs>' if hang else "")
                + f'<w:spacing w:before="{before}" w:after="{after}" w:line="{line}" w:lineRule="auto"/>'
                + f'<w:ind w:left="{left}" w:hanging="{hang}"/>' + (f'<w:jc w:val="{jc}"/>' if jc else "")
                + f"</w:pPr>{runs}</w:p>")

    GAP = '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="{0}" w:lineRule="exact"/></w:pPr></w:p>'   # Word joins tables that touch

    def table(self, rows: list, width: int, left=0, border="", pad=(100, 160), gap=160, head=False, split=True, cols=None, flow=False) -> str:
        """rows: lists of (cell content, fill). cols: relative column widths. flow: rows are the blocks of one card,
        so Word can break pages between them; only the card's ends get vertical padding."""
        n = max(map(len, rows))
        cols = [width * c // sum(cols) for c in cols] if cols else [width // n] * n

        def ends(i):
            top, bottom = pad[0] if i == 0 else 0, pad[0] if i == len(rows) - 1 else 0
            if not bottom and "</w:tbl>" in rows[i][0][0][-220:]:   # Word hides the spacer after a table that ends a cell
                bottom = 160
            return f'<w:tcMar><w:top w:w="{top}" w:type="dxa"/><w:bottom w:w="{bottom}" w:type="dxa"/></w:tcMar>' if flow else ""
        grid = "".join(f'<w:gridCol w:w="{w}"/>' for w in cols)
        trs = "".join(
            "<w:tr><w:trPr>" + ("" if split else "<w:cantSplit/>") + ("<w:tblHeader/>" if head and i == 0 else "") + "</w:trPr>"
            + "".join(f'<w:tc><w:tcPr><w:tcW w:w="{w}" w:type="dxa"/><w:shd w:val="clear" w:color="auto" w:fill="{fill}"/>{ends(i)}</w:tcPr>'
                      f'{xml or "<w:p/>"}</w:tc>' for (xml, fill), w in zip(row, cols)) + "</w:tr>" for i, row in enumerate(rows))
        return (f'<w:tbl><w:tblPr><w:tblW w:w="{width}" w:type="dxa"/><w:tblInd w:w="{left}" w:type="dxa"/>'
                f"<w:tblBorders>{border}</w:tblBorders>" + '<w:tblLayout w:type="fixed"/>'
                + f'<w:tblCellMar><w:top w:w="{pad[0]}" w:type="dxa"/><w:left w:w="{pad[1]}" w:type="dxa"/>'
                f'<w:bottom w:w="{pad[0]}" w:type="dxa"/><w:right w:w="{pad[1]}" w:type="dxa"/></w:tblCellMar></w:tblPr>'
                f'<w:tblGrid>{grid}</w:tblGrid>{trs}</w:tbl>' + self.GAP.format(gap))

    def lines(self, sides="top left bottom right insideH") -> str:
        return "".join(f'<w:{s} w:val="single" w:sz="4" w:space="0" w:color="{self.c["line"]}"/>' for s in sides.split())

    # -- block elements --
    def blocks(self, node: _Node, width: int, f: dict, left=0, depth=0, first: dict | None = None) -> str:
        return "".join(self.parts(node, width, f, left, depth, first))

    def parts(self, node: _Node, width: int, f: dict, left=0, depth=0, first: dict | None = None) -> list[str]:
        """`first` holds paragraph settings (bullet, hanging indent) for the first paragraph only."""
        out, pending = [], []
        base = dict(left=left) | ({"after": 240} if "meta" in node.cls else {})

        def flush():
            nonlocal first
            runs = self.inline(pending, f)
            pending.clear()
            if runs:
                out.append(self.para(runs, **(first or base)))
                first = None

        for k in node.kids:
            if isinstance(k, str) or k.tag in INLINE:
                pending.append(k)
                continue
            flush()
            if "math" in k.cls:   # a formula on a line of its own
                pending.append(k)
                flush()
            elif k.tag == "p":
                pending.extend(k.kids)
                flush()
            elif k.tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                out.append(self.heading(k, node))
            elif k.tag in ("ul", "ol"):
                out.append(self.list(k, width, f, left, depth))
            elif k.tag == "section" and "k-actions" not in k.cls:   # sections and topics: running text; only the actions get a sheet
                out.append(self.blocks(k, width, f))
            elif k.tag == "section":
                out.append(self.table([[(xml, self.c["card"])] for xml in self.parts(k, width - 560, f)], width,
                                      border=self.lines("top left bottom right"), pad=(220, 280), gap=240, flow=True))
            elif k.tag == "blockquote":
                c, bg = k.attrs.get("data-c"), k.attrs.get("data-bg")
                bar = f'<w:left w:val="single" w:sz="24" w:space="0" w:color="{c or self.c["acc"]}"/>'
                inner = f | ({"title": c} if c else {"font": SERIF, "i": 1, "px": 16.5})
                fill = bg or self.c["card" if self.in_card(k) else "bg"]
                out.append(self.table([[(self.blocks(k, width - left - 440, inner), fill)]], width - left, left,
                                      border=bar, pad=(100 if c else 30, 220)))
            elif k.tag == "pre":
                runs = self.run(k.text().rstrip("\n"), {"font": MONO, "px": 13})
                out.append(self.table([[(self.para(runs, after=0, line=260), self.c["sunk"])]], width - left, left, pad=(140, 180)))
            elif k.tag == "hr":
                out.append(self.para("", border=f'<w:bottom w:val="single" w:sz="4" w:space="1" w:color="{self.c["line"]}"/>', after=200))
            elif k.tag == "table":
                out.append(self.grid(k, width - left, f, left))
            elif k.tag == "figure" and "data-fig" in k.attrs:
                out.append(self.picture(int(k.attrs["data-fig"]), width - left, k.attrs.get("aria-label") or "Diagram"))
            else:   # div, main, or a diagram that could not be drawn
                out.append(self.blocks(k, width, f | ({"color": self.c["mute"], "px": 13} if "meta" in k.cls else {}), left, depth))
        flush()
        if first:   # an empty list item still shows its bullet
            out.insert(0, self.para("", **first))
        return out

    @staticmethod
    def in_card(node: _Node) -> bool:
        while node := node.parent:
            if node.tag == "section":
                return True
        return False

    def heading(self, k: _Node, parent: _Node) -> str:
        level = int(k.tag[1])
        opens = next((x for x in parent.kids if isinstance(x, _Node)), None) is k
        if "topic" in parent.cls and opens:   # its number on its shade, as on screen
            n = self.run(f'\u00a0{k.attrs["data-n"]}\u00a0', {"font": SANS, "px": 18, "b": 1, "color": parent.attrs.get("data-on"), "fill": parent.attrs.get("data-c")}) + self.run("  ", {}) if "data-n" in k.attrs else ""
            return self.para(n + self.inline(k.kids, {"font": SANS, "px": 18, "b": 1}), "Heading3", before=300, after=80, keep=True, line=264)
        if parent.tag == "section" and opens:   # a section's title, in the colour of its kind
            return self.para(self.inline(k.kids, {"px": 23, "color": parent.attrs.get("data-c") or self.c["ink"]}), "Heading2",
                             before=0 if "k-actions" in parent.cls else 360, after=0, keep=True, line=264) + self.GAP.format(160).replace("<w:pPr>", "<w:pPr><w:keepNext/>")
        if parent.tag == "section":
            return self.para(self.inline(k.kids, {"font": SANS, "px": 11.5, "b": 1, "caps": 1, "track": 14, "color": self.c["mute"]}),
                             "Heading3", before=240, after=80, keep=True)
        px = {1: 30, 2: 24, 3: 20}.get(level, 17)
        return self.para(self.inline(k.kids, {"px": px}), f"Heading{min(level, 3)}", before=0 if level == 1 else 280,
                         after=60 if level == 1 else 100, keep=True, line=264)

    def list(self, k: _Node, width: int, f: dict, left: int, depth: int) -> str:
        items = [x for x in k.kids if isinstance(x, _Node) and x.tag == "li"]
        if any("task" in x.cls for x in items):
            rows = []
            for x in items:
                g = f | {"task": 1} | ({"color": self.c["mute"]} if "done" in x.cls else {})
                first = dict(left=380, hang=380, after=0) if "task" in x.cls else None
                rows.append([(self.cell_end(self.blocks(x, width - left - 320, g, 380 if first else 0, 1, first)), self.c["bg"])])
            return self.table(rows, width - left, left, border=self.lines(), pad=(90, 160), split=False)
        level = min(depth, 8)
        num = 1
        if k.tag == "ol":   # every numbered list counts from its own start
            start = k.attrs.get("start") or "1"
            self.lists.append((level, int(start) if start.isdigit() else 1))
            num = len(self.lists) + 1
        inner = left + 380
        return "".join(self.blocks(x, width, f, inner, depth + 1, dict(num=(num, level), left=inner, hang=300, after=70)) for x in items)

    @staticmethod
    def cell_end(xml: str) -> str:
        return xml or "<w:p/>"

    def grid(self, k: _Node, width: int, f: dict, left: int) -> str:
        rows = []
        for i, tr in enumerate(k.find("tr")):
            row = []
            for cell in (x for x in tr.kids if isinstance(x, _Node) and x.tag in ("td", "th")):
                head = cell.tag == "th"
                g = f | ({"px": 11.5, "b": 1, "caps": 1, "track": 10, "color": self.c["mute"]} if head else {"px": 14})
                align = re.search(r"text-align:\s*(center|right)", cell.attrs.get("style") or "")
                xml = self.para(self.inline(cell.kids, g), after=0, line=276, jc=align[1] if align else "")
                row.append((xml, self.c["sunk"] if head else self.c["zebra"] if i % 2 == 0 else self.c["card"]))
            rows.append(row)
        n = max(map(len, rows), default=0)
        if not n:
            return ""
        rows = [r + [("", self.c["card"])] * (n - len(r)) for r in rows]
        cols = [int(x.attrs.get("data-w") or 0) for x in next(k.find("tr")).kids if isinstance(x, _Node)]
        cols = cols if len(cols) == n and all(cols) else None
        return self.table(rows, width, left, border=self.lines(), pad=(80, 130), head=True, split=False, cols=cols)

    def picture(self, i: int, width: int, alt: str) -> str:
        box = self.figures[i][1]
        emu = min(9525 * 0.9, width * 635 / box["width"], 8_300_000 / box["height"])   # per CSS px; at most one page tall
        cx, cy = round(box["width"] * emu), round(box["height"] * emu)
        return self.para(
            f'<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
            f'<wp:docPr id="{i + 1}" name="Diagram {i + 1}" descr="{_x(alt)}"/>'
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic>'
            f'<pic:nvPicPr><pic:cNvPr id="{i + 1}" name="figure{i}.png"/><pic:cNvPicPr/></pic:nvPicPr>'
            f'<pic:blipFill><a:blip r:embed="fig{i}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>',
            jc="center", line=240, after=160)


def _mix(a: str, b: str, share: float) -> str:
    return "".join(f"{round(int(a[i:i + 2], 16) * share + int(b[i:i + 2], 16) * (1 - share)):02X}" for i in (0, 2, 4))


def docx(source: str, colours: dict, figures: list, language: str | None = None) -> bytes:
    """`source`: the rendered <main class="export">; `figures`: (png, box) in data-fig order."""
    c = colours | {"mark": _mix(colours["acc"], colours["card"], 0.2), "zebra": _mix(colours["sunk"], colours["card"], 0.55)}
    w = _Word(c, figures)
    body = w.blocks(_Tree(source).root, WIDTH, {})
    ns = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
          'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
          'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    lang = f'<w:lang w:val="{language}"/>' if re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", language or "") else ""

    def fonts(name):
        return f'<w:rFonts w:ascii="{name}" w:hAnsi="{name}" w:cs="{name}" w:eastAsia="{name}"/>'

    def levels(fmt):
        return "".join(
            f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>'
            f'<w:lvlText w:val="{f"%{i + 1}." if fmt == "decimal" else "•" if i == 0 else "◦"}"/><w:lvlJc w:val="left"/>'
            f'<w:rPr>{fonts(SANS)}{"<w:b/>" if fmt == "decimal" else ""}<w:color w:val="{c["acc" if i == 0 else "mute"]}"/></w:rPr></w:lvl>'
            for i in range(9))

    styles = (f'<w:docDefaults><w:rPrDefault><w:rPr>{fonts(SANS)}<w:color w:val="{c["ink"]}"/><w:sz w:val="21"/><w:szCs w:val="21"/>{lang}</w:rPr>'
              '</w:rPrDefault><w:pPrDefault/></w:docDefaults>'
              '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
              '<w:style w:type="table" w:default="1" w:styleId="TableNormal"><w:name w:val="Normal Table"/></w:style>'
              + "".join(f'<w:style w:type="paragraph" w:styleId="Heading{i}"><w:name w:val="heading {i}"/><w:basedOn w:val="Normal"/>'
                        f'<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:outlineLvl w:val="{i - 1}"/></w:pPr>'
                        f'<w:rPr>{fonts(SERIF)}</w:rPr></w:style>' for i in (1, 2, 3)))
    nums = "".join(f'<w:num w:numId="{i + 2}"><w:abstractNumId w:val="1"/><w:lvlOverride w:ilvl="{lv}"><w:startOverride w:val="{start}"/>'
                   "</w:lvlOverride></w:num>" for i, (lv, start) in enumerate(w.lists))
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rels = [f'<Relationship Id="{k}" Type="{rel}/{k}" Target="{k}.xml"/>' for k in ("styles", "numbering", "settings")]
    rels += [f'<Relationship Id="fig{i}" Type="{rel}/image" Target="media/figure{i}.png"/>' for i in range(len(figures))]
    rels += [f'<Relationship Id="link{i}" Type="{rel}/hyperlink" Target="{_x(h)}" TargetMode="External"/>' for i, h in enumerate(w.links, 1)]
    pkg = "http://schemas.openxmlformats.org/package/2006"
    part = "application/vnd.openxmlformats-officedocument.wordprocessingml"
    files = {
        "[Content_Types].xml": f'<Types xmlns="{pkg}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
                               f'<Override PartName="/word/document.xml" ContentType="{part}.document.main+xml"/>'
                               + "".join(f'<Override PartName="/word/{k}.xml" ContentType="{part}.{k}+xml"/>' for k in ("styles", "numbering", "settings"))
                               + "</Types>",
        "_rels/.rels": f'<Relationships xmlns="{pkg}/relationships"><Relationship Id="doc" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/_rels/document.xml.rels": f'<Relationships xmlns="{pkg}/relationships">{"".join(rels)}</Relationships>',
        "word/document.xml": f'<w:document {ns}><w:background w:color="{c["bg"]}"/><w:body>{body}<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                             '<w:pgMar w:top="1020" w:right="1020" w:bottom="1020" w:left="1020" w:header="500" w:footer="500" w:gutter="0"/></w:sectPr></w:body></w:document>',
        "word/styles.xml": f"<w:styles {ns}>{styles}</w:styles>",
        "word/numbering.xml": f'<w:numbering {ns}><w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>{levels("bullet")}</w:abstractNum>'
                              f'<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="hybridMultilevel"/>{levels("decimal")}</w:abstractNum>'
                              f'<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>{nums}</w:numbering>',
        "word/settings.xml": f'<w:settings {ns}><w:displayBackgroundShape/><w:compat><w:compatSetting w:name="compatibilityMode" '
                             'w:uri="http://schemas.microsoft.com/office/word" w:val="15"/></w:compat></w:settings>',
    }
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, xml in files.items():
            z.writestr(name, head + xml)
        for i, (png, _) in enumerate(figures):
            z.writestr(f"word/media/figure{i}.png", png)
    return out.getvalue()
