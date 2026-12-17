// Drives the real release page like a person: tick the box, type a name, check the button, press it.
// Usage: node tests/ui_release_check.js <port> <name>     Writes to the server, so only point it at a test server.
const fs = require("fs");
const [port, who] = process.argv.slice(2);
const js = fs.readFileSync(__dirname + "/../src/release.html", "utf8").match(/<script>([\s\S]*)<\/script>/)[1];
class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.className = ""; this._t = null; this.attrs = {}; this.on = {}; this.value = ""; }
  setAttribute(k, v) { this.attrs[k] = v; } removeAttribute(k) { delete this.attrs[k]; } addEventListener(k, f) { this.on[k] = f; }
  _chk(c) { for (const k of c) if (Array.isArray(k)) throw new Error("array passed to a DOM call"); }
  append(...c) { this._chk(c); this.kids.push(...c); } replaceChildren(...c) { this._chk(c); this.kids = c; }
  set textContent(v) { this._t = v; this.kids = []; } get textContent() { return this._t ?? this.kids.map(k => k.textContent).join(" | "); }
  all(pred, out = []) { if (pred(this)) out.push(this); for (const k of this.kids) if (k instanceof El) k.all(pred, out); return out; }
}
class Txt { constructor(t) { this.nodeType = 3; this.t = String(t); } get textContent() { return this.t; } }
El.prototype.nodeType = 1;
const byId = {};
const document = { createElement: t => new El(t), createTextNode: t => new Txt(t), getElementById: id => (byId["main"] && byId["main"].all(e => e.attrs.id === id)[0]) || (byId[id] ??= new El("div")) };
const errors = [];
process.on("unhandledRejection", e => errors.push(String(e)));
const location = { href: "", replace(u) { this.href = u; } };
new Function("document", "fetch", "alert", "location", js)(document, (p, o) => fetch(`http://127.0.0.1:${port}` + p, o), m => errors.push("alert " + m), location);
const wait = ms => new Promise(r => setTimeout(r, ms));
const find = (pred) => byId["main"].all(pred)[0];
(async () => {
  await wait(1200);
  const out = { errors, text: byId["main"].textContent };
  const btn = () => find(e => e.tag === "button");
  out.disabledAtStart = "disabled" in btn().attrs;
  const box = find(e => e.tag === "input" && e.attrs.type === "checkbox"); box.on.change({ target: { checked: true } });
  out.disabledWithoutName = "disabled" in btn().attrs;
  const name = find(e => e.tag === "input" && e.attrs.type === "text"); name.on.input({ target: { value: who } });
  out.disabledWithNameAndBox = "disabled" in btn().attrs;
  if (!out.disabledWithNameAndBox) { btn().on.click(); await wait(1200); out.redirect = location.href; }
  console.log(JSON.stringify(out));
})();
