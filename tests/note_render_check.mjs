// Note renderer self-check: node tests/note_render_check.mjs
// Runs the dashboard's real renderer code (between the "// Notes:" and "// Mermaid loads" markers) against the vendored libs.
import { readFileSync, readdirSync } from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const app = new URL("../app/", import.meta.url);
const html = readFileSync(new URL("dashboard.html", app), "utf8");
const code = html.slice(html.indexOf("// Notes: CommonMark"), html.indexOf("// Mermaid loads only"));
assert.ok(code.length > 500, "renderer markers not found in dashboard.html");
const ctx = vm.createContext({});
ctx.window = ctx;
for (const f of ["markdown-it.min.js", "markdown-it-mark.min.js", "katex.min.js"]) vm.runInContext(readFileSync(new URL("vendor/" + f, app), "utf8"), ctx);
vm.runInContext(`const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
  const S = { local:true };
  const obs = (p) => "obsidian://open?file=" + encodeURIComponent(p);` + code + html.slice(html.indexOf("const BLOCKS = new Set"), html.indexOf("// ---- the open editor ----")) + "; Object.assign(globalThis, { md, S, toMd, blockMd, topBlocks, sectionKind });", ctx);
const md = ctx.md;

const out = md(`From [[Rec|alias]] ![[a.ogg]]

## One
- [ ] todo — *Ann*
- [x] done at \`12:05\`
  - nested

> [!important] ⭐ 45:13 Highlight
> body

> [!note]
> untitled

| a | b |
|---|---|
| 1 | $31,000 and $5 |

---
## Two
<script>alert(1)</script> [x](javascript:alert(1)) ==hi==

\`\`\`mermaid
mindmap
  root((Topic (big)))
    Branch A
      Leaf
    Branch B
\`\`\`
`);
const has = (s) => assert.ok(out.includes(s), "missing: " + s + "\n---\n" + out);
has(`<a class="wiki" data-md="[[Rec|alias]]" contenteditable="false" href="obsidian://open?file=Rec">alias</a>`);
has(`<span class="embed" data-md="![[a.ogg]]" contenteditable="false">a.ogg</span>`);
has(`<section class="sec"><h3 data-l="##">One</h3>`);                     // ## -> h3, wrapped in a card
has(`</section><section class="sec"><h3 data-l="##">Two</h3>`);           // the --- before a section is dropped
assert.ok(!out.includes("<hr>"), "hr between sections should be dropped");
has(`<li class="task"><input type="checkbox" aria-label="To do">todo`);
has(`<li class="task done"><input type="checkbox" checked aria-label="Done">done at <button type="button" class="ts-chip" contenteditable="false" data-md="\`12:05\`" data-seek="725"`);
has(`<blockquote class="callout c-important">\n<p><span class="callout-title" data-c="[!important]">⭐ <button type="button" class="ts-chip" contenteditable="false" data-md="45:13" data-seek="2713"`);
has(`<span class="callout-title" data-c="[!note]">Note</span>untitled`);
has(`<div class="tablewrap"><table>`);
has(`$31,000 and $5`);                                          // no math mode eating currency
has(`&lt;script&gt;`);                                          // raw HTML stays text
assert.ok(!out.includes(`href="javascript`), "javascript: link must not render");
has(`<mark>hi</mark>`);
has(`<figure class="mm"`);
assert.ok(md("## Decisions\n- **Firm**: x").includes(`<section class="sec k-decisions boxed"><h3 data-l="##">Decisions</h3>\n<ul>\n<li><strong class="st firm">`));
const cards = md("## Decisions\nx\n## Action items\n- [ ] a\n## Decisions from last time\ny\n## Next steps\nz\n## Risks\nr");   // one card per kind, the first; no other kind gets one
assert.ok(cards.split(" boxed").length === 3 && cards.includes(`k-decisions"><h3 data-l="##">Decisions from`) && cards.includes(`k-actions"><h3 data-l="##">Next steps`), cards);
assert.ok(md("## Commitments\nShe will write.\n## Next steps\n- [ ] a").includes(`k-actions boxed"><h3 data-l="##">Next steps`));   // the checklist gets the card
const topics = md("## Discussion\n### 7. First (02:23)\ntext\n### Second\ntext\n## Next");
assert.ok(topics.includes(`<section class="topic"><h4 data-l="###" data-n="7"><span class="hid">7. </span>First<span class="when">`) && topics.includes(`</section><section class="topic"><h4 data-l="###" data-n="2">Second`) && topics.split("<section").length === topics.split("</section").length, topics);
const themes = "- Tema: A\n  - x\n- Tema: B\n  - y\n";
assert.equal(md("## Note\n" + themes).split(`<li class="topic"`).length, 3);                      // Plaud's labelled bullets become topics ...
assert.ok(!md("## Note\n### One\n" + themes + "### Two\nx\n## Next").includes(`<li class="topic"`));   // ... but never topics inside topics
const points = md("## Note\n- Point\n  - a\n- Other\n  - b\n- Plain");   // a main point with details stays a bullet, marked as the lead of its list
assert.ok(points.split(`<li class="lead">`).length === 3 && !points.includes("topic"), points);
const ruled = md("## Riassunto\nA whole paragraph.\n---\n## Next\nx");   // Plaud writes --- right under a paragraph: still a paragraph, not a bold heading
assert.ok(ruled.includes("<p>A whole paragraph.</p>") && ruled.split("<h3").length === 3 && !ruled.includes("<hr"), ruled);
ctx.S.local = false; assert.ok(!md("[[Rec]]").includes("obsidian:")); ctx.S.local = true;   // other devices get no Obsidian links
has(`<span class="mm-l">Topic (big)</span>`);
has(`<span class="mm-l">Leaf</span>`);
const titled = md("# Title\n\nintro\n\n## A\ntext\n\n## B\ntext");    // a lone # title stays outside; ## sections become cards
assert.ok(titled.startsWith('<h2 data-l="#">Title</h2>') && titled.split(`<section class="sec">`).length === 3, titled);
assert.ok(md("```mermaid\nflowchart LR\n A-->B\n```").includes(`<figure class="mmd" contenteditable="false" data-src=`), "non-mindmap goes to Mermaid");

// Shipped blueprints: only "Decisions" and "Action items" get a card, one of each at most, and the action items close the note
const bpDir = new URL("blueprints/", app);
for (const f of readdirSync(bpDir).filter(f => /^[^_].*\.md$/.test(f))) {
  const heads = [...readFileSync(new URL(encodeURIComponent(f), bpDir), "utf8").replace(/\r/g, "").matchAll(/^## (.+)$/gm)].map(m => m[1]);
  assert.equal(new Set(heads).size, heads.length, `${f}: a section is there twice`);
  for (const [kind, name] of [["decisions", "Decisions"], ["actions", "Action items"]]) {
    const same = heads.filter(h => ctx.sectionKind(h) === kind);
    assert.ok(same.length < 2 && same.every(h => h === name), `${f}: ${kind} sections are ${same.join(", ")}`);
  }
  assert.ok(!heads.includes("Action items") || heads.at(-1) === "Action items", `${f}: action items come last`);
}
const groups = ctx.md("## Summary\nx\n## Action items\n### Frutta\n- [ ] mele\n### Casa\n- [ ] sapone");   // groups of ticks are not numbered topics
assert.ok(groups.split(`<section class="topic">`).length === 3 && !groups.includes("data-n"), groups);
const times = ctx.md("a `[48:28]` b `1:02:03` c (03:04) `[x]`");   // every way older notes write a time looks the same
assert.ok(times.split("ts-chip").length === 4 && times.includes("data-md=\"`[48:28]`\" data-seek=\"2908\"") && times.includes("<code>[x]</code>"), times);

// Editing: every block, written back from the page as Markdown, must read the same. Pass a folder to check real notes too.
class Text { constructor(d) { this.nodeType = 3; this.data = d; this.textContent = d; } }
class El {
  constructor(tag, at) { Object.assign(this, { nodeType:1, tagName:tag.toUpperCase(), at, childNodes:[], dataset:{} });
    for (const k in at) if (k.startsWith("data-")) this.dataset[k.slice(5)] = at[k]; this.className = at.class || ""; this.classList = { contains:(c) => this.className.split(" ").includes(c) }; }
  getAttribute(k) { return this.at[k] ?? null; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(""); }
  querySelectorAll(t) { const w = t.toUpperCase().split(", "); return this.children.flatMap(c => [...(w.includes(c.tagName) ? [c] : []), ...c.querySelectorAll(t)]); }
  querySelector(t) { return this.querySelectorAll(t)[0] || null; }
}
const un = (t) => t.replace(/&(lt|gt|quot|#39|amp);/g, (_, e) => ({ lt:"<", gt:">", quot:'"', "#39":"'", amp:"&" })[e]);
const parse = (src) => {
  const root = new El("div", {}), st = [root];
  for (const [, close, tag, at, text] of src.matchAll(/<(\/?)([a-z]\w*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*>|([^<]+)/g)) {
    if (text !== undefined) st.at(-1).childNodes.push(new Text(un(text)));
    else if (close) st.pop();
    else { const e = new El(tag, Object.fromEntries([...at.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map(m => [m[1], un(m[2] ?? "")]))); st.at(-1).childNodes.push(e); if (!["br", "hr", "input", "img"].includes(tag)) st.push(e); }
  }
  return root;
};
const shape = (h) => h.replace(/\s+/g, " ").replace(/> | </g, m => m.trim());
let blocks = 0; const bad = [];
const roundTrip = (text) => { const env = {}, els = ctx.topBlocks(parse(md(text, env))); assert.equal(els.length, env.spans.length, "every drawn block has source lines");
  for (const el of els) { blocks++; const t = ctx.toMd(el, (x) => parse(md(x))), a = shape(md(t)), again = shape(md(ctx.toMd(ctx.topBlocks(parse(md(t)))[0] || el, (x) => parse(md(x)))));
    if (a !== again || parse(a).textContent.replace(/\s/g, "") !== el.textContent.replace(/\s/g, "")) bad.push([t, el.textContent.slice(0, 200)]); } };
roundTrip("## T\n### 1. One (02:23)\n**Start: 02:23**\n- Theme\n  - a\n### 2. Two (3:00–3:10)\nx");
roundTrip("## A\n- [ ] one *Ann* `1:02`\n- [x] two\n  - deep **b**\n\n1. x\n2. y\n\n| a | b |\n|---|---:|\n| 1 \\| 2 | **c** |\n\n---\n## B\n> [!tip]- T\n> body\n\ntext \\*not em\\* 1\\. [l](https://e.com/a_b) ==m==\nline two\n\n```js\nx\n```\n");
// Formulas: drawn, and written back exactly as they were; money and code stay text
const forms = "## F\nEnergy $E = mc^2$, a 2$\\times$ gain, the $n$th term, $x$ and $$y_1$$ here, **bold**.\n$$\n\\frac{a}{b} < \\text{5 \\$}\n$$\nafter\n\n- item $\\alpha, \\beta$\n  $$c$$\n\n> quote $q$\n\n| a | b |\n|---|---|\n| $\\|z\\|$ | $w^2$ costs $5 |\n\n$\\oops{$ stays\n";
assert.equal(md(forms).split("<math").length, 12, md(forms));
assert.ok(md(forms).includes(`<div class="math big" data-md="$$\n\\frac{a}{b} &lt; \\text{5 \\$}\n$$" contenteditable="false"><math`) && !md(forms).includes("<annotation"));
roundTrip(forms);
for (const el of ctx.topBlocks(parse(md(forms)))) for (const strict of [false, true]) for (const f of [el, ...el.querySelectorAll("span, div")]) if (f.dataset.md) assert.ok(ctx.blockMd(el, { strict }).replace(/\n\s+/g, "\n").replace(/\\\|/g, "|").includes(f.dataset.md), f.dataset.md);
assert.ok(md("bad $\\frac{a$ x").includes(`class="math bad" data-md="$\\frac{a$"`));
for (const money of ["$5 and $10", "5$, then 10$", "$5 to 6$ each", "US$5, or A$7", "$31,000-$40,000", "from $5k to 6k$.", "$HOME/$USER", "$ 5 $", "`$x$`", "```\n$x$\n$$y$$\n```", "\\$x\\$", "$$", "$$\nnever closed\n\ntext"]) { assert.ok(!md(money).includes("<math"), money); roundTrip(money); }
const cash = new El("p", {}); cash.childNodes.push(new Text("typed $x$ stays"));
assert.equal(ctx.toMd(cash, (x) => parse(md(x))), "typed \\$x\\$ stays");
const typed = new El("p", {}); typed.childNodes.push(new Text("1. a *b* [x](y) # c"));
assert.equal(parse(md(ctx.toMd(typed, (x) => parse(md(x))))).textContent.trim(), "1. a *b* [x](y) # c");   // what is typed is what is saved
if (process.argv[2]) for (const f of readdirSync(process.argv[2], { recursive:true })) if (/\(\w+\)( \d+)?\.md$/.test(f)) roundTrip(readFileSync(process.argv[2] + "/" + f, "utf8").replace(/\r/g, "").replace(/^---\n[^]*?\n---\n/, "").replace(/^From .*\n/, ""));
assert.deepEqual(bad.slice(0, 2), [], `${bad.length} of ${blocks} blocks changed`);
console.log(`note renderer: ok, ${blocks} blocks round-trip`);
