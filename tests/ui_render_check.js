// Runs the real script from src/approve.html against a live approval server using a strict DOM shim.
// Strict = passing an array to append/replaceChildren throws, as a browser would render it as text.
// Usage: node tests/ui_render_check.js <port>      Prints one JSON object. GET requests only.
const fs = require("fs");
const port = process.argv[2];
const js = fs.readFileSync(__dirname + "/../src/approve.html", "utf8").match(/<script>([\s\S]*)<\/script>/)[1];

class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.className = ""; this._t = null; }
  setAttribute(k, v) { (this.attrs ??= {})[k] = v; } addEventListener() {}
  _chk(c) { for (const k of c) if (Array.isArray(k)) throw new Error("array passed to a DOM call"); }
  append(...c) { this._chk(c); this.kids.push(...c); }
  replaceChildren(...c) { this._chk(c); this.kids = c; }
  set textContent(v) { this._t = v; this.kids = []; }
  get textContent() { return this._t ?? this.kids.map(k => k.textContent).join(" | "); }
  all(pred, out = []) { if (pred(this)) out.push(this); for (const k of this.kids) if (k instanceof El) k.all(pred, out); return out; }
}
class Txt { constructor(t) { this.nodeType = 3; this.t = String(t); } get textContent() { return this.t; } }
El.prototype.nodeType = 1;
const byId = {};
const document = { createElement: t => new El(t), createTextNode: t => new Txt(t), getElementById: id => (byId[id] ??= new El("div")) };
const errors = [];
process.on("unhandledRejection", e => errors.push(String(e)));
const location = { href: "", replace(u) { this.href = u; } };
new Function("document", "fetch", "alert", "location", js)(document, (p, o) => fetch(`http://127.0.0.1:${port}` + p, o), m => errors.push("alert " + m), location);
setTimeout(() => {
  const cards = byId["main"].all(e => /\bcard\b/.test(e.className));
  const find = s => cards.find(c => c.textContent.includes(s));
  const dso = find("Invoices marked paid with no paid date"), dup = find("Possible duplicate GL posting");
  const dsoLabels = dso.all(e => e.tag === "label").map(l => l.textContent);
  console.log(JSON.stringify({
    errors, cards: cards.length, alertCards: cards.filter(c => /\balert\b/.test(c.className) && c.textContent.includes("aimed at an AI")).length, red: cards.filter(c => /blank/.test(c.className)).length,
    sub: byId["sub"].textContent, footer: byId["foot"].textContent,
    dsoNoLeaning: dso.textContent.includes("No clear leaning"), dsoOptions: dsoLabels.length,
    dsoPreferredFirst: /preferred/.test(dsoLabels[0] || ""),
    dsoDateInputsHiddenUntilChosen: dso.all(e => e.tag === "input" && e.attrs.type === "date").length === 0,
    dupShowsRawEntries: dup.all(e => e.tag === "tr").length >= 3, dupKeepDropRadios: dup.all(e => e.tag === "label").length === 4,
    numericHeadersRightAligned: byId["main"].all(e => e.tag === "th" && e.className === "num").length > 0,
  }));
}, 1500);
