// The installed version, and whether a newer one has been published.
// The hub reports each collection's version (מערכת/version.txt) and the
// GitHub repository updates come from; the newest version is read straight
// from GitHub (raw.githubusercontent.com allows it from any page). Offline, or
// in a development checkout with no version, it stays quiet.
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const HOW = "כדי לעדכן או לעבור לגרסה אחרת: לסגור את התוכנה ולהפעיל את הקובץ \"עדכון\" שבתיקיית האוסף.";

async function newest(repo) {
  if (!repo) return null;
  try {
    const r = await fetch(`https://raw.githubusercontent.com/${repo}/main/VERSION?${Date.now()}`,
      { cache: "no-store" });
    return r.ok ? (await r.text()).trim() : null;
  } catch { return null; }
}

// Fills `el` with "גרסה X", plus a notice when a newer version exists.
// short: a compact badge (the viewer header); otherwise a full sentence.
export async function showVersion(el, version, repo, { short = false } = {}) {
  if (!el || !version) return;
  el.innerHTML = `<span class="ver-n">גרסה <bdi>${esc(version)}</bdi></span>`;
  el.title = HOW;
  const latest = await newest(repo);
  if (!latest || latest <= version) return;
  el.insertAdjacentHTML("beforeend", short
    ? ` <span class="ver-new" title="${esc(HOW)}">· יש גרסה חדשה</span>`
    : ` <span class="ver-new">· יש גרסה חדשה (<bdi>${esc(latest)}</bdi>). ${esc(HOW)}</span>`);
}
