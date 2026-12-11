#!/usr/bin/env python3
"""
Manejar la página web sin manos: números sobre los elementos, clic, escribir en
campos, enviar formularios, recorrer campos, mostrar el texto de la página por
apartados y alto contraste.

Etiquetas del asistente (también se entienden dichas tal cual):

  <page>numbers</page> / <page>hide</page>   pone o quita un número en cada enlace, botón y campo
  <page>click 12</page>                      pulsa el elemento 12 (un campo: lo enfoca)
  <page>click Comprar</page>                 pulsa el elemento cuyo texto coincide
  <page>type 3: Juan</page>                  escribe en el campo 3 ("type : texto" = campo activo)
  <page>form</page>                          todos los campos del formulario (para el LLM)
  <page>fill 1=Ana | 2=Madrid</page>         rellena varios campos de una vez (texto, listas, casillas)
  <page>clear 3</page>, <page>submit</page>, <page>select 4: Madrid</page>
  <page>next field</page> / <page>previous field</page>
  <page>list</page>                          elementos numerados (texto para el LLM)
  <page>read</page>, <page>read headings</page>, <page>read section 3</page>   texto en el chat
  <page>search zapatillas nike</page>        busca con el buscador de la propia web
  <page>where</page>                         título y sitio de la página actual
  <page>contrast on|off</page>               página en alto contraste

El JavaScript se ejecuta en el mundo aislado de la aplicación: la página no ve
ni puede alterar estas funciones. Las contraseñas nunca se dictan ni se leen
(para eso está <browser>login</browser>).
"""
from __future__ import annotations

import json
import logging
import re
from typing import List


from PySide6.QtCore import QTimer

from i18n import tr

logger = logging.getLogger(__name__)

try:
    from PySide6.QtWebEngineCore import QWebEngineScript
    APP_WORLD = int(QWebEngineScript.ScriptWorldId.ApplicationWorld)
except Exception:   # pragma: no cover
    APP_WORLD = 1

MAX_HINTS = 200
CHUNK_CHARS = 380          # tamaño de los trozos en que se parte el texto de la página
SEARCH_OPEN_MS = 900       # tras pulsar la lupa, lo que tarda en aparecer el buscador
SEARCH_OPEN_TRIES = 4      # reintentos mientras aparece (la lupa puede abrir otra página)
SHOW_CHARS = 2500          # máximo de texto de la página que se escribe de una vez en el chat

# ── JavaScript ────────────────────────────────────────────────────────────────

HINTS_JS = r"""
(function () {
  if (window.__katphiHints) return;
  const SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,' +
    '[role=button],[role=link],[role=checkbox],[role=radio],[role=switch],[role=menuitem],' +
    '[role=tab],[role=option],[role=combobox],[role=textbox],[role=searchbox],' +
    '[contenteditable=""],[contenteditable=true],[onclick],[tabindex]:not([tabindex="-1"])';
  const MAX = __MAX__;
  const K = window.__katphiHints = {items: [], box: null, styleEl: null};

  function norm(s) {
    return (s || '').toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '')
      .replace(/\s+/g, ' ').trim();
  }
  function shown(el) {
    const s = getComputedStyle(el);
    if (s.visibility === 'hidden' || s.display === 'none' || parseFloat(s.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 2 && r.height >= 2;
  }
  function inView(el) {
    const r = el.getBoundingClientRect();
    return r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
  }
  function kind(el) {
    const tag = el.tagName.toLowerCase(), role = (el.getAttribute('role') || '').toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'select' || role === 'combobox' && tag !== 'input') return 'select';
    if (tag === 'textarea' || el.isContentEditable || role === 'textbox' || role === 'searchbox') return 'field';
    if (tag === 'input') {
      if (type === 'checkbox' || type === 'radio') return type;
      if (['submit', 'button', 'reset', 'image'].includes(type)) return 'button';
      if (type === 'password') return 'password';
      return 'field';
    }
    if (role === 'checkbox' || role === 'switch') return 'checkbox';
    if (role === 'radio') return 'radio';
    if (tag === 'a' || role === 'link') return 'link';
    return 'button';
  }
  function labelOf(el) {
    let t = el.getAttribute('aria-label') || '';
    if (!t && el.labels && el.labels.length) {
      const lab = el.labels[0];
      if (lab.contains(el)) {   // <label>País <select>…</select></label>: sin el texto de las opciones
        const c = lab.cloneNode(true);
        c.querySelectorAll('select,textarea,option,input').forEach(x => x.remove());
        t = c.textContent;
      } else t = lab.innerText;
    }
    if (!t && el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) t = l.innerText;
    }
    const k = kind(el);
    if (!t && (k === 'field' || k === 'password' || k === 'select'))
      t = el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '';
    if (!t && k === 'select' && el.options && el.selectedIndex >= 0) t = el.options[el.selectedIndex].text;
    if (!t) t = el.innerText || el.value || el.getAttribute('title') || '';
    if (!t) { const img = el.querySelector && el.querySelector('img[alt]'); if (img) t = img.alt; }
    return (t || '').replace(/\s+/g, ' ').replace(/\s*[*:]+\s*$/, '').trim().slice(0, 90);
  }
  function describe(el, i) {
    const k = kind(el);
    const d = {n: i + 1, kind: k, text: labelOf(el)};
    if (k === 'field' && !el.isContentEditable) d.value = (el.value || '').slice(0, 60);
    if (k === 'checkbox' || k === 'radio') d.checked = !!(el.checked || el.getAttribute('aria-checked') === 'true');
    if (k === 'select' && el.options && el.selectedIndex >= 0) d.value = el.options[el.selectedIndex].text;
    return d;
  }
  function candidates(onlyView) {
    const out = [], seen = new Set();
    for (const el of document.querySelectorAll(SEL)) {
      if (el.disabled || !shown(el) || (onlyView && !inView(el))) continue;
      // Un elemento dentro de un enlace o botón ya numerado no se numera otra vez
      const owner = el.parentElement && el.parentElement.closest('a[href],button,[role=button],[role=link]');
      if (owner && seen.has(owner)) continue;
      seen.add(el);
      out.push(el);
      if (out.length >= MAX) break;
    }
    return out;
  }
  function place() {
    if (!K.box) return;
    K.items.forEach((el, i) => {
      const b = K.box.children[i];
      if (!b) return;
      if (!el.isConnected || !inView(el)) { b.style.display = 'none'; return; }
      const r = el.getBoundingClientRect();
      b.style.display = 'block';
      b.style.left = Math.max(0, r.left - 4) + 'px';
      b.style.top = Math.max(0, r.top - 4) + 'px';
    });
  }
  let raf = 0;
  function onMove() { if (!raf) raf = requestAnimationFrame(() => { raf = 0; place(); }); }
  K.hide = function () {
    if (K.box) K.box.remove();
    K.box = null; K.items = [];
    removeEventListener('scroll', onMove, true); removeEventListener('resize', onMove);
    return true;
  };
  K.showList = function (els) {
    K.hide();
    K.items = els;
    const box = K.box = document.createElement('div');
    box.setAttribute('aria-hidden', 'true');
    box.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
    els.forEach((el, i) => {
      const b = document.createElement('div');
      b.textContent = String(i + 1);
      b.style.cssText = 'position:fixed;display:none;font:bold 13px/1 Arial,sans-serif;color:#000;' +
        'background:#ffeb3b;border:2px solid #000;border-radius:4px;padding:2px 4px;' +
        'box-shadow:0 1px 3px rgba(0,0,0,.5);';
      box.appendChild(b);
    });
    (document.body || document.documentElement).appendChild(box);
    addEventListener('scroll', onMove, true); addEventListener('resize', onMove);
    place();
    return JSON.stringify(els.map(describe));
  };
  K.show = function () { return K.showList(candidates(true)); };
  K.list = function () { return JSON.stringify(K.items.map(describe)); };
  K.active = function () { return !!K.box; };
  function item(n) {
    const el = n ? K.items[n - 1] : document.activeElement;
    return el && el.isConnected ? el : null;
  }
  function focusEl(el) {
    el.scrollIntoView({block: 'center', inline: 'nearest'});
    try { el.focus({preventScroll: true}); } catch (e) { el.focus(); }
  }
  K.click = function (n) {
    const el = item(n);
    if (!el) return JSON.stringify({error: 'gone'});
    const d = describe(el, n - 1), k = d.kind;
    if (k === 'field' || k === 'password' || k === 'select') { focusEl(el); d.focused = true; }
    else { focusEl(el); el.click(); }
    if (k === 'link' || k === 'button') K.hide();
    else place();
    return JSON.stringify(d);
  };
  K.find = function (q) {
    q = norm(q);
    if (!q) return JSON.stringify([]);
    const all = candidates(false);
    const exact = [], partial = [];
    for (const el of all) {
      const t = norm(labelOf(el));
      if (!t) continue;
      if (t === q) exact.push(el); else if (t.includes(q)) partial.push(el);
    }
    let found = exact.length ? exact : partial;
    found.sort((a, b) => (inView(b) ? 1 : 0) - (inView(a) ? 1 : 0));
    found = found.slice(0, 9);
    if (found.length === 1) { K.items = found; return JSON.stringify([describe(found[0], 0)]); }
    if (found.length > 1) return K.showList(found);
    return JSON.stringify([]);
  };
  function setValue(el, text) {
    // El setter nativo del prototipo (también en iframes): React y compañía lo detectan
    let p = Object.getPrototypeOf(el), d = null;
    while (p && !(d = Object.getOwnPropertyDescriptor(p, 'value'))) p = Object.getPrototypeOf(p);
    if (d && d.set) d.set.call(el, text); else el.value = text;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    el.dispatchEvent(new Event('blur', {bubbles: true}));
  }
  K.type = function (n, text, append) {
    const el = item(n);
    if (!el) return JSON.stringify({error: n ? 'gone' : 'nofocus'});
    const k = kind(el);
    if (k === 'password') return JSON.stringify({error: 'password'});
    if (k !== 'field') return JSON.stringify({error: 'notfield', kind: k});
    focusEl(el);
    if (el.isContentEditable) {
      if (!append) { document.execCommand('selectAll', false, null); }
      document.execCommand('insertText', false, text);
    } else {
      setValue(el, append && el.value ? el.value + ' ' + text : text);
    }
    return JSON.stringify({ok: true, text: labelOf(el)});
  };
  K.clear = function (n) {
    const el = item(n);
    if (!el) return JSON.stringify({error: 'gone'});
    if (kind(el) !== 'field') return JSON.stringify({error: 'notfield'});
    focusEl(el);
    if (el.isContentEditable) { document.execCommand('selectAll', false, null); document.execCommand('delete'); }
    else setValue(el, '');
    return JSON.stringify({ok: true, text: labelOf(el)});
  };
  K.select = function (n, option) {
    const el = item(n);
    if (!el || el.tagName !== 'SELECT') return JSON.stringify({error: 'notselect'});
    const q = norm(option);
    const opts = Array.from(el.options);
    const hit = opts.find(o => norm(o.text) === q) || opts.find(o => norm(o.text).includes(q));
    if (!hit) return JSON.stringify({error: 'nooption', options: opts.slice(0, 15).map(o => o.text.trim())});
    el.value = hit.value;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return JSON.stringify({ok: true, text: labelOf(el), value: hit.text.trim()});
  };
  K.submit = function (n) {
    const el = item(n) || document.activeElement;
    const form = el && (el.form || (el.closest && el.closest('form')));
    if (form) {
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
      K.hide();
      return JSON.stringify({ok: true, how: 'form'});
    }
    if (el && el !== document.body) {
      for (const type of ['keydown', 'keypress', 'keyup'])
        el.dispatchEvent(new KeyboardEvent(type, {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}));
      return JSON.stringify({ok: true, how: 'enter'});
    }
    return JSON.stringify({error: 'noform'});
  };
  // Buscador propio del sitio (Amazon, tiendas, periódicos...): escribe y envía la búsqueda
  const SEARCH_WORDS = /search|busca|buscar|recherche|suche|cerca|pesquisa|zoek|keyword|query|consulta/i;
  const SEARCH_NAMES = /^(q|k|s|p|w|kw|qs|query|search|searchterm|search_query|search-query|keyword|keywords|field-keywords|_nkw|text|term|termo|ntt|buscar|busqueda|search\[query\])$/i;
  function searchScore(el) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || 'text').toLowerCase();
    if (tag === 'input' && !['text', 'search', ''].includes(type)) return 0;
    if (tag !== 'input' && !/searchbox|combobox|textbox/.test(el.getAttribute('role') || '')) return 0;
    if (el.disabled || el.readOnly) return 0;
    // Los avisos de cookies traen sus propios buscadores («Buscar proveedores»)
    if (el.closest('#onetrust-consent-sdk, #onetrust-pc-sdk, [id*=cookie i], [class*=cookie i], ' +
                   '[id*=consent i], [class*=consent i], [id*=didomi i]')) return 0;
    let score = 0;
    if (type === 'search' || el.getAttribute('role') === 'searchbox') score += 6;
    if (SEARCH_NAMES.test(el.name || '')) score += 5;
    const attrs = [el.id, el.name, el.className, el.getAttribute('placeholder'), el.getAttribute('aria-label'),
                   el.getAttribute('title'), el.getAttribute('autocomplete')].join(' ');
    if (SEARCH_WORDS.test(attrs)) score += 4;
    const form = el.form || el.closest('form');
    if (form && (form.getAttribute('role') === 'search' || SEARCH_WORDS.test(
        [form.id, form.name, form.className, form.getAttribute('action')].join(' ')))) score += 4;
    if (el.closest('[role=search], header, nav')) score += 2;
    if (!score) return 0;
    if (shown(el)) score += 3;
    return score;
  }
  function findSearchBox() {
    let best = null, bestScore = 0;
    for (const doc of docs()) {
      for (const el of doc.querySelectorAll('input, [role=searchbox], [role=combobox], [role=textbox]')) {
        const sc = searchScore(el);
        if (sc > bestScore) { best = el; bestScore = sc; }
      }
    }
    return best;
  }
  function openSearch(query) {
    // La búsqueda que el propio sitio declara (OpenSearch): una URL con {searchTerms}
    const osd = document.querySelector('link[rel=search][type="application/opensearchdescription+xml"]');
    if (!osd || !osd.href) return false;
    fetch(osd.href).then(r => r.text()).then(xml => {
      const doc = new DOMParser().parseFromString(xml, 'application/xml');
      const url = Array.from(doc.getElementsByTagName('Url'))
        .find(u => /text\/html/.test(u.getAttribute('type') || 'text/html'));
      const tpl = url && url.getAttribute('template');
      if (tpl) location.assign(tpl.replace(/\{searchTerms\}/g, encodeURIComponent(query))
                                   .replace(/\{[^}]*\?\}/g, ''));
    }).catch(() => {});
    return true;
  }
  function formSearchUrl(form, el, query) {
    // La URL que enviaría el formulario (GET) con la búsqueda escrita
    if (!form || (form.getAttribute('method') || 'get').toLowerCase() !== 'get') return '';
    try {
      const url = new URL(form.getAttribute('action') || location.href, location.href);
      if (!/^https?:$/.test(url.protocol)) return '';
      for (const f of form.elements) {
        const type = (f.getAttribute('type') || 'text').toLowerCase();
        if (!f.name || f.disabled || !['hidden', 'search', 'text'].includes(type)) continue;
        url.searchParams.set(f.name, f === el ? query : f.value);
      }
      if (!el.name) return '';
      return url.href;
    } catch (e) { return ''; }
  }
  function searchToggle() {
    // El botón de la lupa que despliega un buscador oculto
    const sel = 'button, a, [role=button], label, summary';
    for (const doc of docs()) {
      for (const b of doc.querySelectorAll(sel)) {
        if (!shown(b) || b.closest('#onetrust-consent-sdk, [id*=cookie i], [class*=cookie i]')) continue;
        if (b.form || (b.getAttribute('type') || '').toLowerCase() === 'submit') continue;   // enviar ≠ lupa
        const text = [b.id, b.className && b.className.baseVal !== undefined ? b.className.baseVal : b.className,
                      b.getAttribute('aria-label'), b.getAttribute('title'), b.getAttribute('data-testid'),
                      (b.textContent || '').trim().slice(0, 30)].join(' ');
        if (SEARCH_WORDS.test(text) && !/search-?result|resultado/i.test(text)) return b;
      }
    }
    return null;
  }
  K.siteSearch = function (query, retried) {
    let el = findSearchBox();
    // Sin buscador, u oculto y sin formulario: se despliega con la lupa (con formulario
    // se puede enviar aunque no se vea)
    if (!retried && (!el || (!shown(el) && !(el.form || el.closest('form'))))) {
      const toggle = searchToggle();
      if (toggle) {
        toggle.click();
        return JSON.stringify({how: 'opened'});   // Python vuelve a llamar cuando aparezca
      }
    }
    if (!el) {
      // Sin cuadro de búsqueda visible: la búsqueda que el sitio declara (OpenSearch)
      if (openSearch(query)) return JSON.stringify({ok: true, how: 'opensearch'});
      return JSON.stringify({error: 'nosearch'});
    }
    K.hide();
    focusEl(el);
    // Como si se tecleara: las webs hechas con React/Vue solo se enteran así
    try { el.select && el.select(); } catch (e) {}
    let typed = false;
    try { typed = el.ownerDocument.execCommand('insertText', false, query); } catch (e) {}
    if (!typed || (el.value !== undefined && el.value !== query)) setValue(el, query);
    const form = el.form || el.closest('form');
    // El botón de enviar del formulario (nunca el propio campo, que también dice «Buscar»)
    const isButton = b => b !== el && (b.tagName === 'BUTTON' ||
      (b.tagName === 'INPUT' && ['submit', 'image', 'button'].includes((b.getAttribute('type') || '').toLowerCase())) ||
      b.getAttribute('role') === 'button');
    const btns = form ? Array.from(form.querySelectorAll(
      'button, input[type=submit], input[type=image], input[type=button], [role=button]')).filter(isButton) : [];
    const btn = btns.find(b => (b.getAttribute('type') || '').toLowerCase() === 'submit' &&
                               b.tagName === 'INPUT' || b.type === 'submit' && shown(b)) ||
                btns.find(b => SEARCH_WORDS.test([b.id, b.className, b.getAttribute('aria-label'),
                                                  b.getAttribute('title'), b.value, b.textContent].join(' ')));
    const how = btn ? 'button' : form ? 'form' : 'enter';
    const before = location.href;
    // Red de seguridad: si la web no reacciona al envío, se va directamente a la URL de
    // búsqueda (la del formulario o la que declara el sitio)
    setTimeout(() => {
      if (location.href !== before) return;
      const url = formSearchUrl(form, el, query);
      if (url) location.assign(url); else openSearch(query);
    }, 3500);
    setTimeout(() => {
      if (btn) { btn.click(); return; }
      if (form) { if (form.requestSubmit) form.requestSubmit(); else form.submit(); return; }
      for (const type of ['keydown', 'keypress', 'keyup'])
        el.dispatchEvent(new KeyboardEvent(type, {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}));
    }, 1000);   // muchas webs esperan a que se deje de teclear para leer el campo
    return JSON.stringify({ok: true, how: how, label: labelOf(el)});
  };
  K.step = function (dir) {
    const fields = candidates(false).filter(el => ['field', 'password', 'select', 'checkbox', 'radio'].includes(kind(el)));
    if (!fields.length) return JSON.stringify({error: 'nofields'});
    let i = fields.indexOf(document.activeElement);
    i = i < 0 ? (dir > 0 ? 0 : fields.length - 1) : (i + dir + fields.length) % fields.length;
    const el = fields[i];
    focusEl(el);
    K.items = [el];
    return JSON.stringify(describe(el, 0));
  };
  // ── Formularios completos: «rellena este formulario» ─────────────────────
  const FORM_KINDS = ['field', 'select', 'checkbox', 'radio'];
  function docs() {
    // La página y sus iframes del mismo origen (muchos formularios van incrustados)
    const out = [document];
    for (let i = 0; i < out.length && out.length < 12; i++) {
      for (const f of out[i].querySelectorAll('iframe,frame')) {
        try { if (f.contentDocument && shown(f)) out.push(f.contentDocument); } catch (e) {}
      }
    }
    return out;
  }
  function formFields() {
    const out = [];
    for (const doc of docs()) {
      for (const el of doc.querySelectorAll('input:not([type=hidden]),select,textarea,[contenteditable=""],' +
                                            '[contenteditable=true],[role=textbox],[role=combobox]')) {
        if (el.disabled || el.readOnly || !shown(el)) continue;
        const k = kind(el);
        if (!FORM_KINDS.includes(k)) continue;
        const t = (el.getAttribute('type') || '').toLowerCase();
        if (['search', 'file', 'range', 'color'].includes(t)) continue;
        if (el.closest('[role=search]') || (el.form && el.form.getAttribute('role') === 'search')) continue;
        out.push(el);
        if (out.length >= 80) return out;
      }
    }
    return out;
  }
  function radioLabel(el) {
    let t = labelOf(el);
    const group = el.closest('fieldset,[role=radiogroup]');
    const legend = group && group.querySelector('legend,[id]');
    if (group && legend && legend.innerText && !t.includes(legend.innerText.trim()))
      t = legend.innerText.trim().slice(0, 50) + ': ' + t;
    return t;
  }
  function fieldInfo(el, i) {
    const k = kind(el), d = {n: i + 1, kind: k,
      text: (k === 'radio' ? radioLabel(el) : labelOf(el)) || el.getAttribute('name') || ''};
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (t && !['text', 'checkbox', 'radio'].includes(t)) d.type = t;
    const ac = el.getAttribute('autocomplete');
    if (ac && ac !== 'off' && ac !== 'on') d.auto = ac;
    if (el.required || el.getAttribute('aria-required') === 'true') d.required = true;
    if (k === 'field') d.value = (el.isContentEditable ? el.innerText : el.value || '').slice(0, 60);
    if (k === 'checkbox' || k === 'radio') d.checked = !!el.checked;
    if (k === 'select' && el.options) {
      d.value = el.selectedIndex >= 0 ? el.options[el.selectedIndex].text.trim() : '';
      d.options = Array.from(el.options).map(o => o.text.trim()).filter(Boolean).slice(0, 60);
    }
    return d;
  }
  K.form = function () {
    const els = formFields();
    K.items = els;
    return JSON.stringify(els.map(fieldInfo));
  };
  function yes(v) { return /^(s[ií]|si|yes|true|1|marca(r|da)?|activa(r|da)?|x)$/i.test(norm(v)); }
  function spoken(v, type, ac) {
    v = String(v || '').trim();
    if (type === 'email' || /email/.test(ac || '')) {
      if (!v.includes('@')) v = v.replace(/\s*arroba\s*/i, '@');   // también pegada: «anaarrobagmail.com»
      v = v.replace(/\s*\b(arroba|at)\b\s*/gi, '@').replace(/\s*\bpunto\b\s*/gi, '.')
           .replace(/\s*\b(gui[oó]n bajo)\b\s*/gi, '_').replace(/\s*\bgui[oó]n\b\s*/gi, '-')
           .replace(/\s+/g, '').toLowerCase();
    } else if (type === 'tel' || /tel/.test(ac || '')) {
      v = v.replace(/[^\d+]/g, '');
    } else if (type === 'number') {
      v = v.replace(/[^\d.,-]/g, '').replace(',', '.');
    }
    return v;
  }
  function pickOption(el, value) {
    const q = norm(value);
    const opts = Array.from(el.options);
    return opts.find(o => norm(o.text) === q || norm(o.value) === q) ||
      opts.find(o => norm(o.text).startsWith(q)) ||
      opts.find(o => q.length > 2 && norm(o.text).includes(q)) ||
      opts.find(o => norm(o.text).length > 2 && q.includes(norm(o.text)));
  }
  K.fill = function (pairs) {
    const els = formFields();
    K.items = els;
    const out = [];
    for (const p of pairs) {
      let el = null;
      if (p.n) el = els[p.n - 1];
      if (!el && p.label) {
        const q = norm(p.label);
        el = els.find(e => norm(labelOf(e)) === q) || els.find(e => norm(labelOf(e)).includes(q)) ||
             els.find(e => norm(e.getAttribute('name')) === q);
      }
      const r = {n: p.n || 0, label: p.label || ''};
      if (!el) { r.error = 'gone'; out.push(r); continue; }
      const k = kind(el), t = (el.getAttribute('type') || '').toLowerCase();
      r.text = k === 'radio' ? radioLabel(el) : labelOf(el);
      try {
        if (k === 'select') {
          const hit = pickOption(el, p.value);
          if (!hit) { r.error = 'nooption'; r.options = Array.from(el.options).slice(0, 15).map(o => o.text.trim()); }
          else {
            el.value = hit.value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            r.value = hit.text.trim();
          }
        } else if (k === 'checkbox' || k === 'radio') {
          const want = yes(p.value);
          if (k === 'radio' && !want) { r.value = ''; }
          else if (!!el.checked !== want) el.click();
          r.value = el.checked ? 'sí' : 'no';
        } else if (k === 'field') {
          const v = spoken(p.value, t, el.getAttribute('autocomplete'));
          if (el.isContentEditable) {
            el.focus(); document.execCommand('selectAll', false, null); document.execCommand('insertText', false, v);
          } else setValue(el, v);
          r.value = v;
        } else r.error = 'notfield';
      } catch (e) { r.error = 'failed'; }
      out.push(r);
    }
    const first = out.find(r => !r.error) && els.find((e, i) => out.some(r => !r.error && r.n === i + 1));
    if (first) { try { first.scrollIntoView({block: 'center'}); } catch (e) {} }
    return JSON.stringify(out);
  };
  K.contrast = function (on) {
    if (K.styleEl) { K.styleEl.remove(); K.styleEl = null; }
    if (on) {
      const st = K.styleEl = document.createElement('style');
      st.textContent = '*{background:#000!important;color:#fff!important;border-color:#fff!important;' +
        'text-shadow:none!important;box-shadow:none!important}' +
        'a,a *{color:#ff0!important;text-decoration:underline!important}' +
        'button,input,select,textarea{border:2px solid #ff0!important}' +
        'img,video,svg,canvas{filter:contrast(1.2)!important}' +
        ':focus{outline:3px solid #0ff!important}';
      (document.head || document.documentElement).appendChild(st);
    }
    return JSON.stringify({ok: true, on: !!on});
  };
  K.readable = function () {
    const skip = 'nav,footer,aside,header,[role=navigation],[role=banner],[role=contentinfo],' +
      '[aria-hidden=true],script,style,noscript,template';
    let root = document.querySelector('article') || document.querySelector('main,[role=main]') || document.body;
    const blocks = [];
    if (!root) return JSON.stringify(blocks);
    const walker = root.querySelectorAll('h1,h2,h3,h4,h5,h6,p,li,blockquote,pre,dt,dd,figcaption,td,th');
    for (const el of walker) {
      if (el.closest(skip) && root === document.body) continue;
      if (!shown(el)) continue;
      // Un párrafo dentro de un <li> o <blockquote> ya leído no se repite
      const parent = el.parentElement && el.parentElement.closest('li,blockquote,td,th,dd');
      if (parent && root.contains(parent) && parent !== el) continue;
      const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
      if (text.length < 2) continue;
      const tag = el.tagName.toLowerCase();
      blocks.push({t: tag, x: text.slice(0, 4000)});
      if (blocks.length >= 1500) break;
    }
    return JSON.stringify(blocks);
  };
})();
""".replace("__MAX__", str(MAX_HINTS))


def js_call(expr: str) -> str:
    """Instala el script (si hace falta) y llama a __katphiHints.<expr>."""
    return HINTS_JS + "\n;window.__katphiHints." + expr


# ── Números en español ────────────────────────────────────────────────────────

_UNITS = {"cero": 0, "un": 1, "uno": 1, "una": 1, "primero": 1, "primera": 1, "dos": 2, "segundo": 2,
          "segunda": 2, "tres": 3, "tercero": 3, "tercera": 3, "cuatro": 4, "cuarto": 4, "cuarta": 4,
          "cinco": 5, "quinto": 5, "quinta": 5, "seis": 6, "sexto": 6, "sexta": 6, "siete": 7,
          "septimo": 7, "septima": 7, "ocho": 8, "octavo": 8, "octava": 8, "nueve": 9, "noveno": 9,
          "novena": 9, "diez": 10, "decimo": 10, "decima": 10, "once": 11, "doce": 12, "trece": 13,
          "catorce": 14, "quince": 15, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18,
          "diecinueve": 19, "veinte": 20, "veintiuno": 21, "veintiun": 21, "veintiuna": 21,
          "veintidos": 22, "veintitres": 23, "veinticuatro": 24, "veinticinco": 25, "veintiseis": 26,
          "veintisiete": 27, "veintiocho": 28, "veintinueve": 29,
          "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10}
_TENS = {"treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60, "setenta": 70,
         "ochenta": 80, "noventa": 90, "cien": 100, "ciento": 100}


def parse_number(text: str) -> int:
    """«12», «doce», «treinta y cuatro», «ciento dos» -> número (0 si no lo es)."""
    from browser_actions import normalize
    words = normalize(text).replace("-", " ").split()
    if not words:
        return 0
    if len(words) == 1 and words[0].isdigit():
        return int(words[0])
    total, seen = 0, False
    for w in words:
        if w in ("y", "numero", "el", "la"):
            continue
        if w.isdigit():
            total += int(w)
        elif w in _TENS:
            total += _TENS[w]
        elif w in _UNITS:
            total += _UNITS[w]
        else:
            return 0
        seen = True
    return total if seen else 0


# ── Lector por fragmentos ─────────────────────────────────────────────────────

def split_chunks(blocks: List[dict], limit: int = CHUNK_CHARS) -> List[dict]:
    """Agrupa los bloques de la página en trozos para leer de una vez.
    Cada trozo: {"text": ..., "heading": índice del titular o None}."""
    chunks, buf = [], []

    def flush():
        if buf:
            chunks.append({"text": " ".join(buf), "heading": None})
            buf.clear()

    for b in blocks:
        text = (b.get("x") or "").strip()
        if not text:
            continue
        tag = b.get("t", "p")
        if re.match(r"h[1-6]$", tag):
            flush()
            chunks.append({"text": text.rstrip(".") + ".", "heading": tag})
            continue
        if tag == "li" and not re.search(r"[.!?…:;]$", text):
            text += "."
        if len(text) > limit:
            flush()
            sentences = re.split(r"(?<=[.!?…])\s+", text)
            part = ""
            for s in sentences:
                while len(s) > limit:            # frase sin puntos: se corta por palabras
                    cut = s[:limit].rsplit(" ", 1)[0] or s[:limit]
                    if part:
                        chunks.append({"text": part, "heading": None})
                        part = ""
                    chunks.append({"text": cut, "heading": None})
                    s = s[len(cut):].strip()
                if len(part) + len(s) + 1 > limit and part:
                    chunks.append({"text": part, "heading": None})
                    part = ""
                part = f"{part} {s}".strip()
            if part:
                chunks.append({"text": part, "heading": None})
            continue
        if sum(len(x) + 1 for x in buf) + len(text) > limit:
            flush()
        buf.append(text)
    flush()
    return chunks


def _join_chunks(chunks: List[dict], limit: int = SHOW_CHARS) -> str:
    """Texto de varios trozos para el chat, con los títulos en su propia línea."""
    out = "\n\n".join(c["text"] for c in chunks).strip()
    if len(out) <= limit:
        return out
    cut = out[:limit].rsplit(" ", 1)[0]
    return cut + " …"


# ── Herramienta del asistente ────────────────────────────────────────────────

PROMPT = """Page control (for users who cannot use mouse or keyboard):
- <page>numbers</page> shows a number on every visible link, button and field and returns them; <page>hide</page> removes them; <page>list</page> returns the numbered elements again.
- <page>click N</page> presses element N (a field gets the focus); <page>click TEXT</page> presses the element whose text matches (if several match, they get numbers and the user chooses).
- To fill a form: first <page>form</page> (lists every field of the page, numbered, with its options); then ONE <page>fill N=value | N=value | ...</page> with every field the user gave data for. Never ask the user for data before using <page>form</page>.
- <page>type N: text</page> writes text in field N (<page>type : text</page> in the active field); <page>clear N</page> empties it; <page>select N: option</page> chooses an option of a list; <page>submit</page> sends the form; <page>next field</page> / <page>previous field</page>.
- <page>read</page> shows the page text in the chat (or its headings if it is long); <page>read headings</page> lists its headings; <page>read section N</page> shows the text of heading N.
- <page>search TEXT</page> types TEXT in the site's own search box (Amazon, shops, newspapers...) and submits it. Use it when the user wants to search inside the current website, its search bar or its shop; for a web search use the normal search.
- <page>where</page> tells the page title and site; <page>contrast on</page> / <page>contrast off</page> high contrast for the page.
- Never type passwords: use <browser>login</browser>."""


class PageTools:
    def __init__(self, get_main_window):
        self._get_main_window = get_main_window
        self._hints_url = ""        # página donde se pusieron los números
        self._field_url = ""        # página donde la voz enfocó un campo
        self._field_at = 0.0

    @property
    def main(self):
        return self._get_main_window()

    # ── estado (para órdenes directas que solo tienen sentido en contexto) ──

    def _current_url(self) -> str:
        view = self._view()
        try:
            return view.url().toString() if view is not None else ""
        except RuntimeError:
            return ""

    def hints_active(self) -> bool:
        return bool(self._hints_url) and self._hints_url == self._current_url()

    FIELD_TTL_S = 180   # «escribe…» sin decir el campo solo vale un rato tras elegirlo

    def field_active(self) -> bool:
        import time
        return (bool(self._field_url) and self._field_url == self._current_url()
                and time.monotonic() - self._field_at < self.FIELD_TTL_S)

    def _set_field(self, url: str) -> None:
        import time
        self._field_url, self._field_at = url, time.monotonic()

    def spec(self) -> dict:
        # Solo «rellena el formulario» necesita al modelo (para casar los datos dictados con los campos)
        return {"tag": "page", "name": tr("Página"), "prompt": PROMPT, "run": self.run,
                "direct": self.direct_commands(), "direct_llm": lambda arg: arg.startswith("form")}

    _FORM_INTENT = re.compile(
        r"\b(?:rellen|complet|llen|cumpliment|relle)\w*(?: \w+){0,3} (?:formulario|campos|ficha|solicitud|registro)\b|"
        r"\b(?:formulario|campos)\b(?: \w+){0,3} (?:con )?(?:mis|estos|los siguientes) datos\b|"
        r"\bdatos para (?:el|este|ese) formulario\b|\bfill (?:in |out )?(?:the |this )?form\b")

    def form_intent(self, normalized: str) -> bool:
        """«Ayúdame a rellenar este formulario, me llamo…» (en cualquier parte del mensaje)."""
        return bool(self._FORM_INTENT.search(normalized or ""))

    def direct_commands(self) -> list:
        click = r"(?:pulsa|haz clic|haz click|clic|click|toca|presiona|clica|cliquea|selecciona|abre)"
        num = r"(\d+|[a-z]+(?: y [a-z]+)?)"

        def when_hints(template):
            def arg(m):
                if not self.hints_active():
                    return None
                n = parse_number(m.group(1))
                return template.format(n) if n else None
            return arg

        def when_field(m):
            # «escribe a Ana que…» es un mensaje para alguien, no texto para el campo
            if re.match(r"(?:escribe|escribele|anade) a \S+(?: \S+)? (?:que|diciendo)", m.group(0)):
                return None
            return "type : {1}" if self.field_active() else None

        def click_text(m):
            target = m.group(1).strip()
            n = parse_number(target)
            # «abre ...» sin números puestos es para el chat (abrir webs / resultados)
            if m.group(0).startswith("abre"):
                return f"click {n}" if n and self.hints_active() else None
            if n:
                return f"click {n}"     # sin números puestos, el aviso dice cómo ponerlos
            return "click {1}"

        search = r"(?:busca|buscame|buscar|busqueme|encuentra|encuentrame)"

        def in_this_site(m):
            # «busca X en amazon» solo si la pestaña es amazon (si no, es una búsqueda web)
            site = m.group(2).strip()
            words = self.site_words()
            return "search {1}" if site in words or site.replace(" ", "") in words else None

        return [
            (rf"{search} (.+?) en (?:el|su) (?:buscador|cuadro de busqueda|campo de busqueda|barra de busqueda)"
             r"(?: de (?:la|esta) (?:pagina|web|tienda))?", "search {1}"),
            (rf"(?:usa|utiliza) el buscador(?: de (?:la|esta) (?:pagina|web|tienda))?(?: para)? (?:{search} )?(.+)",
             "search {1}"),
            (r"(?:escribe|pon|teclea|introduce) (.+?) en el buscador(?: y (?:busca|buscalo|dale|envialo|pulsa intro))?",
             "search {1}"),
            (rf"{search} (.+?) en (?:la|esta) (?:tienda|web|pagina web)|{search} (.+?) en este sitio", "search {}"),
            (rf"{search} (.+) en ([a-z0-9][a-z0-9-]*(?: [a-z0-9-]+)?)", in_this_site),
            (r"(?:muestra|ensena|ensename|pon|activa|dame)(?:me)?(?: los)? numeros|numera(?: la pagina| los enlaces)?",
             "numbers"),
            (r"(?:oculta|quita|esconde|borra|desactiva)(?: los)? numeros", "hide"),
            (rf"(?:elige|selecciona|escoge) (.+?) en el(?: campo| desplegable)?(?: numero)? {num}", "select {2}: {1}"),
            (rf"{click}(?: en)?(?: el| la)?(?: numero)? {num}", when_hints("click {}")),
            (rf"{click}(?: en)?(?: el| la| los| las)?(?: boton| enlace| opcion| pestana| casilla)?(?: de| que pone)? (.+)",
             click_text),
            (num, when_hints("click {}")),                       # con los números puestos basta el número
            (rf"(?:escribe|pon|teclea|introduce) (.+?) en el(?: campo)?(?: numero)? {num}", "type {2}: {1}"),
            (rf"en el(?: campo)?(?: numero)? {num},? (?:escribe|pon|teclea) (.+)", "type {1}: {2}"),
            (r"(?:escribe|teclea|dicta|anade)(?: aqui)? (.+)", when_field),
            (rf"(?:borra|vacia|limpia)(?: el)?(?: campo| texto)?(?: numero)? {num}", "clear {}"),
            (r"(?:borra|vacia|limpia) (?:el campo|el texto|lo escrito)", "clear"),
            (r"(?:envia|manda|enviar)(?: el)? formulario|(?:pulsa|presiona|dale a) (?:intro|enter|entrar)|"
             r"envialo|confirma el formulario", "submit"),
            (r"(?:siguiente campo|ve al siguiente campo|pasa al siguiente campo|campo siguiente)", "next field"),
            (r"(?:campo anterior|ve al campo anterior|vuelve al campo anterior)", "previous field"),
            (r"(?:que|cuales) (?:enlaces|botones|opciones) hay|(?:lee|leeme|dime) (?:los )?(?:enlaces|botones)",
             "numbers"),
            (r"(?:lee|leeme|dime)(?: los)? (?:titulares|titulos|apartados|encabezados)|que apartados (?:hay|tiene)",
             "read headings"),
            (rf"(?:lee|leeme|ve a|salta a)(?: el)? (?:apartado|titular|seccion)(?: numero)? {num}", "read section {}"),
            (r"(?:lee|leeme)(?: en voz alta)? (?:la|esta) (?:pagina|web|noticia|articulo)(?: en voz alta)?|"
             r"(?:lee|leeme) el (?:articulo|texto|contenido)|lee en voz alta",
             "read"),
            (r"donde estoy|que pagina es esta|(?:como se llama|cual es) esta pagina|en que pagina estoy", "where"),
            (r"(?:pon|activa)(?: la pagina)?(?: en)? alto contraste en (?:la|esta) pagina|"
             r"(?:pon|activa) (?:la|esta) pagina en alto contraste|contraste de la pagina", "contrast on"),
            (r"(?:quita|desactiva)(?: el)? (?:alto )?contraste(?: de| en)? (?:la|esta) pagina", "contrast off"),
        ]

    # ── utilidades ──────────────────────────────────────────────────────────

    def _view(self):
        tm = getattr(self.main, "tab_manager", None)
        try:
            view = tm.tabs.currentWidget() if tm is not None else None
        except Exception:
            return None
        return view if view is not None and hasattr(view, "page") else None

    def _web_view(self, done):
        view = self._view()
        try:
            ok = view is not None and view.url().scheme() in ("http", "https", "file")
        except RuntimeError:
            ok = False
        if not ok:
            done(False, tr("Abre una página web en la pestaña actual."),
                 "[Browser] The current tab is not a web page.")
            return None
        return view

    def _js(self, view, expr: str, then) -> None:
        def got(raw):
            try:
                value = json.loads(raw) if isinstance(raw, str) and raw else raw
            except ValueError:
                value = raw
            then(value)
        view.page().runJavaScript(js_call(expr), APP_WORLD, got)

    @staticmethod
    def _kind_name(kind: str) -> str:
        return {"link": tr("enlace"), "button": tr("botón"), "field": tr("campo"), "password": tr("contraseña"),
                "select": tr("lista"), "checkbox": tr("casilla"), "radio": tr("opción")}.get(kind, kind)

    def _describe_items(self, items: list, limit: int = 40) -> str:
        lines = []
        for d in items[:limit]:
            extra = ""
            if d.get("value"):
                extra = f" = «{d['value']}»"
            if "checked" in d:
                extra = " (" + (tr("marcada") if d["checked"] else tr("sin marcar")) + ")"
            lines.append(f"{d['n']}. {self._kind_name(d['kind'])}: {d.get('text') or '—'}{extra}")
        return "\n".join(lines)

    def _spoken_items(self, items: list, limit: int = 8) -> str:
        return "; ".join(f"{d['n']}, {d.get('text') or self._kind_name(d['kind'])}" for d in items[:limit])

    # ── ejecución ───────────────────────────────────────────────────────────

    def run(self, arg: str, done) -> None:
        raw = (arg or "").strip()
        verb, _, rest = raw.partition(" ")
        verb, rest = verb.lower(), rest.strip()
        if verb == "read":
            self._read(rest, done)
            return
        if verb == "where":
            self._where(done)
            return
        view = self._web_view(done)
        if view is None:
            return
        handler = {"numbers": self._numbers, "hide": self._hide, "list": self._list, "click": self._click,
                   "type": self._type, "clear": self._clear, "select": self._select, "submit": self._submit,
                   "next": self._step, "previous": self._step, "contrast": self._contrast,
                   "form": self._form, "fill": self._fill, "search": self._site_search}.get(verb)
        if handler is None:
            done(False, tr("Orden de página no válida: {arg}", arg=raw),
                 "[Browser] Unknown <page> command.")
            return
        if handler is self._step:
            handler(view, 1 if verb == "next" else -1, done)
        else:
            handler(view, rest, done)

    def _numbers(self, view, _rest, done):
        url = view.url().toString()

        def then(items):
            if not isinstance(items, list):
                done(False, tr("No he podido leer esta página."), "")
                return
            if not items:
                self._hints_url = ""
                done(True, tr("No hay enlaces ni botones visibles. Prueba a bajar la página."), "")
                return
            self._hints_url = url
            done(True, tr("{n} elementos numerados: {list}. Di «pulsa» y el número, o solo el número.",
                          n=len(items), list=self._spoken_items(items)),
                 "[Page] Numbered elements:\n" + self._describe_items(items))
        self._js(view, "show()", then)

    def _hide(self, view, _rest, done):
        self._hints_url = ""
        self._js(view, "hide()", lambda _v: done(True, tr("Números quitados."), ""))

    def _list(self, view, _rest, done):
        def then(items):
            if not items:
                done(True, tr("No hay elementos numerados."), "[Page] No numbered elements; use <page>numbers</page>.")
                return
            done(True, tr("{n} elementos numerados.", n=len(items)), "[Page] Numbered elements:\n" + self._describe_items(items))
        self._js(view, "list()", then)

    def _click(self, view, rest, done):
        n = parse_number(rest)
        url = view.url().toString()
        if n:
            def then(d):
                if not isinstance(d, dict) or d.get("error"):
                    done(False, tr("No hay ningún elemento {n}. Di «muestra los números».", n=n),
                         "[Page] That number does not exist; use <page>numbers</page>.")
                    return
                self._after_click(d, url, done)
            self._js(view, f"click({n})", then)
            return
        if not rest:
            done(False, tr("Dime qué quieres pulsar."), "")
            return

        def found(items):
            if not isinstance(items, list) or not items:
                done(False, tr("No encuentro «{text}» en la página.", text=rest),
                     f"[Page] Nothing matches «{rest}»; try <page>numbers</page>.")
                return
            if len(items) == 1:
                self._js(view, "click(1)", lambda d: self._after_click(d, url, done))
                return
            self._hints_url = url
            done(True, tr("Hay {n}: {list}. ¿Cuál? Di el número.", n=len(items), list=self._spoken_items(items)),
                 "[Page] Several elements match; ask the user for the number:\n" + self._describe_items(items))
        self._js(view, f"find({json.dumps(rest)})", found)

    def _after_click(self, d, url, done):
        if not isinstance(d, dict) or d.get("error"):
            done(False, tr("Ese elemento ya no está en la página."), "")
            return
        name, kind = d.get("text") or "", d.get("kind", "")
        if kind in ("field", "select", "password"):
            if kind == "field":
                self._set_field(url)
            if kind == "password":
                done(True, tr("Campo de contraseña. Por seguridad no dicto contraseñas: di «inicia sesión» "
                              "para usar la guardada."), "")
            elif kind == "select":
                done(True, tr("Lista «{name}» seleccionada. Di «elige» y la opción.", name=name), "")
            else:
                value = d.get("value")
                done(True, tr("Campo «{name}» listo. Di «escribe» y el texto.", name=name)
                     + (" " + tr("Ahora pone «{v}».", v=value) if value else ""), "")
            return
        if kind in ("checkbox", "radio"):
            done(True, tr("Pulsada la casilla «{name}».", name=name), "")
            return
        self._hints_url = ""
        done(True, tr("Pulsado «{name}».", name=name) if name else tr("Pulsado."), "")

    def _type(self, view, rest, done):
        target, sep, text = rest.partition(":")
        text = text.strip().strip("«»\"")
        if not sep:
            target, text = "", rest.strip()
        n = parse_number(target) if target.strip() else 0
        if target.strip() and not n:
            done(False, tr("Dime el número del campo: di «muestra los números»."),
                 "[Page] Fields are chosen by number; use <page>numbers</page>.")
            return
        if not text:
            done(False, tr("Dime qué quieres escribir."), "")
            return
        url = view.url().toString()

        def then(d):
            if not isinstance(d, dict):
                done(False, tr("No he podido escribir."), "")
                return
            error = d.get("error")
            if error == "password":
                done(False, tr("Por seguridad no dicto contraseñas. Di «inicia sesión» para usar la guardada."), "")
            elif error == "nofocus":
                done(False, tr("No hay ningún campo activo. Di «muestra los números» y elige el campo."), "")
            elif error == "notfield":
                done(False, tr("Ese elemento no es un campo de texto."), "")
            elif error:
                done(False, tr("Ese campo ya no está en la página."), "")
            else:
                self._set_field(url)
                done(True, tr("Escrito en «{name}». Di «envía el formulario» o «siguiente campo».",
                              name=d.get("text") or tr("el campo")), "")
        self._js(view, f"type({n or 0}, {json.dumps(text)}, false)", then)

    # ── formularios completos ───────────────────────────────────────────────

    def _form_lines(self, fields: list) -> str:
        lines = []
        for d in fields:
            bits = [self._kind_name(d["kind"])]
            if d.get("type"):
                bits.append(d["type"])
            if d.get("auto"):
                bits.append("autocomplete=" + d["auto"])
            if d.get("required"):
                bits.append("required")
            line = f"{d['n']}. {d.get('text') or '—'} ({', '.join(bits)})"
            if d.get("value"):
                line += f" = «{d['value']}»"
            if "checked" in d:
                line += " [x]" if d["checked"] else " [ ]"
            opts = d.get("options") or []
            if opts and len(opts) <= 20:
                line += " options: " + " / ".join(opts)
            elif opts:
                line += f" ({len(opts)} options, e.g. " + " / ".join(opts[1:6]) + "…)"
            lines.append(line)
        return "\n".join(lines)

    def _form(self, view, _rest, done):
        url = view.url().toString()

        def then(fields):
            if not isinstance(fields, list):
                done(False, tr("No he podido leer esta página."), "")
                return
            if not fields:
                done(False, tr("No encuentro campos de formulario en esta página. Si el formulario está en "
                               "otra pestaña o en un recuadro de otra web, ábrelo directamente."),
                     "[Page] The page has no form fields Katphi can reach. Tell the user.")
                return
            self._set_field(url)
            names = ", ".join(f"{d['n']} {d.get('text') or self._kind_name(d['kind'])}" for d in fields[:12])
            done(True, tr("El formulario tiene {n} campos: {list}.", n=len(fields), list=names),
                 "[Page] Form fields:\n" + self._form_lines(fields) + "\n\n"
                 "Fill them with the data the user has given in this conversation: answer with ONE "
                 "<page>fill N=value | N=value | ...</page> containing every field you have data for "
                 "(lists: write the option text; checkboxes: sí/no). Write the data exactly as the user "
                 "said it, but a spoken e-mail becomes a real address (\"arroba\" = @, \"punto\" = .) and "
                 "phone numbers only digits. Never invent data and never fill passwords. After the tag, "
                 "tell the user in one short sentence which required fields are still empty. If the user "
                 "has given no data yet, do not use the tag: ask for the data of the fields above.")
        self._js(view, "form()", then)

    @staticmethod
    def parse_fill(rest: str) -> list:
        """«1=Ana | 2=Katphi | País=España» → [{n, label, value}]"""
        raw = rest.replace("\n", "|")
        parts = raw.split("|") if "|" in raw else raw.split(";")
        pairs = []
        for part in parts:
            key, sep, value = part.partition("=")
            if not sep:
                key, sep, value = part.partition(":")
            key, value = key.strip(), value.strip().strip("«»\"")
            if not sep or not key or not value:
                continue
            n = int(key) if key.isdigit() else 0
            pairs.append({"n": n, "label": "" if n else key, "value": value})
        return pairs[:60]

    def _fill(self, view, rest, done):
        pairs = self.parse_fill(rest)
        if not pairs:
            done(False, tr("Dime qué datos quieres poner en el formulario."),
                 "[Page] Use <page>fill N=value | N=value</page> with the numbers of <page>form</page>.")
            return
        url = view.url().toString()

        def then(results):
            if not isinstance(results, list):
                done(False, tr("No he podido rellenar el formulario."), "")
                return
            filled = [r for r in results if not r.get("error")]
            failed = [r for r in results if r.get("error")]
            if filled:
                self._set_field(url)
            parts = []
            if filled:
                parts.append(tr("He rellenado {n} campos: {list}.", n=len(filled), list="; ".join(
                    f"{r.get('text') or r.get('label') or r['n']}, {r.get('value')}" for r in filled)))
            problems, feedback = [], []
            for r in failed:
                name = r.get("text") or r.get("label") or str(r.get("n"))
                if r["error"] == "nooption":
                    opts = ", ".join(r.get("options") or [])
                    problems.append(tr("en «{name}» no existe esa opción", name=name))
                    feedback.append(f"field {r.get('n') or name}: no such option; options: {opts}")
                else:
                    problems.append(tr("no encuentro el campo «{name}»", name=name))
                    feedback.append(f"field {r.get('n') or name}: not found; use <page>form</page>")
            if problems:
                parts.append(tr("No he podido: {list}.", list="; ".join(problems)))
            if filled:
                parts.append(tr("Revísalo y di «envía el formulario» cuando esté bien."))
            done(bool(filled), " ".join(parts),
                 ("[Page] Some fields failed:\n" + "\n".join(feedback) +
                  "\nFix them with another <page>fill</page> only if the correct value is clear; "
                  "otherwise ask the user.") if feedback else "")
        self._js(view, f"fill({json.dumps(pairs, ensure_ascii=False)})", then)

    def _clear(self, view, rest, done):
        n = parse_number(rest)
        self._js(view, f"clear({n or 0})", lambda d: done(True, tr("Campo vaciado."), "")
                 if isinstance(d, dict) and d.get("ok") else done(False, tr("No hay ningún campo que vaciar."), ""))

    def _select(self, view, rest, done):
        target, _, option = rest.partition(":")
        n = parse_number(target)
        if not n or not option.strip():
            done(False, tr("Dime la opción y el número de la lista."), "")
            return

        def then(d):
            if isinstance(d, dict) and d.get("ok"):
                done(True, tr("Elegido «{value}».", value=d.get("value", "")), "")
            elif isinstance(d, dict) and d.get("error") == "nooption":
                options = ", ".join(d.get("options", []))
                done(False, tr("No existe esa opción. Opciones: {options}.", options=options),
                     f"[Page] Options: {options}")
            else:
                done(False, tr("El elemento {n} no es una lista de opciones.", n=n), "")
        self._js(view, f"select({n}, {json.dumps(option.strip())})", then)

    def _submit(self, view, _rest, done):
        def then(d):
            if isinstance(d, dict) and d.get("ok"):
                self._hints_url = ""
                done(True, tr("Formulario enviado."), "")
            else:
                done(False, tr("No encuentro ningún formulario. Pulsa su botón por número."), "")
        self._js(view, "submit(0)", then)

    def _site_search(self, view, rest, done):
        """Escribe la búsqueda en el buscador de la propia web y la envía."""
        query = (rest or "").strip().strip("«»\"'")
        if not query:
            done(False, tr("Dime qué quieres buscar en esta web."), "")
            return
        try:
            host = view.url().host().removeprefix("www.")
        except Exception:
            host = ""

        retries = {"left": 0}

        def retry():
            retries["left"] -= 1
            self._js(view, f"siteSearch({json.dumps(query)}, true)", then)

        def then(d):
            if isinstance(d, dict) and d.get("how") == "opened":
                # La lupa despliega el buscador (o abre la página de búsqueda): se vuelve
                # a intentar mientras aparece
                retries["left"] = SEARCH_OPEN_TRIES
                QTimer.singleShot(SEARCH_OPEN_MS, retry)
                return
            if isinstance(d, dict) and d.get("error") == "nosearch" and retries["left"] > 0:
                QTimer.singleShot(SEARCH_OPEN_MS, retry)
                return
            if isinstance(d, dict) and d.get("ok"):
                self._hints_url = ""
                done(True, tr("Buscando «{query}» en {host}.", query=query, host=host or tr("esta web")), "")
            else:
                done(False, tr("No encuentro el buscador de esta página."),
                     "[Page] This page has no search box. Tell the user; they can open the site's "
                     "search page or use <page>numbers</page> to find it.")
        self._js(view, f"siteSearch({json.dumps(query)})", then)

    def site_words(self) -> set:
        """Palabras que nombran la web actual («amazon», «pccomponentes»...)."""
        try:
            host = self._view().url().host().lower()
        except Exception:
            return set()
        parts = [p for p in host.split(".") if p not in ("www", "m", "es", "com", "org", "net", "co", "uk")]
        return {p for p in parts if len(p) > 2}

    def _step(self, view, direction, done):
        url = view.url().toString()

        def then(d):
            if not isinstance(d, dict) or d.get("error"):
                done(False, tr("Esta página no tiene campos."), "")
                return
            self._set_field(url)
            self._hints_url = ""
            kind = d.get("kind", "")
            value = d.get("value")
            msg = tr("{kind} «{name}».", kind=self._kind_name(kind).capitalize(), name=d.get("text") or "")
            if value:
                msg += " " + tr("Ahora pone «{v}».", v=value)
            if "checked" in d:
                msg += " " + (tr("Marcada.") if d["checked"] else tr("Sin marcar."))
            done(True, msg, "")
        self._js(view, f"step({direction})", then)

    def _contrast(self, view, rest, done):
        on = rest.lower() != "off"
        self._js(view, f"contrast({'true' if on else 'false'})",
                 lambda _d: done(True, tr("Página en alto contraste.") if on else tr("Contraste normal."), ""))

    def _where(self, done):
        view = self._view()
        if view is None:
            done(False, tr("No hay ninguna pestaña abierta."), "")
            return
        try:
            title = (view.page().title() or "").strip()
            host = view.url().host() or view.url().toString()
        except RuntimeError:
            title, host = "", ""
        done(True, tr("Estás en «{title}», en {host}.", title=title or tr("sin título"), host=host), "")

    # ── lectura ─────────────────────────────────────────────────────────────

    def _read(self, rest, done):
        """Texto de la página escrito en el chat: entera si es corta, si no por apartados."""
        what, _, value = rest.partition(" ")
        what = what.lower()
        view = self._web_view(done)
        if view is None:
            return
        title = (view.page().title() or "").strip()

        def then(blocks):
            if not isinstance(blocks, list) or not blocks:
                done(False, tr("No encuentro texto que leer en esta página."), "")
                return
            chunks = split_chunks(blocks)
            heads = [(i, c["text"]) for i, c in enumerate(chunks) if c["heading"]]
            listing = "\n".join(f"{i}. {t.rstrip('.')}" for i, (_, t) in enumerate(heads, 1))
            if what == "section":
                n = parse_number(value)
                if not 1 <= n <= len(heads):
                    done(False, tr("No existe el apartado {n}.", n=value or "?"), "")
                    return
                start = heads[n - 1][0]
                end = heads[n][0] if n < len(heads) else len(chunks)
                text = _join_chunks(chunks[start:end])
                done(True, text, "[Page] Section shown to the user:\n" + text)
                return
            too_long = sum(len(c["text"]) + 2 for c in chunks) > SHOW_CHARS
            if what == "headings" or (heads and too_long):
                if not heads:
                    done(True, tr("Esta página no tiene apartados."), "")
                    return
                msg = tr("Apartados de «{title}»:", title=title or tr("esta página")) + "\n" + listing \
                    + "\n" + tr("Di «lee el apartado» y el número.")
                done(True, msg, "[Page] Headings:\n" + listing)
                return
            text = _join_chunks(chunks)
            done(True, text, "[Page] Text shown to the user:\n" + text)
        self._js(view, "readable()", then)
