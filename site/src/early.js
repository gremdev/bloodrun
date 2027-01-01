// Runs before the first paint: the saved theme must be there from the start.
document.documentElement.classList.add('js');
try { const t = localStorage.getItem('theme'); if (t === 'dark' || t === 'light') document.documentElement.dataset.theme = t; } catch {}

// The light and dark button, on every page
document.addEventListener('click', e => {
  if (!e.target.closest('.th')) return;
  const root = document.documentElement, now = root.dataset.theme || (matchMedia('(prefers-color-scheme:dark)').matches ? 'dark' : 'light');
  root.dataset.theme = now === 'dark' ? 'light' : 'dark';
  try { localStorage.setItem('theme', root.dataset.theme); } catch {}
});
