// Read youtube.com/feed/history into the scrape JSON that `yanger history-add --from-json`
// takes. Paste this whole file into the Chrome extension's javascript_tool, on the history
// page, after setting DAYS and MAX_VIDEOS on the next line. It only reads and scrolls.
// Both are parameters, not top-level consts, so the script can run twice on one page.
await (async (DAYS = 7, MAX_VIDEOS = 400) => {
  const pad = n => String(n).padStart(2, '0');
  const now = new Date();
  const off = -now.getTimezoneOffset();
  const scrapedAt = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}T` +
    `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}` +
    `${off >= 0 ? '+' : '-'}${pad(Math.floor(Math.abs(off) / 60))}:${pad(Math.abs(off) % 60)}`;
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const cutoff = new Date(today); cutoff.setDate(cutoff.getDate() - DAYS);

  // For stopping only; browser_history.resolve_day_label is the parser of record.
  const WEEK = ['sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday'];
  const MON = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
  const dayOf = label => {
    const t = label.trim().toLowerCase().replace(/\s+/g, ' ');
    const d = new Date(today);
    if (t === 'today') return d;
    if (t === 'yesterday') { d.setDate(d.getDate() - 1); return d; }
    if (WEEK.includes(t)) { d.setDate(d.getDate() - (((d.getDay() - WEEK.indexOf(t)) % 7 + 7) % 7 || 7)); return d; }
    const m = t.match(/^([a-z]+)\.? (\d{1,2})(?:, (\d{4}))?$/);
    if (m && MON.includes(m[1].slice(0, 3))) {
      const g = new Date(m[3] ? +m[3] : today.getFullYear(), MON.indexOf(m[1].slice(0, 3)), +m[2]);
      if (!m[3] && g > today) g.setFullYear(g.getFullYear() - 1);
      return g;
    }
    return null;   // unknown heading: keep it; history-add will refuse the whole scrape
  };

  const read = () => {
    const sections = [];
    let videos = 0;
    for (const s of document.querySelectorAll('ytd-item-section-renderer')) {
      const label = (s.querySelector('#header')?.innerText || '').trim();
      const shorts = new Set([...s.querySelectorAll('a[href^="/shorts/"]')]
        .map(a => a.getAttribute('href'))).size;
      const list = [];
      for (const c of s.querySelectorAll(':scope #contents > yt-lockup-view-model')) {
        const a = c.querySelector('a[href*="/watch?v="]');
        const id = ((a && a.getAttribute('href').match(/[?&]v=([A-Za-z0-9_-]{11})/)) || [])[1];
        const row = c.querySelector('yt-content-metadata-view-model > div');
        const channel = row ? [...row.querySelectorAll(':scope > span')]
          .map(x => x.innerText.trim()).find(Boolean) : null;
        list.push({video_id: id || null, title: (c.querySelector('h3')?.innerText || '').trim(),
                   channel: channel || ''});
      }
      if (label || list.length) sections.push({label, shorts, videos: list});
      videos += list.length;
    }
    return {sections, videos};
  };

  let page = read(), stopped = null, stall = 0;
  while (!stopped) {
    const last = page.sections.at(-1);
    const lastDay = last && dayOf(last.label);
    if (lastDay && lastDay < cutoff) stopped = `reached a day before the ${DAYS}-day window`;
    else if (page.videos >= MAX_VIDEOS) stopped = `reached MAX_VIDEOS (${MAX_VIDEOS})`;
    else if (stall >= 4) stopped = 'the page stopped loading more (end of history?)';
    if (stopped) break;
    window.scrollTo(0, document.documentElement.scrollHeight);
    await new Promise(r => setTimeout(r, 1500));
    const next = read();
    stall = next.videos > page.videos ? 0 : stall + 1;
    page = next;
  }
  // Drop days older than the window, so the import covers exactly what was asked.
  const kept = page.sections.filter(s => { const d = dayOf(s.label); return !d || d >= cutoff; });
  const videos = kept.reduce((n, s) => n + s.videos.length, 0);
  // The tool truncates long results: keep the JSON in the page, return a summary, and
  // read the JSON back in slices of window.__yangerHistoryScrape.
  window.__yangerHistoryScrape = JSON.stringify({
    scraped_at: scrapedAt,
    sections: kept,
    shorts_skipped: kept.reduce((n, s) => n + s.shorts, 0),
    stopped_because: stopped,
    videos,
  });
  return {stopped_because: stopped, videos, chars: window.__yangerHistoryScrape.length,
          days: kept.map(s => `${s.label}: ${s.videos.length}`),
          missing_ids: kept.reduce((n, s) => n + s.videos.filter(v => !v.video_id).length, 0)};
})();
