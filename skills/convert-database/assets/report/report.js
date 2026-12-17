// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Interactivity of the HTML conversion report (inlined by generate_report.py).
(function() {
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

// Persona tabs (and links to a section): jump to it; highlight the tab of
// the section in view.
const tabs = $$('.tabs a[data-target]');
const sections = tabs.map(a => document.getElementById(a.dataset.target));
const scrollToEl = el => window.scrollTo({
  top: el.getBoundingClientRect().top + window.scrollY - 110,
  behavior: 'smooth'
});
$$('a[data-target]').forEach(a => a.addEventListener('click', ev => {
  ev.preventDefault();
  scrollToEl(document.getElementById(a.dataset.target));
}));
function spy() {
  let current = sections[0];
  sections.forEach(s => {
    if (s.getBoundingClientRect().top < 160) current = s;
  });
  tabs.forEach(
      a => a.classList.toggle('active', a.dataset.target === current.id));
}
window.addEventListener('scroll', spy, {passive: true});
spy();

// Light SQL syntax highlighting, applied when a code pane is first shown.
const KEYWORDS = new Set((
    'ADD ALL ALTER AND ANY AS ASC BEGIN BETWEEN BY CALL CASE CAST CATCH CLOSE ' +
    'COMMIT CONSTRAINT CONTINUE CREATE CROSS CURSOR DEALLOCATE DECLARE DEFAULT ' +
    'DELETE DESC DISTINCT DO DROP EACH ELSE ELSIF END EXCEPTION EXEC EXECUTE ' +
    'EXISTS EXIT FETCH FOR FOREIGN FROM FULL FUNCTION GOTO GROUP HAVING IF ' +
    'IMMEDIATE IN INNER INSERT INSTEAD INTO IS JOIN KEY LANGUAGE LEFT LIKE ' +
    'LIMIT LOOP MERGE NEXT NOT NULL OF OFFSET ON OPEN OR ORDER OUT OUTER ' +
    'OUTPUT PACKAGE PERFORM PRAGMA PRIMARY PROC PROCEDURE RAISE RAISERROR ' +
    'REFERENCES REPLACE RETURN RETURNING RETURNS RIGHT ROLLBACK ROW ROWS SELECT ' +
    'SET STATEMENT TABLE THEN THROW TOP TRAN TRANSACTION TRIGGER TRY TYPE ' +
    'UNION UNIQUE UPDATE USING VALUES VIEW WHEN WHERE WHILE WITH AFTER BEFORE ' +
    'NEW OLD GET DIAGNOSTICS QUERY RECORD')
                             .split(' '));
const TOKEN =
    /(--.*$)|(\/\*.*?(?:\*\/|$))|('(?:[^']|'')*'?)|([A-Za-z_][\w$#@]*)|(\b\d+(?:\.\d+)?\b)/g;
const esc = s =>
    s.replace(/[&<>]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;'}[c]));
const span = (cls, s) => '<span class="' + cls + '">' + esc(s) + '</span>';
function highlightLine(line, state) {
  let out = '', rest = line;
  if (state.block) {
    const end = rest.indexOf('*/');
    if (end < 0) return span('tc', rest);
    out = span('tc', rest.slice(0, end + 2));
    rest = rest.slice(end + 2);
    state.block = false;
  }
  let pos = 0;
  rest.replace(TOKEN, (tok, lc, bc, str, word, num, at) => {
    out += esc(rest.slice(pos, at));
    if (lc)
      out += span('tc', tok);
    else if (bc) {
      out += span('tc', tok);
      if (!tok.endsWith('*/')) state.block = true;
    } else if (str)
      out += span('ts', tok);
    else if (word)
      out += KEYWORDS.has(tok.toUpperCase()) ? span('tk', tok) : esc(tok);
    else
      out += span('tn', tok);
    pos = at + tok.length;
    return tok;
  });
  return out + esc(rest.slice(pos));
}
function highlight(root) {
  $$('table.code:not([data-hl])', root).forEach(table => {
    const state = {block: false};
    $$('.lc > .src', table).forEach(el => {
      el.innerHTML = highlightLine(el.textContent, state);
    });
    table.dataset.hl = '1';
  });
}

// Object grid: search, filters, drawers, sorting.
const rows = $$('#grid tbody tr.obj');
const q = $('#f-search'), fType = $('#f-type'), fStatus = $('#f-status'),
      fSize = $('#f-size');
const drawerOf = r => document.getElementById('d-' + r.dataset.id);
function setOpen(r, open) {
  drawerOf(r).hidden = !open;
  r.classList.toggle('open', open);
  $('.view', r).textContent = open ? 'Hide Details' : 'View Details';
  if (open) highlight(drawerOf(r));
}
function apply() {
  const term = q.value.trim().toLowerCase();
  let shown = 0;
  rows.forEach(r => {
    const ok = (!term || r.dataset.search.includes(term) ||
                r.dataset.schema.includes(term)) &&
        (!fType.value || r.dataset.type === fType.value) &&
        (!fStatus.value || r.dataset.status === fStatus.value) &&
        (!fSize.value || r.dataset.size === fSize.value);
    r.hidden = !ok;
    if (!ok)
      setOpen(r, false);
    else
      shown++;
  });
  $('#f-count').textContent = shown + ' of ' + rows.length + ' objects';
  $('#grid-empty').hidden = shown > 0;
}
[q, fType, fStatus, fSize].forEach(el => el.addEventListener('input', apply));
rows.forEach(
    r =>
        $('.view',
          r).addEventListener('click', () => setOpen(r, drawerOf(r).hidden)));
$('#expand-all').addEventListener('click', () => rows.forEach(r => {
  if (!r.hidden) setOpen(r, true);
}));
$('#collapse-all')
    .addEventListener('click', () => rows.forEach(r => setOpen(r, false)));

$$('a[data-obj]').forEach(a => a.addEventListener('click', ev => {
  ev.preventDefault();
  const r = document.getElementById('obj-' + a.dataset.obj);
  if (!r) return;
  q.value = '';
  fType.value = '';
  fStatus.value = '';
  fSize.value = '';
  apply();
  setOpen(r, true);
  scrollToEl(r);
}));
$$('[data-filter-status]').forEach(el => el.addEventListener('click', ev => {
  ev.preventDefault();
  q.value = '';
  fType.value = '';
  fSize.value = '';
  fStatus.value = el.dataset.filterStatus;
  apply();
  scrollToEl(document.getElementById('dba'));
}));

$$('#grid th[data-sort]').forEach(th => th.addEventListener('click', () => {
  const key = th.dataset.sort, numeric = th.dataset.num === '1';
  const dir = th.classList.contains('asc') ? -1 : 1;
  $$('#grid th').forEach(h => h.classList.remove('asc', 'desc'));
  th.classList.add(dir === 1 ? 'asc' : 'desc');
  const tbody = $('#grid tbody');
  rows.slice()
      .sort((a, b) => {
        let x = a.dataset[key], y = b.dataset[key];
        if (numeric) {
          x = +x;
          y = +y;
        }
        return (x > y ? 1 : x < y ? -1 : 0) * dir;
      })
      .forEach(r => {
        tbody.appendChild(r);
        tbody.appendChild(drawerOf(r));
      });
}));

// Refactor tab: a click on an operation row expands its details.
const opDrawer = r => document.getElementById('op-d-' + r.dataset.opId);
function setOpOpen(r, open) {
  opDrawer(r).hidden = !open;
  r.classList.toggle('open', open);
  r.setAttribute('aria-expanded', open);
}
$$('#ops tr.op').forEach(r => {
  r.addEventListener('click', () => setOpOpen(r, opDrawer(r).hidden));
  r.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault();
      setOpOpen(r, opDrawer(r).hidden);
    }
  });
});
$$('a[data-op]').forEach(a => a.addEventListener('click', ev => {
  ev.preventDefault();
  const r = document.getElementById('op-' + a.dataset.op);
  if (!r) return;
  setOpOpen(r, true);
  scrollToEl(r);
}));

// Copy to clipboard (code panes copy the code without RCC annotations).
function fallbackCopy(text) {
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch (e) {
  }
  ta.remove();
  return ok;
}
function flash(btn, text) {
  const old = btn.innerHTML;
  btn.textContent = text;
  setTimeout(() => {
    btn.innerHTML = old;
  }, 1400);
}
$$('button[data-copy]').forEach(btn => btn.addEventListener('click', () => {
  const el = document.getElementById(btn.dataset.copy);
  let text;
  if (el.tagName === 'TABLE') {
    text = $$('tr:not(.virtual) td.lc', el)
               .map(td => {
                 const c = td.cloneNode(true);
                 $$('.ann', c).forEach(x => x.remove());
                 return c.textContent;
               })
               .join('\n');
  } else {
    text = el.textContent;
  }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(
        () => flash(btn, 'Copied'),
        () => flash(btn, fallbackCopy(text) ? 'Copied' : 'Copy failed'));
  } else {
    flash(btn, fallbackCopy(text) ? 'Copied' : 'Copy failed');
  }
}));

// Print: expand every drawer and accordion, then restore.
let saved = null;
window.addEventListener('beforeprint', () => {
  saved = {
    rows: rows.map(r => r.hidden),
    drawers: rows.map(r => drawerOf(r).hidden),
    details: $$('details').map(d => d.open)
  };
  rows.forEach(r => {
    r.hidden = false;
    drawerOf(r).hidden = false;
  });
  $$('details').forEach(d => {
    d.open = true;
  });
  highlight(document);
});
window.addEventListener('afterprint', () => {
  if (!saved) return;
  rows.forEach((r, i) => {
    r.hidden = saved.rows[i];
    drawerOf(r).hidden = saved.drawers[i];
  });
  $$('details').forEach((d, i) => {
    d.open = saved.details[i];
  });
});
const printBtn = $('#print');
if (printBtn) printBtn.addEventListener('click', () => window.print());

apply();
})();
