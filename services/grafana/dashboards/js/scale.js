// the in-vitro datacenter's decisions are made automatically, by a decider; a click opens the box larger, over
// the screen: the automation's state, to pause or resume it, then the operator's override: each worker as the
// cluster has it now, with its own change (cordon or uncordon it), one worker fewer or more as the rules pick it,
// and Reset all (uncordon every Ready but cordoned worker). An override always applies, and holds automation for a
// while, so it does not undo it. In a dry run, dc-vitro only logs the kubectl commands; either way it records
// each decision, with who made it, also a failure
const box = context.element.querySelector('.lever');
const mode = box.querySelector('[data-mode]');
css('opendt-lever', style);
const said = async (response) => {
  const body = await response.json();
  if (response.ok) return body;
  const { detail } = body;
  throw new Error(typeof detail === 'string' ? detail : detail.map((d) => d.msg).join('; '));
};
const ask = (path, body, method = 'POST') => fetch(api + path, body
  ? { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
  : undefined).then(said);
const clock = (iso) => new Date(iso).toISOString().slice(11, 19) + ' UTC';
// the automation as a person reads it, e.g., On, by queue-policy; Held until 20:15:00 UTC, after a manual change
const automation = ({ enabled, decider, held_until, cooling_until }) =>
  !enabled ? 'Paused: decisions are only manual'
    : (held_until ? 'Held until ' + clock(held_until) + ', after a manual change'
      : cooling_until ? 'Cooling down until ' + clock(cooling_until) + ', after a change'
        : 'On') + (decider ? ', by ' + decider : ', no decider in process (an external one decides through the API)');
// a worker as a row: its name, its state and jobs, and the change it takes
const state = ({ ready, schedulable, jobs }) =>
  (ready ? (schedulable ? 'Taking jobs' : 'Cordoned') : 'Not ready' + (schedulable ? '' : ', cordoned')) +
  ' · ' + (jobs ? jobs + (jobs === 1 ? ' job' : ' jobs') : 'idle');
const row = (worker) => '<div class="worker"><span>' + worker.name + '</span><small>' + state(worker) + '</small>' +
  '<button data-direction="' + (worker.schedulable ? 'down' : 'up') + '" data-node="' + worker.name + '">' +
  (worker.schedulable ? 'Cordon' : 'Uncordon') + '</button></div>';
// what a decision did, e.g., Cordoned cloud1, idle; Dry run: would cordon cloud1, idle; or why it did not
const outcome = (decision) => {
  const { action, node, reason, dry_run, error, confirmed, refused } = decision;
  if (refused) return [false, 'Refused: ' + refused];
  if (error) return [false, action + ' ' + (node || '') + ' failed: ' + error];
  if (!node) return [false, 'No worker to ' + action + ': ' + reason];
  if (confirmed === false) return [false, action + ' ' + node + ' ran, but the node is not ' + action + 'ed'];
  const done = dry_run ? 'Dry run: would ' + action : action[0].toUpperCase() + action.slice(1) + 'ed';
  return [true, done + ' ' + node + ', ' + reason];
};
const report = (decisions) => {
  const outcomes = decisions.map(outcome);
  const good = outcomes.filter(([ok]) => ok).map(([, text]) => text);
  outcomes.filter(([ok]) => !ok).forEach(([, text]) => warn(text));
  if (good.length) context.grafana.notifySuccess(['OpenDT', good.join('; ')]);
};
const open = () => {
  document.querySelector('.opendt-lever')?.remove();
  const dry = mode.dataset.mode !== 'Live';
  const { left, top, width } = (box.closest('section') ?? box).getBoundingClientRect();
  const big = document.createElement('div');
  big.className = 'opendt-lever';
  big.style.cssText = 'left: ' + (left + scrollX) + 'px; top: ' + (top + scrollY) + 'px; width: ' + Math.max(width, 380) + 'px';
  big.innerHTML =
    '<small>Automation</small><div class="worker"><span class="automation">Reading…</span>' +
    '<button class="switch" disabled>Pause</button></div>' +
    '<small class="hold">Manual override</small>' +
    '<section class="workers"><small>Reading the cluster…</small></section>' +
    '<small>One fewer: an idle worker, else the one with the fewest jobs (they run to the end)</small>' +
    '<div><button data-direction="down">− Cordon one</button></div>' +
    '<small>One more: an idle cordoned worker, else any cordoned one</small>' +
    '<div><button data-direction="up">+ Uncordon one</button></div>' +
    '<small>Every worker that is ready taking jobs again</small>' +
    '<div><button data-reset="all">Reset all</button></div>' +
    (dry ? '<small>Dry run: dc-vitro only logs the kubectl commands</small>' : '') +
    '<div><button class="cancel">Cancel</button></div>';
  const list = big.querySelector('.workers');
  const toggle = big.querySelector('.switch');
  const shown = (status) => {
    big.querySelector('.automation').textContent = automation(status);
    big.querySelector('.hold').textContent = 'Manual override: holds automation for ' + status.manual_hold_minutes + ' min';
    toggle.textContent = status.enabled ? 'Pause' : 'Resume';
    toggle.dataset.enabled = status.enabled;
    toggle.disabled = false;
  };
  ask('/api/scale/automation').then(shown)
    .catch((error) => (big.querySelector('.automation').textContent = error.message));
  ask('/api/workers')
    .then(({ data }) => (list.innerHTML = data.length ? data.map(row).join('') : '<small>No workers</small>'))
    .catch((error) => (list.innerHTML = '<small>' + error.message + '</small>'));
  const buttons = () => big.querySelectorAll('button[data-direction], button[data-reset], button.switch');
  big.onclick = async ({ target }) => {
    if (target.className === 'cancel') return big.remove();
    const { direction, node, reset } = target.dataset;
    const switching = target.classList.contains('switch');
    if (!(direction || reset || switching) || target.disabled) return;
    if (switching) {
      const enabled = target.dataset.enabled !== 'true';
      if (!confirm((enabled ? 'Resume' : 'Pause') + ' automated decisions?' + (enabled ? '' : ' Only manual ones apply then.'))) return;
      try {
        shown(await ask('/api/scale/automation', { enabled }, 'PUT'));
        context.grafana.notifySuccess(['OpenDT', 'Automation ' + (enabled ? 'resumed' : 'paused')]);
        context.grafana.refresh();
      } catch (error) {
        warn(error instanceof TypeError ? 'The twin did not answer; try again' : error.message);
      }
      return;
    }
    const what = reset
      ? 'Uncordon every worker that is ready but cordoned'
      : (direction === 'down' ? 'Cordon ' : 'Uncordon ') + (node || 'one worker');
    if (!confirm(what + '? A manual override, it holds automation.' + (dry ? ' Dry run: only logged.' : ''))) return;
    // one decision at a time: a second click would pick from the same state; the same id if it is sent again
    buttons().forEach((b) => (b.disabled = true));
    const decision = { action: reset ? 'reset' : direction, decider: 'operator', by: 'Manual', request_id: crypto.randomUUID?.() ?? Date.now() + '-' + Math.random().toString(36).slice(2) };
    if (node) decision.node = node;
    try {
      const { data } = await ask('/api/scale', decision);
      reset && !data.length ? context.grafana.notifySuccess(['OpenDT', 'Reset: no worker was cordoned']) : report(data);
      big.remove();
      context.grafana.refresh();
    } catch (error) {
      warn(error instanceof TypeError ? 'The twin did not answer; try again' : error.message);
      buttons().forEach((b) => (b.disabled = false));
      context.grafana.refresh();  // a failed change is recorded too, for the Decisions log
    }
  };
  document.body.append(big);
};
// before the status answers, the box has no values yet
if (mode) {
  box.onclick = ({ target }) => {
    if (!target.href) open();
  };
}
