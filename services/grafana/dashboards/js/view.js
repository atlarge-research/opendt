// The dashboard ranges are shared by all panels. Live ranges roll with Grafana's clock. Replay presets use the
// simulated clock. Dates supplied in the URL or selected by zooming stay fixed until a preset is chosen again.
const address = context.grafana.locationService;
const time = context.element.querySelector('[data-time]');
const live = time.dataset.clockMode === 'observed';
const clock = Date.parse(time.dataset.displayTime) || Date.parse(time.dataset.time);
time.textContent = Number.isFinite(clock)
  ? new Date(clock).toISOString().slice(0, 16).replace('T', ' ') + ' UTC'
  : '';
const instant = (t) => Number(t) || Date.parse(t);
const rangeKey = (from, to) => `${instant(from)}_${instant(to)}`;
const range = (window) => {
  if (live) {
    const from = { week: 'now-7d', day: 'now-24h', hours: 'now-6h' }[window] ?? 'now-24h';
    return { from, to: 'now', odtReplayRange: null };
  }
  const hours = { day: 24, hours: 6 }[window];
  if (!hours || !Number.isFinite(clock)) return { ...week, odtReplayRange: null };
  const to = Math.ceil(clock / 3600000) * 3600000;
  const from = Math.max(to - hours * 3600000, new Date(week.from).getTime());
  const end = from + hours * 3600000;
  return { from, to: end, odtReplayRange: rangeKey(from, end) };
};
const shown = (key) => context.grafana.replaceVariables('$' + key);
context.element.querySelectorAll('[data-var]').forEach((choice) => {
  const { var: key, value } = choice.dataset;
  if (choice.tagName === 'SELECT') {
    choice.value = shown(key);
    choice.onchange = () => address.partial({ ['var-' + key]: choice.value });
  } else {
    choice.classList.toggle('on', shown(key) === value);
    choice.onclick = () => address.partial({ ['var-' + key]: value, ...(key === 'window' ? range(value) : {}) });
  }
});
const params = address.getSearchObject();
const { from, to, odtReplayRange } = params;
// Grafana writes the default range (the trace's week) into the address on load: no range the user chose
const wholeWeek = instant(from) === instant(week.from) && instant(to) === instant(week.to);
const explicitRange = ['from', 'to', 'time'].some((key) => key in params) && !wholeWeek;
// Remember the exact replay preset we set. A user zoom or dates in a plain link don't follow the replay clock.
const followsReplay = odtReplayRange === rangeKey(from, to);
const advance = followsReplay && (live || clock > instant(to));
const changes = {};
if (!('kiosk' in params)) changes.kiosk = true;
if ((live || Number.isFinite(clock)) && (!explicitRange || advance)) {
  Object.assign(changes, range(shown('window')));
}
if (Object.keys(changes).length) address.partial(changes, true);
// the Tutorial at the step last opened in this browser tab (step.js), not back at step 1, which would set the twin anew
const last = sessionStorage.getItem('opendt-step');
const tutorial = context.element.querySelector('[data-href^="/d/opendt-tutorial"]');
if (last && tutorial) tutorial.href += '&var-step=' + last;
// a live run has no Tutorial: its steps set the twin's hosts and zone, which are the cluster's
if (live && tutorial) tutorial.remove();
// ☀ or ☾, next to the twin's time: the other theme, kept in this browser (light and theme: grafana.js)
const toggle = context.element.querySelector('.theme');
toggle.textContent = light ? '☾' : '☀';
toggle.title = light ? 'Dark' : 'Light';
toggle.onclick = () => {
  localStorage.setItem('opendt-theme', light ? 'dark' : 'light');
  theme(light ? 'dark' : 'light');
};
