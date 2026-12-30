// The chart of the overview, and the details of a question on both pages that list questions.
const details = document.getElementById('details');
let opener = null;

function openQuestion(id, from) {
  opener = from;
  htmx.ajax('GET', `/admin/api/questions/${id}`, {target: '#details', swap: 'innerHTML'}).then(() => document.getElementById('details-title')?.focus());
  for (const row of document.querySelectorAll('tr[data-question]')) row.classList.toggle('on', row.dataset.question === String(id));
}
function closeQuestion() {
  if (!details.childNodes.length) return;
  details.replaceChildren();
  document.querySelector('tr.on')?.classList.remove('on');
  if (opener?.isConnected) opener.focus();
}
document.addEventListener('click', event => {
  const row = event.target.closest('[data-question]');
  if (row) openQuestion(row.dataset.question, row.querySelector('button') || row);
  else if (event.target.closest('[data-close]')) closeQuestion();
  const again = event.target.closest('[data-ask-again]');
  // Not in the address, because addresses end up in logs.
  if (again) { sessionStorage.setItem('sauron-ask', again.dataset.askAgain); location.href = '/admin/playground'; }
});
document.addEventListener('keydown', event => { if (event.key === 'Escape') closeQuestion(); });

// New numbers are fetched every minute, but never under the hands of someone who is reading.
window.idle = () => !document.hidden && !details.childNodes.length && !document.getElementById('numbers').matches(':hover, :focus-within');

const RESULTS = ['answered', 'gaps', 'no_answer', 'failed'], HOUR = 36e5, FULL_DAY = 24 * HOUR;
const HEIGHT = 250, LEFT = 50, BOTTOM = 24, TOP = 8, BARS = 120;

function mark(result, x, y, r) {
  if (result === 'answered') return `<circle class="m-ok edge" cx="${x}" cy="${y}" r="${r}"/>`;
  if (result === 'gaps') return `<path class="m-gap edge" d="M${x} ${y - r - 1.2}l${r + 1.2} ${2 * r + .6}h${-2 * r - 2.4}z"/>`;
  if (result === 'no_answer') return `<circle class="m-none edge" cx="${x}" cy="${y}" r="${r - .8}"/>`;
  if (result === 'failed') return `<path class="m-bad edge" d="M${x - r + .6} ${y - r + .6}l${2 * r - 1.2} ${2 * r - 1.2}m0 ${-2 * r + 1.2}l${-2 * r + 1.2} ${2 * r - 1.2}"/>`;
  return `<circle class="m-old edge" cx="${x}" cy="${y}" r="${r - 1}"/>`;
}
const length = seconds => {
  if (Math.round(seconds * 10) / 10 < 9.95) return `${seconds.toFixed(1)} s`;
  const whole = Math.round(seconds), rest = whole % 60;
  return whole < 60 ? `${whole} s` : `${Math.floor(whole / 60)} min${rest ? ` ${rest} s` : ''}`;
};
const moment = at => new Date(at).toLocaleString([], {weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'});

function drawChart() {
  const box = document.getElementById('plot'), source = document.getElementById('chart');
  if (!box || !source || !box.clientWidth) return;
  const {days, every, points, line, names} = JSON.parse(source.textContent);
  const width = box.clientWidth, now = Date.now(), start = now - days * FULL_DAY, long = line.length > 0;
  const x = at => LEFT + 8 + Math.max(0, Math.min(1, (at - start) / (now - start))) * (width - LEFT - 16);
  const highest = Math.max(10, ...points.map(p => p.seconds), ...line.map(p => p.high || 0));
  const step = [5, 10, 15, 30, 60, 120, 300, 600, 1200, 3600].find(s => highest / s <= 5) || Math.ceil(highest / 5 / 3600) * 3600;
  const most = Math.ceil(highest / step) * step, y = seconds => TOP + (1 - seconds / most) * (HEIGHT - TOP - BOTTOM);
  let drawn = '';
  for (let s = 0; s <= most; s += step) drawn += `<line class="rule" x1="${LEFT}" x2="${width}" y1="${y(s)}" y2="${y(s)}"/><text x="${LEFT - 8}" y="${y(s) + 4}" text-anchor="end">${!s ? 0 : step < 60 ? `${s} s` : `${s / 60} min`}</text>`;

  // Hours for one day, else days. Calendar steps, because a day can have 23 or 25 hours.
  const first = new Date(start), narrow = width < 560;
  if (days === 1) first.setHours(Math.ceil((first.getHours() + 1) / 4) * 4, 0, 0, 0); else { first.setHours(0, 0, 0, 0); first.setDate(first.getDate() + 1); }
  const next = date => days === 1 ? date.setHours(date.getHours() + (narrow ? 8 : 4)) : date.setDate(date.getDate() + ({7: 1, 30: 5, 90: 15}[days] || 15) * (narrow ? 2 : 1));
  for (const date = new Date(first); date < now; next(date)) {
    if (x(date) > width - 26) continue;
    const label = days === 1 ? date.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : date.toLocaleDateString([], days === 7 ? {weekday: 'short', day: 'numeric'} : {day: 'numeric', month: 'short'});
    drawn += `<text x="${x(date)}" y="${HEIGHT - 4}" text-anchor="middle">${label}</text>`;
  }

  let spots, height = HEIGHT;
  if (long) {
    const each = days * FULL_DAY / line.length, bar = Math.max(4, Math.min(24, (width - LEFT) / line.length - 4)), busiest = Math.max(...line.map(p => p.count), 1);
    height = HEIGHT + 172;
    spots = line.map(part => ({part, x: x(new Date(part.until) - each / 2), y: part.typical === null ? HEIGHT - BOTTOM : y(part.typical)})).filter(s => s.part.count);
    // Parts without an answer interrupt the line.
    const runs = [[]];
    for (const [n, part] of line.entries()) {
      if (part.typical === null) runs.push([]); else runs.at(-1).push({part, x: x(new Date(part.until) - each / 2)});
    }
    for (const run of runs.filter(r => r.length)) {
      drawn += `<path class="half" d="M${run.map(s => `${s.x} ${y(s.part.high)}`).join('L')}L${[...run].reverse().map(s => `${s.x} ${y(s.part.low)}`).join('L')}z"/><path class="typical" d="M${run.map(s => `${s.x} ${y(s.part.typical)}`).join('L')}${run.length === 1 ? 'h.01' : ''}"/>`;
    }
    drawn += `<text class="sub" x="0" y="${HEIGHT + 34}">Questions by result</text><line class="rule strong" x1="${LEFT}" x2="${width}" y1="${HEIGHT + 49 + BARS}" y2="${HEIGHT + 49 + BARS}"/><text x="${LEFT - 8}" y="${HEIGHT + 58}" text-anchor="end">${busiest}</text>`;
    for (const spot of spots) {
      let foot = HEIGHT + 48 + BARS;
      for (const result of RESULTS) {
        const tall = (spot.part.results[result] || 0) / busiest * BARS;
        if (tall) drawn += `<rect class="${result}" x="${spot.x - bar / 2}" y="${foot - tall + 1}" width="${bar}" height="${Math.max(1.5, tall - 2)}" rx="${Math.min(2, tall / 2)}"/>`;
        foot -= tall;
      }
    }
  } else {
    const order = ['older', 'asked_back', 'stopped', ...RESULTS], size = points.length > 150 ? 3.6 : 4.8;
    spots = points.map(point => ({point, x: x(new Date(point.at)), y: y(point.seconds)})).sort((a, b) => a.x - b.x);
    drawn += [...spots].sort((a, b) => order.indexOf(a.point.result) - order.indexOf(b.point.result)).map(s => mark(s.point.result, s.x, s.y, size)).join('');
  }
  box.innerHTML = `<svg viewBox="0 0 ${width} ${height}" height="${height}" tabindex="0" role="group" aria-label="${long ? `Typical answer time for each ${every}. Arrow keys move along the line. The table below has the numbers.` : `${points.length} questions by time and duration. Arrow keys move between them, Enter opens one.`}">${drawn}<g></g></svg><div class="tip" role="status" hidden></div>`;

  const svg = box.querySelector('svg'), ring = svg.querySelector('g:last-child'), tip = box.querySelector('.tip');
  let chosen = -1;
  const say = (kind, text, picture = '') => { const part = document.createElement(kind); part.innerHTML = picture; part.append(text); return part; };
  const symbol = result => `<svg class="mark" viewBox="0 0 12 12" aria-hidden="true">${mark(result, 6, 6, 4.5)}</svg>`;
  function show(n) {
    if (n === chosen) return;
    chosen = n;
    const spot = spots[n];
    tip.hidden = !spot;
    if (!spot) { ring.innerHTML = ''; return; }
    if (spot.point) {
      ring.innerHTML = `<circle class="ring" cx="${spot.x}" cy="${spot.y}" r="9.5"/>`;
      tip.replaceChildren(say('strong', length(spot.point.seconds)), spot.point.question, say('span', `${names[spot.point.result]}, ${moment(spot.point.at)}`, symbol(spot.point.result)));
    } else {
      const {part} = spot;
      ring.innerHTML = `<line class="rule strong" x1="${spot.x}" x2="${spot.x}" y1="${TOP}" y2="${height - 4}"/>${part.typical === null ? '' : mark('answered', spot.x, spot.y, 4.5)}`;
      tip.replaceChildren(say('strong', part.typical === null ? 'No answers' : length(part.typical)), part.typical === null ? '' : `Half between ${length(part.low)} and ${length(part.high)}`,
        say('span', `The ${every} until ${moment(part.until)}`), ...RESULTS.filter(r => part.results[r]).map(r => say('span', `${part.results[r]} ${names[r].toLowerCase()}`, symbol(r))));
    }
    tip.style.left = `${Math.max(0, spot.x + 264 > width ? spot.x - 264 : spot.x + 14)}px`;
    tip.style.top = `${Math.max(0, Math.min(height - tip.offsetHeight, spot.y - 34))}px`;
  }
  svg.onpointermove = event => {
    const at = svg.getBoundingClientRect(), dx = event.clientX - at.left, dy = event.clientY - at.top;
    let best = -1, nearest = long ? Infinity : 900;
    spots.forEach((spot, n) => { const far = (spot.x - dx) ** 2 + (long ? 0 : (spot.y - dy) ** 2); if (far < nearest) [nearest, best] = [far, n]; });
    show(best);
  };
  svg.onpointerleave = svg.onblur = () => show(-1);
  svg.onclick = () => { if (spots[chosen]?.point) openQuestion(spots[chosen].point.id, svg); };
  svg.onkeydown = event => {
    const move = {ArrowRight: 1, ArrowLeft: -1}[event.key];
    if (move) { event.preventDefault(); show(chosen < 0 ? (move > 0 ? 0 : spots.length - 1) : Math.max(0, Math.min(spots.length - 1, chosen + move))); }
    else if (event.key === 'Enter' && spots[chosen]?.point) openQuestion(spots[chosen].point.id, svg);
  };
}
drawChart();
document.addEventListener('htmx:afterSettle', event => { if (event.target.id === 'numbers' || event.detail.elt?.id === 'numbers') drawChart(); });
let drawnWidth = 0;
new ResizeObserver(([{contentRect}]) => { if (Math.abs(contentRect.width - drawnWidth) > 1) { drawnWidth = contentRect.width; requestAnimationFrame(drawChart); } }).observe(document.getElementById('page'));
