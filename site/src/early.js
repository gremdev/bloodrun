// Runs before the first paint: the saved theme must be there from the start.
document.documentElement.classList.add('js');
try { const t = localStorage.getItem('theme'); if (t === 'dark' || t === 'light') document.documentElement.dataset.theme = t; } catch {}
