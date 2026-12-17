// Drives the real page script like a person against a live approval server: choose "enter dates" on the paid-date
// card, then set both dates one after the other. Prints what the page shows. The test checks what the server saved.
// Usage: node tests/ui_interact_check.js <port> <token>      Writes to the server, so only point it at a test server.
const fs = require("fs");
const [port, token] = process.argv.slice(2);
const js = fs.readFileSync(__dirname + "/../src/approve.html", "utf8").match(/<script>([\s\S]*)<\/script>/)[1];
class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.className = ""; this._t = null; this.attrs = {}; this.on = {}; this.value = ""; }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "value") this.value = v; } addEventListener(k, f) { this.on[k] = f; }
  append(...c) { this.kids.push(...c); } replaceChildren(...c) { this.kids = c; }
  set textContent(v) { this._t = v; this.kids = []; }
  get textContent() { return this._t ?? this.kids.map(k => k.textContent).join(" | "); }
  all(pred, out = []) { if (pred(this)) out.push(this); for (const k of this.kids) if (k instanceof El) k.all(pred, out); return out; }
}
class Txt { constructor(t) { this.nodeType = 3; this.t = String(t); } get textContent() { return this.t; } }
El.prototype.nodeType = 1;
const byId = {};
const document = { createElement: t => new El(t), createTextNode: t => new Txt(t), getElementById: id => (byId[id] ??= new El("div")) };
const location = { href: "", replace(u) { this.href = u; } };
new Function("document", "fetch", "alert", "location", js)(document, (p, o) => fetch(`http://127.0.0.1:${port}` + p, o), () => {}, location);
const wait = ms => new Promise(r => setTimeout(r, ms));
const card = () => byId["main"].all(e => /\bcard\b/.test(e.className)).find(c => c.textContent.includes("Invoices marked paid with no paid date"));
(async () => {
  await wait(800);
  const radio = card().all(e => e.tag === "input" && e.attrs.type === "radio" && e.on.change)[0];   // "enter_dates" is first
  radio.on.change({ target: radio });
  await wait(700);
  const dates = ["2026-08-15", "2026-08-20"];
  for (let i = 0; i < 2; i++) {
    const inp = card().all(e => e.tag === "input" && e.attrs.type === "date")[i];   // re-find: the card is redrawn after each change
    inp.value = dates[i]; inp.on.change({ target: inp });
    await wait(700);
  }
  console.log(JSON.stringify({ dateInputs: card().all(e => e.tag === "input" && e.attrs.type === "date").length, footer: byId["foot"].textContent }));
})();
