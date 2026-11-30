/* auto -> light -> dark -> auto. Loaded in <head> so the page never flashes
   the wrong theme; the button, if the page has one, is wired on load. */
(function () {
  const KEY = "portal_theme";
  // Lucide: contrast, sun, moon.
  const svg = d => `<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const THEMES = [
    ["auto", "אוטומטי", svg('<circle cx="12" cy="12" r="10"/><path d="M12 18a6 6 0 0 0 0-12v12z"/>')],
    ["light", "בהיר", svg('<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>')],
    ["dark", "כהה", svg('<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>')]];
  const get = () => { try { return localStorage.getItem(KEY) || "auto"; } catch (e) { return "auto"; } };
  function apply() {
    const t = get(), el = document.documentElement;
    if (t === "auto") delete el.dataset.theme; else el.dataset.theme = t;
    const b = document.getElementById("theme");
    if (b) { const x = THEMES.find(x => x[0] === t) || THEMES[0]; b.innerHTML = `${x[2]}<span>${x[1]}</span>`; }
  }
  apply();
  addEventListener("DOMContentLoaded", () => {
    const b = document.getElementById("theme");
    if (!b) return;
    b.onclick = () => {
      const i = THEMES.findIndex(x => x[0] === get());
      try { localStorage.setItem(KEY, THEMES[(i + 1) % THEMES.length][0]); } catch (e) {}
      apply();
    };
    apply();
  });
})();
