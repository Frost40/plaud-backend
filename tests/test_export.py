import zipfile
from io import BytesIO
from urllib.parse import unquote
from xml.dom import minidom

from fastapi.testclient import TestClient

from app import export, jobs, pipeline, server, vault

COLOURS = dict.fromkeys(["bg", "card", "sunk", "line", "ink", "mute", "acc", "acc-soft"], "AABBCC")


def test_docx_is_well_formed_and_keeps_structure():
    html = """<main class="export"><h1>T &amp; \x0b x</h1><div class="meta">d</div><div class="prose">
      <section class="sec"><h3>One</h3><ol start="3"><li>a<ul><li><p>loose</p></li></ul></li></ol>
      <ul><li class="task done"><input checked>do <em>Ann</em> <span class="ts-chip">00:20</span></li></ul>
      <div class="tablewrap"><table><tr><th data-w="10">A</th><th data-w="30">B</th></tr><tr><td>1</td><td style="text-align:right">2</td></tr></table></div>
      <blockquote class="callout" data-c="112233" data-bg="445566"><p><span class="callout-title">Note</span>b</p></blockquote>
      <figure data-fig="0"></figure><p>so <span class="math" data-md="$a^2$"><math><mi>zz</mi></math></span></p><div class="math big" data-md="$$
b &lt; 1
$$"><math><mi>zz</mi></math></div><pre>x &lt; 1\n  y</pre><a href="https://e.com/?a=1&amp;b=2">l</a><a href="javascript:x">bad</a></section></div></main>"""
    z = zipfile.ZipFile(BytesIO(export.docx(html, COLOURS, [(b"png", {"width": 100, "height": 50})], "it")))
    for name in z.namelist():
        if name.endswith((".xml", ".rels")):
            minidom.parseString(z.read(name))
    doc, rels = z.read("word/document.xml").decode(), z.read("word/_rels/document.xml.rels").decode()
    for part in ("T &amp;  x", "☑", "loose", "x &lt; 1", 'w:fill="445566"', 'r:embed="fig0"', "$a^2$", "$$ b &lt; 1 $$", '<w:jc w:val="right"/>'):
        assert part in doc, part
    assert "zz" not in doc   # a formula is its source, once
    assert 'startOverride w:val="3"' in z.read("word/numbering.xml").decode()
    assert "https://e.com/?a=1&amp;b=2" in rels and "javascript" not in rels
    assert z.read("word/media/figure0.png") == b"png"


def test_download_route(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "BASE", tmp_path / "Plaud")
    monkeypatch.setattr(server, "VAULT", tmp_path)
    monkeypatch.setattr(jobs, "DATA", tmp_path / "state")
    vault.seed()
    rec = vault.new_recording({"id": "of_" + "a" * 32, "title": "Riunione … l'à", "date": "2026-11-17", "duration": "1m"})
    monkeypatch.setattr(pipeline.llm, "run", lambda *a: "## Core theme ## Tasks ## Ideas\nFresh")
    url = f"/api/notes/{rec['id']}/{pipeline.generate(rec['id'], 'Voice memo', 'claude', lambda _: None)}.md/download"
    monkeypatch.setattr(export, "build", lambda r, f, fmt: f"{r['id']}{fmt}".encode())
    with TestClient(server.app) as client:
        md = client.get(url + "?format=md")
        assert md.text.startswith("# Riunione … l'à\n\n*2026-11-17 · 1m · Voice memo*\n") and "From [[" not in md.text and "Fresh" in md.text
        assert unquote(md.headers["content-disposition"]).endswith("Riunione … l'à - Voice memo.md")
        assert client.get(url).content == (rec["id"] + "pdf").encode()
        assert client.get(url + "?format=exe").status_code == 400
        assert client.get(f"/api/notes/{rec['id']}/recording.json/download").status_code == 400

        def broken(*a):
            raise RuntimeError("no browser\nstack")
        monkeypatch.setattr(export, "build", broken)
        res = client.get(url)
        assert res.status_code == 500 and res.json()["detail"].endswith("no browser")
