// Run via WebSiraTest; stdin is the real /app.js source, argv[2] is '1' for the read-only mode.
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const readOnly = process.argv[2] === '1';
const nodes = new Map();

class Element {
  constructor(tag) {
    Object.assign(this, { tag, children: [], handlers: {}, textContent: '', className: '', value: '', type: '', title: '',
      hidden: false, disabled: false, classList: { add() {}, toggle() {} } });
  }
  set id(value) { nodes.set(value, this); }
  get firstChild() { return this.children[0]; }
  append(...children) { children.forEach(child => { child.parent = this; this.children.push(child); }); }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
  replaceWith(node) { node.parent = this.parent; this.parent.children[this.parent.children.indexOf(this)] = node; }
  remove() {}
  setAttribute() {}
  addEventListener(name, handler) { this.handlers[name] = handler; }
  querySelectorAll(tag) { return this.all().filter(node => node.tag === tag); }
  all() { return [this, ...this.children.flatMap(child => child.all())]; }
  get text() { return this.all().map(node => node.textContent).filter(Boolean).join('|'); }
}
const get = id => { if (!nodes.has(id)) { nodes.set(id, new Element(id)); } return nodes.get(id); };

const row = (id, sira, gun, more) => ({ id, baslik: id + ' işi', revizyon: 4, sira, gun, gun_bekleme: true, yeni_temas: false,
  kisi: null, sonraki: null, ...more });
const answers = {
  '/api/gorevler': {
    toplam: 900, kisaltildi: true, acik_sayilari: { toplam: 5, aktif: 1, bekleyen: 3, engellenmis: 1 },
    gorevler: [row('tarihsiz', 'onda', null), row('iade', 'onda', 20, { kisi: '<img src=x>', sonraki: '<b>iade</b>' }),
      row('raf', 'onda', 9, { yeni_temas: true }), row('soz', 'sende', 2, { gun_bekleme: false }), row('diger', null, 1)],
  },
  '/api/durum': { kasa: 'sentetik' }, '/api/doktor': { durum: 'observed_metadata' }, '/api/makbuzlar': { makbuzlar: [], gun: 14 },
};
const sent = [];
const fetch = (url, options) => {
  if (options.method === 'POST') { sent.push([url, JSON.parse(options.body)]); }
  return Promise.resolve({ ok: true, status: 200, json: async () => answers[url] || {} });
};
const window = { location: { hash: '' }, addEventListener() {} };
const document = {
  querySelector: name => ({ content: name.includes('salt') && !readOnly ? '0' : '1' }),
  querySelectorAll: () => [], getElementById: get, createElement: tag => new Element(tag),
  createTextNode: text => Object.assign(new Element('#text'), { textContent: text }),
  addEventListener(name, handler) { this[name] = handler; },
};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), { Node: Element, window, document, fetch, setTimeout });
document.DOMContentLoaded();
const settle = () => new Promise(resolve => setTimeout(resolve, 20));

(async () => {
  await settle();
  const theirs = get('sira-onda').children;
  // New contact first, then the longest wait; a task without a date is last and says so.
  assert.deepEqual(theirs.map(li => li.children[0].textContent), ['raf işi', '<img src=x>', 'tarihsiz işi']);
  assert.match(theirs[0].text, /yeni temas var/);
  assert.match(theirs[1].text, /iade işi · 20 gündür bekliyor\|<b>iade<\/b>/);
  assert.match(theirs[2].text, /tarihsiz/);
  assert.equal(get('sira-sende').children.length, 1);
  assert.match(get('sira-sende').text, /son güncelleme 2 gün önce/);
  assert.equal(get('sira-sende').querySelectorAll('button').length, 0);
  assert.match(get('sira-notu').textContent, /ilk 5 görevden \(toplam 900\)/);
  assert.match(get('kokpit-kartlar').text, /1 aktif · 3 bekliyor · 1 engellenmiş/);

  const buttons = theirs[1].querySelectorAll('button');
  if (readOnly) { assert.equal(buttons.length, 0); return; }
  assert.deepEqual(buttons.map(button => button.textContent), ['Cevap geldi', 'Hala bekliyorum', 'Kapat']);
  answers['/api/gorevler'] = { ...answers['/api/gorevler'], gorevler: [], acik_sayilari: { toplam: 0, aktif: 0, bekleyen: 0, engellenmis: 0 } };
  for (const button of buttons) { button.handlers.click(); }
  await settle();
  assert.deepEqual(sent.map(([url, body]) => [url, body.id, body.revizyon, body.durum]),
    ['active', 'waiting', 'done'].map(status => ['/api/gorev/durum', 'iade', 4, status]));
  assert.match(get('sira-onda').text, /Cevap beklediğin iş yok/);
  assert.match(get('kokpit-kartlar').text, /0 bekliyor/);
})().catch(error => { console.error(error); process.exit(1); });
