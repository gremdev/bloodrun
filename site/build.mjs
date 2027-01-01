// Builds bloodrun.dev into dist/. Node only, nothing to install.
//   node build.mjs           build
//   node build.mjs --serve   build, serve on http://localhost:4321, rebuild on change
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { markdown, escape, plain } from './markdown.mjs';

const SITE = 'https://bloodrun.dev';
const REPO = 'https://github.com/gremdev/bloodrun';

const HERE = import.meta.dirname, DIST = path.join(HERE, 'dist');
const read = (...p) => fs.readFileSync(path.join(HERE, ...p), 'utf8');

const GROUPS = [
  ['Start', ['install', 'quickstart', 'start', 'updating']],
  ['Everyday use', ['commands', 'keys', 'permissions', 'sessions', 'context', 'memory', 'notifications', 'themes']],
  ['Models', ['providers-and-models']],
  ['Agents', ['agents', 'accounts', 'subagents']],
  ['Add to it', ['skills', 'plugins', 'mcp', 'web', 'computer-use', 'editors']],
  ['Reference', ['settings', 'headless', 'troubleshooting']],
  ['About', ['privacy', 'tested', 'benchmarks', 'trademarks']],
];
// Pages that exist only here. All others come from the manual inside the app.
const SUMMARY = {
  install: 'Install Bloodrun on macOS or Linux with one command, or build it from source',
  quickstart: 'Pick a model, ask for a change and check it before you keep it',
  updating: 'Get a newer version, or remove Bloodrun and its data',
  'computer-use': 'Set up computer use, and what it can and cannot do',
  editors: 'Run Bloodrun as an ACP agent in your editor',
  privacy: 'What leaves your computer and what protects you',
  tested: 'What has been tried for real, and what has not',
  benchmarks: 'Size, start time and memory, with the method',
  trademarks: 'Names we mention, who owns them, and what we are not part of',
};
const TITLE = {
  start: 'How Bloodrun works', 'providers-and-models': 'Providers and models', mcp: 'MCP servers', headless: 'Scripts and CI',
  web: 'Web search', keys: 'Keyboard shortcuts', context: 'Context and cache', sessions: 'Chats and undo', themes: 'Themes and Zen', agents: 'Outside agents',
};

/** The manual, read from the Blood strings the app itself is built with. */
function manual() {
  const dir = path.join(HERE, '..', 'docs'), out = new Map();
  for (const f of fs.readdirSync(dir).filter(f => /^pages_.*\.blood$/.test(f)).sort()) {
    const s = fs.readFileSync(path.join(dir, f), 'utf8');
    for (const [, name, summary, text] of s.matchAll(/name: "([^"]+)",\s*summary: "([^"]+)",\s*text: """\n([\s\S]*?)"""/g))
      out.set(name, { summary, text: text.replaceAll('$$', '$').trim() });
  }
  return out;
}

function pages() {
  const all = manual();
  for (const [name, summary] of Object.entries(SUMMARY)) {
    if (all.has(name)) throw Error(`"${name}" is in the app's manual and in site/pages`);
    all.set(name, { summary, text: read('pages', name + '.md').trim() });
  }
  const order = GROUPS.flatMap(g => g[1]);
  const missing = [...all.keys()].filter(n => !order.includes(n)), gone = order.filter(n => !all.has(n));
  if (missing.length || gone.length) throw Error(`GROUPS is out of date. Not listed: ${missing.join(', ') || 'none'}. Listed but gone: ${gone.join(', ') || 'none'}`);
  for (const [n, p] of all) p.title = TITLE[n] ?? p.text.match(/^# (.*)/m)[1].replaceAll('`', '');
  return { all, order };
}

/** A page's summary and as much of its first lines as search results show. */
function describe(summary, intro) {
  const full = `${summary}. ${intro}`.trim();
  if (full.length <= 158) return full;
  const end = full.slice(0, 158).lastIndexOf('. ');
  return end > 90 ? full.slice(0, end + 1) : full.slice(0, 156).replace(/[\s,;:.]+\S*$/, '') + '…';
}

function build() {
  const { all, order } = pages();
  fs.rmSync(DIST, { recursive: true, force: true });
  fs.cpSync(path.join(HERE, 'public'), DIST, { recursive: true });

  const put = (file, text) => { const f = path.join(DIST, file); fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, text); };
  // Names carry a hash of the content, so hosts can cache them forever.
  const asset = (name, text) => {
    const [, base, ext] = name.match(/^(.*)(\.\w+)$/), url = `/assets/${base}.${createHash('sha256').update(text).digest('hex').slice(0, 10)}${ext}`;
    put(url, text); return url;
  };

  const face = '@font-face{font-family:Archivo;src:url(/fonts/archivo.woff2) format("woff2");font-weight:400 800;font-stretch:62% 125%;font-display:swap}\n';
  const screens = JSON.parse(read('data/screens.json'));
  const css = { home: asset('home.css', face + read('src/home.css') + '\n' + read('data/screens.css')), docs: asset('docs.css', face + read('src/docs.css')) };
  const early = asset('early.js', read('src/early.js'));
  const homeJs = asset('home.js', read('src/home.js').replace('/*SCREENS*/null', () => JSON.stringify(screens)));

  const csp = ["default-src 'none'", "script-src 'self'", "style-src 'self' 'unsafe-inline'", "font-src 'self'", "img-src 'self' data:", "media-src 'self'", "connect-src 'self'", "base-uri 'none'", "form-action 'none'"].join('; ');
  // For search engines. It is data, not a script, so the policy above allows it.
  const data = (...items) => `<script type="application/ld+json">${JSON.stringify({ '@context': 'https://schema.org', '@graph': items }).replaceAll('<', '\\u003c')}</script>`;
  const head = ({ title, desc, url, style, js, index = true, ld = '' }) => `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<title>${escape(title)}</title><meta name="description" content="${escape(desc)}">
${index ? `<link rel="canonical" href="${SITE}${url}"><meta property="og:url" content="${SITE}${url}">` : '<meta name="robots" content="noindex">'}
<meta property="og:type" content="website"><meta property="og:site_name" content="Bloodrun"><meta property="og:title" content="${escape(title)}"><meta property="og:description" content="${escape(desc)}"><meta property="og:image" content="${SITE}/og.png"><meta property="og:image:width" content="1200"><meta property="og:image:height" content="630"><meta property="og:image:alt" content="Bloodrun. A coding agent that can also run your other agents."><meta name="twitter:card" content="summary_large_image">
<link rel="icon" type="image/svg+xml" href="/favicon.svg"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="preload" href="/fonts/archivo.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="${style}"><script src="${early}"></script>${js ? `<script src="${js}" defer></script>` : ''}${ld}</head>`;

  // Home
  const get = `<div class="get"><code>curl -fsSL ${SITE}/install.sh | sh</code><button type="button" data-copy>Copy</button></div>`;
  const home = read('src/home.html').replaceAll('{{GET}}', get).replaceAll('{{REPO}}', REPO)
    // Draw the first picture of every screen here, so the page is whole before the script runs.
    .replace(/<div class="scr"([^>]*)data-s="(\w+)"([^>]*)><\/div>/g, (_, a, key, b) => {
      const n = / data-w="56"/.test(b) ? 56 : 120, frames = screens.s[key][n].f, rows = frames[key === 'hero' ? 0 : frames.length - 1];
      const row = r => { const m = r.match(/^~(\d+)~/); return m ? `<div class="b${m[1]}">${r.slice(m[0].length)}</div>` : `<div>${r}</div>`; };
      return `<div class="scr" data-t="blood" style="--n:${n}"${a}data-s="${key}"${b}><div class="g" aria-hidden="true">${rows.map(i => row(screens.r[i])).join('')}</div></div>`;
    });
  put('index.html', head({ title: 'Bloodrun, a coding agent that can also run your other agents', desc: 'Bloodrun is a coding agent for your terminal. It also runs Claude Code, Antigravity, OpenCode and Pi, in the same window.', url: '/', style: css.home, js: homeJs, ld: data(
    { '@type': 'WebSite', name: 'Bloodrun', url: SITE + '/' },
    { '@type': 'SoftwareApplication', name: 'Bloodrun', url: SITE + '/', description: 'A coding agent for the terminal that also runs your other coding agents.', applicationCategory: 'DeveloperApplication', operatingSystem: 'macOS, Linux', image: SITE + '/og.png', sameAs: REPO, license: 'https://opensource.org/license/mit', offers: { '@type': 'Offer', price: '0', priceCurrency: 'USD' } },
    { '@type': 'VideoObject', name: 'Bloodrun in 42 seconds', description: 'Bloodrun fixes a failing test, runs Claude Code inside it and hands work to other agents.', thumbnailUrl: SITE + '/video/bloodrun.jpg', contentUrl: SITE + '/video/bloodrun.mp4', uploadDate: '2027-01-02T00:00:00+08:00', duration: 'PT42S' }) }) + `<body>\n${home}\n</body></html>\n`);

  // Docs
  const has = n => all.has(n), index = [], body = new Map();
  for (const n of order) {
    const r = markdown(all.get(n).text, { title: all.get(n).title, page: m => has(m) && { url: `/docs/${m}/`, title: all.get(m).title } });
    body.set(n, r);
    for (const s of r.sections) index.push({ p: all.get(n).title, h: s.title, u: `/docs/${n}/${s.id ? '#' + s.id : ''}`, t: s.text });
  }
  const search = asset('search.json', JSON.stringify(index));
  const docsJs = asset('docs.js', read('src/docs.js').replace('/*SEARCH*/', search));
  const nav = cur => GROUPS.map(([g, ns]) => `<section><h2>${g}</h2>${ns.map(n => `<a href="/docs/${n}/"${n === cur ? ' aria-current="page"' : ''}>${escape(all.get(n).title)}</a>`).join('')}</section>`).join('');
  const shell = (cur, main) => `<body>${read('src/docs-header.html').trim()}
<div class="wrap"><div class="side"><button type="button" id="menu" aria-expanded="false" aria-controls="nav">All pages</button><nav id="nav" aria-label="Docs">${nav(cur)}</nav></div><main>${main}</main></div></body></html>\n`;
  order.forEach((n, i) => {
    const p = all.get(n), r = body.get(n), link = (m, cls, word) => m ? `<a class="${cls}" href="/docs/${m}/"><span>${word}</span>${escape(all.get(m).title)}</a>` : '<i></i>';
    const toc = r.sections.filter(s => s.id);
    put(`docs/${n}/index.html`, head({ title: `${p.title} · Bloodrun docs`, desc: describe(p.summary, r.sections[0].text), url: `/docs/${n}/`, style: css.docs, js: docsJs, ld: data({ '@type': 'BreadcrumbList', itemListElement: [['Bloodrun', '/'], ['Docs', '/docs/'], [p.title, `/docs/${n}/`]].map(([name, u], k) => ({ '@type': 'ListItem', position: k + 1, name, item: SITE + u })) }) })
      + shell(n, `<article><div class="bd"><div class="acts"><a class="mdb" href="/docs/${n}.md">Markdown</a><button type="button" class="mdb" data-md="/docs/${n}.md">Copy page</button></div>${r.html}<footer class="pn">${link(order[i - 1], 'l', 'Previous')}${link(order[i + 1], 'r', 'Next')}</footer></div><nav class="toc" aria-label="On this page">${toc.length ? '<h2>On this page</h2>' + toc.map(s => `<a href="#${s.id}">${escape(s.title)}</a>`).join('') : ''}</nav></article>`));
    put(`docs/${n}.md`, p.text + '\n');
  });
  put('docs/index.html', head({ title: 'Bloodrun docs', desc: 'How to install, use and extend Bloodrun, a coding agent for the terminal: first steps, commands, permissions, models, other agents, plugins and settings.', url: '/docs/', style: css.docs, js: docsJs })
    + shell('', `<article class="all"><div class="bd"><h1>Docs</h1><p>New here? Start with <a href="/docs/install/">Install</a>, then <a href="/docs/quickstart/">Your first task</a>. Most of these pages are also inside the app: type <code>/help</code>.</p>${GROUPS.map(([g, ns]) => `<h2>${g}</h2><dl>${ns.map(n => `<div><dt><a href="/docs/${n}/">${escape(all.get(n).title)}</a></dt><dd>${escape(all.get(n).summary)}</dd></div>`).join('')}</dl>`).join('')}</div></article>`));
  put('404.html', head({ title: 'Page not found · Bloodrun', desc: 'This page does not exist.', url: '/404.html', style: css.docs, js: docsJs, index: false })
    + shell('', `<article class="all"><div class="bd"><h1>This page does not exist</h1><p>It may have moved. Search above, or go to <a href="/docs/">all docs</a> or the <a href="/">home page</a>.</p></div></article>`));

  // For language models and search engines
  put('llms.txt', `# Bloodrun\n\n> A coding agent for the terminal. It reads, edits, runs and tests code with the model you choose, and also runs other coding agents: Claude Code, Antigravity, OpenCode and Pi. macOS and Linux. Early stage, and built with Blood, a language still in pre-alpha: expect changes between versions. An independent project, not affiliated with or endorsed by the products it names.\n`
    + GROUPS.map(([g, ns]) => `\n## ${g}\n\n${ns.map(n => `- [${all.get(n).title}](${SITE}/docs/${n}.md): ${all.get(n).summary}\n`).join('')}`).join(''));
  put('llms-full.txt', order.map(n => all.get(n).text).join('\n\n') + '\n');
  put('robots.txt', `User-agent: *\nAllow: /\n\nSitemap: ${SITE}/sitemap.xml\n`);
  put('sitemap.xml', `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${['/', '/docs/', ...order.map(n => `/docs/${n}/`)].map(u => `<url><loc>${SITE}${u}</loc></url>`).join('\n')}\n</urlset>\n`);
  checkLinks();
  console.log(`built ${order.length + 3} pages`);
}

/** Every link inside the site must lead to a file, and every #part to an id. */
function checkLinks() {
  const files = fs.readdirSync(DIST, { recursive: true }).filter(f => f.endsWith('.html')), bad = [];
  const ids = new Map(), text = f => fs.readFileSync(path.join(DIST, f), 'utf8');
  const idsOf = f => ids.get(f) ?? ids.set(f, new Set([...text(f).matchAll(/ id="([^"]+)"/g)].map(m => m[1]))).get(f);
  for (const f of files) for (const [, link] of text(f).matchAll(/ (?:href|src|poster|data-md)="([/#][^"]*)"/g)) {
    const [p, part] = link.split('#'), file = p ? (p.endsWith('/') ? p + 'index.html' : p).slice(1) : f;
    if (!fs.existsSync(path.join(DIST, file)) || (part && !idsOf(file).has(part))) bad.push(`${f}: ${link}`);
  }
  if (!fs.existsSync(path.join(DIST, 'og.png'))) bad.push('every page: /og.png');
  if (bad.length) throw Error('Broken links:\n' + [...new Set(bad)].join('\n'));
}

function serve() {
  const TYPE = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg', '.mp4': 'video/mp4', '.woff2': 'font/woff2', '.xml': 'application/xml' };
  http.createServer((q, r) => {
    let p; try { p = decodeURIComponent(new URL(q.url, 'http://x').pathname); } catch { p = '/404.html'; }
    let f = path.join(DIST, p), code = 200;
    if (f.startsWith(DIST + path.sep) && fs.existsSync(f) && fs.statSync(f).isDirectory()) {
      if (!p.endsWith('/')) { r.writeHead(301, { location: p + '/' }); return r.end(); }
      f = path.join(f, 'index.html');
    }
    if (!f.startsWith(DIST + path.sep) || !fs.existsSync(f)) { f = path.join(DIST, '404.html'); code = 404; }
    // A rebuild may have just removed the file.
    let body; try { body = fs.readFileSync(f); } catch { r.writeHead(503, { 'retry-after': '1' }); return r.end('Rebuilding'); }
    const type = TYPE[path.extname(f)] ?? 'text/plain', head = { 'content-type': /^(image|video)/.test(type) ? type : type + '; charset=utf-8', 'cache-control': 'no-store', 'accept-ranges': 'bytes' };
    // Safari plays a video only from a server that can send parts of it.
    const part = code === 200 && q.headers.range?.match(/^bytes=(\d+)-(\d*)$/), from = +part?.[1], to = Math.min(+part?.[2] || Infinity, body.length - 1);
    if (part && from <= to) { r.writeHead(206, { ...head, 'content-range': `bytes ${from}-${to}/${body.length}` }); return r.end(body.subarray(from, to + 1)); }
    r.writeHead(code, head); r.end(body);
  }).listen(4321, '127.0.0.1', () => console.log('http://localhost:4321'));
  // In a new process, so changes to this file and markdown.mjs count too.
  let t; const again = (_, f) => { if (f?.startsWith('dist')) return; clearTimeout(t); t = setTimeout(() => spawn(process.execPath, [path.join(HERE, 'build.mjs')], { stdio: 'inherit' }), 150); };
  fs.watch(HERE, { recursive: true }, again); fs.watch(path.join(HERE, '..', 'docs'), again);
}

build();
if (process.argv.includes('--serve')) serve();
