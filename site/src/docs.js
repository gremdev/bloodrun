const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)], root = document.documentElement;

// Menu on narrow windows
const menu = $('#menu');
menu.onclick = () => menu.setAttribute('aria-expanded', $('#nav').classList.toggle('open'));
const cur = $('.side [aria-current]'), side = $('.side');
if (cur && side.scrollHeight > side.clientHeight) side.scrollTop = cur.offsetTop - side.clientHeight / 2;

// Theme
const dark = () => root.dataset.theme ? root.dataset.theme === 'dark' : matchMedia('(prefers-color-scheme:dark)').matches;
const label = () => $('#th').textContent = dark() ? 'Light' : 'Dark';
$('#th').onclick = () => { root.dataset.theme = dark() ? 'light' : 'dark'; try { localStorage.setItem('theme', root.dataset.theme); } catch {} label(); };
label();

// Copy buttons
async function copy(b, text) {
  const was = b.textContent;
  try { await navigator.clipboard.writeText(await text); b.textContent = 'Copied'; } catch { b.textContent = 'Could not copy'; }
  setTimeout(() => b.textContent = was, 1400);
}
document.addEventListener('click', e => {
  const b = e.target;
  if (b.matches('.cp')) copy(b, b.nextElementSibling.textContent);
  if (b.dataset.md) copy(b, fetch(b.dataset.md).then(r => { if (!r.ok) throw Error(r.status); return r.text(); }));
  if (!b.closest('.find')) res.hidden = true;
});

// Search: one entry per section, loaded when the box is first used
const q = $('#q'), res = $('#res'), esc = s => s.replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
let index, sel = 0;
const load = () => index ??= fetch('/*SEARCH*/').then(r => r.json()).catch(() => { index = null; return []; });
async function find() {
  const ask = q.value, w = ask.toLowerCase().trim().split(/\s+/).filter(Boolean), all = await load();
  if (ask !== q.value) return;
  if (!w.length) { res.hidden = true; return; }
  const hits = all.map(e => {
    const H = (e.p + ' ' + e.h).toLowerCase(), T = e.t.toLowerCase(); let s = 0;
    for (const x of w) { const a = H.includes(x), b = T.includes(x); if (!a && !b) return [0, e]; s += (a ? 10 : 0) + (b ? 1 : 0) + (!e.h && a ? 4 : 0); }
    return [s, e];
  }).filter(x => x[0]).sort((a, b) => b[0] - a[0]).slice(0, 9);
  const any = new RegExp('(' + w.map(x => x.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')', 'gi');
  const mark = s => s.split(any).map((x, i) => i % 2 ? `<mark>${esc(x)}</mark>` : esc(x)).join('');
  sel = 0;
  res.innerHTML = hits.length ? hits.map(([, e], i) => {
    const k = Math.max(0, e.t.toLowerCase().indexOf(w[0]) - 30);
    return `<a href="${e.u}"${i ? '' : ' class="on"'}><b>${esc(e.p)}${e.h ? ' › ' + esc(e.h) : ''}</b><span>${mark(e.t.slice(k, k + 110))}</span></a>`;
  }).join('') : '<p>No page mentions that. Try one word, such as “undo”.</p>';
  res.hidden = false;
}
q.oninput = find; q.onfocus = find;
res.onclick = () => { res.hidden = true; q.blur(); };
q.onkeydown = e => {
  const l = $$('a', res);
  if (e.key === 'Escape') { res.hidden = true; q.blur(); }
  if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && l.length) {
    e.preventDefault(); l[sel]?.classList.remove('on'); sel = (sel + (e.key === 'ArrowDown' ? 1 : -1) + l.length) % l.length; l[sel].classList.add('on'); l[sel].scrollIntoView({ block: 'nearest' });
  }
  if (e.key === 'Enter') l[sel]?.click();
};
addEventListener('keydown', e => { if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); q.focus(); } });
