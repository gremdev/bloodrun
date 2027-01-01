// The small part of Markdown that the manual uses: headings, paragraphs, lists,
// tables, code blocks, bold, code and links.
export const escape = s => s.replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
export const plain = s => s.replace(/\[([^\]]+)\]\([^)]+\)/g, '$1').replace(/[`*]/g, '');
const slug = s => plain(s).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
const ITEM = /^\s*([-*]|\d+\.) (.*)/;

/** `page(name)` gives { url, title } for a docs page, so "the `mcp` page" becomes a link. */
export function markdown(text, { title, page }) {
  const inline = t => {
    const codes = [];
    t = escape(t.replace(/`([^`]+)`/g, (_, c) => `\0${codes.push(c) - 1}\0`))
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/\[([^\]]+)\]\(((?:https?:\/)?\/[^)\s]+)\)/g, '<a href="$2">$1</a>');
    return t.replace(/\0(\d+)\0/g, (m, i, at) => {
      const c = codes[i], before = t.slice(0, at).toLowerCase(), after = t.slice(at + m.length);
      const p = (/^ (page|and)/.test(after) || before.endsWith('see ')) && page(c);
      return p ? `<a href="${p.url}">${escape(p.title)}</a>` : `<code>${escape(c)}</code>`;
    });
  };
  const L = text.split('\n'), out = [], sections = [{ id: '', title: '', text: '' }], used = new Set();
  const note = t => { const s = sections.at(-1); s.text += plain(t).replace(/\s+/g, ' ').trim() + ' '; };
  let i = 0;
  while (i < L.length) {
    const l = L[i]; let m;
    if (l.startsWith('```')) {
      const from = ++i; while (i < L.length && !L[i].startsWith('```')) i++;
      if (i === L.length) throw Error(`${title}: a code block never ends`);
      const code = L.slice(from, i++).join('\n'); sections.at(-1).text += code.replace(/\s+/g, ' ') + ' ';
      out.push(`<div class="code"><button class="cp" type="button">Copy</button><pre tabindex="0"><code>${escape(code)}</code></pre></div>`);
    } else if (m = l.match(/^(#{1,4}) (.*)/)) {
      const n = m[1].length; i++;
      if (n === 1) { out.push(`<h1>${escape(title)}</h1>`); continue; }
      let id = slug(m[2]); for (let k = 2; used.has(id); k++) id = slug(m[2]) + '-' + k; used.add(id);
      if (n === 2) sections.push({ id, title: plain(m[2]), text: '' }); else note(m[2]);
      out.push(`<h${n} id="${id}">${inline(m[2])}<a class="an" href="#${id}" aria-label="Link to this section">#</a></h${n}>`);
    } else if (l.startsWith('|')) {
      const rows = []; while (i < L.length && L[i].startsWith('|')) rows.push(L[i++].trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim()));
      const [h, , ...b] = rows; [h, ...b].forEach(r => note(r.join(' ')));
      out.push(`<div class="tb" tabindex="0"><table><thead><tr>${h.map(c => `<th>${inline(c)}</th>`).join('')}</tr></thead><tbody>${b.map(r => `<tr>${r.map(c => `<td>${inline(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);
    } else if (m = l.match(ITEM)) {
      const tag = /\d/.test(m[1]) ? 'ol' : 'ul', items = [];
      while (i < L.length && (m = L[i].match(ITEM))) { let t = m[2]; i++; while (i < L.length && /^  /.test(L[i]) && !ITEM.test(L[i])) t += ' ' + L[i++].trim(); items.push(t); note(t); }
      out.push(`<${tag}>${items.map(t => `<li>${inline(t)}</li>`).join('')}</${tag}>`);
    } else if (l.startsWith('>')) {
      // A warning card. A bold start works as its title.
      const p = ['']; while (i < L.length && L[i].startsWith('>')) { const t = L[i++].slice(1).trim(); if (t) p[p.length - 1] += (p.at(-1) && ' ') + t; else p.push(''); }
      p.forEach(note);
      out.push(`<aside class="note"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.500 22 20.500H2ZM12 10v4.500M12 17.500v.01"/></svg><div>${p.map(t => `<p>${inline(t)}</p>`).join('')}</div></aside>`);
    } else if (!l.trim()) i++;
    else {
      const p = [L[i++].trim()]; while (i < L.length && L[i].trim() && !/^(```|#|>|\||\s*[-*] |\d+\. )/.test(L[i])) p.push(L[i++].trim());
      const t = p.join(' '); note(t); out.push(`<p>${inline(t)}</p>`);
    }
  }
  return { html: out.join('\n'), sections };
}
