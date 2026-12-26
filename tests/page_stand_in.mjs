/* A stand-in for the browser, just enough to run the dashboard's own scripts in node (tests/test_page.py). Every
   element is a plain object kept by its selector; what the page posts is kept in `posted`, each request is answered
   from `answers` (an object, or a function giving one), and the toasts it raises are kept in `toasts`. */
const elements = new Map();
class Element {
  constructor(selector) {
    Object.assign(this, { selector, innerHTML: "", textContent: "", value: "", checked: false, disabled: false,
      dataset: {}, style: {}, title: "", children: [], isConnected: false });
    const names = new Set();
    this.classList = { add: c => names.add(c), remove: c => names.delete(c), contains: c => names.has(c),
      toggle: (c, on) => { (on ?? !names.has(c)) ? names.add(c) : names.delete(c); } };
  }
  querySelector(s) { return el(`${this.selector} ${s}`); }
  querySelectorAll() { return []; }
  closest() { return null; }
  addEventListener() {} appendChild() {} insertBefore() {} prepend() {} remove() {} replaceWith() {} focus() {}
}

export const el = s => { if (!elements.has(s)) elements.set(s, new Element(s)); return elements.get(s); };
export const posted = [], toasts = [], answers = { "/api/trades?status=OPEN": { trades: [] } };
export const settle = () => new Promise(done => setTimeout(done, 20));       // the requests in flight are answered

globalThis.document = { querySelector: el, querySelectorAll: () => [], createElement: t => new Element(t),
  addEventListener() {}, documentElement: new Element("html"), body: new Element("body"), hidden: false };
globalThis.window = { addEventListener() {} };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.CSS = { escape: s => s };
globalThis.location = { protocol: "http:", host: "127.0.0.1" };
globalThis.fetch = async (url, options = {}) => {
  if (options.method === "POST") posted.push([url, JSON.parse(options.body)]);
  const answer = answers[url] ?? { ok: true }, body = await (typeof answer === "function" ? answer() : answer);
  return { ok: body.ok !== false, status: body.ok === false ? 400 : 200, json: async () => structuredClone(body) };
};
el("#toasts").appendChild = d => toasts.push(d.textContent);
