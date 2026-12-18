// the links as Grafana fills them in now (the time, the markers, ...), again at every refresh
const replayRange = context.grafana.locationService.getSearchObject().odtReplayRange;
context.element.querySelectorAll('[data-href]').forEach((link) => {
  link.href = context.grafana.replaceVariables(link.dataset.href);
  if (replayRange && link.dataset.href.includes('__url_time_range')) {
    const url = new URL(link.href);
    url.searchParams.set('odtReplayRange', replayRange);
    link.href = url.href;
  }
});
