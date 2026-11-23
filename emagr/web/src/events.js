// EventSource is the primary update channel. We track the highest processed
// sequence ourselves and reconnect with ?after=<seq>; relying on the browser's
// internal Last-Event-ID across a manually rebuilt EventSource loses continuity.
const TYPES = [
  'artifact.created', 'artifact.updated', 'annotation.created', 'annotation.updated',
  'job.queued', 'job.claimed', 'job.started', 'job.progress', 'job.completed',
  'job.failed', 'job.cancelled', 'job.conflicted', 'revision.candidate', 'revision.accepted',
  'revision.rejected', 'frontend.changed',
];

export function connectEvents({ onEvent, onResync, onRefresh, onState }) {
  let source = null;
  let failures = 0;
  let retry = null;
  let fallback = null;
  let disposed = false;
  let lastSeq = 0;

  function observe(event) {
    const headerId = Number(event.lastEventId || 0);
    let data;
    try { data = JSON.parse(event.data); }
    catch { return null; }
    const seq = Number(data.seq || data.data?.seq || headerId || 0);
    if (seq > lastSeq) lastSeq = seq;
    return { seq, data };
  }

  function start() {
    if (disposed) return;
    onState('connecting');
    source = new EventSource(`/v1/events/stream?after=${lastSeq}`);
    source.onopen = () => {
      failures = 0;
      onState('on');
      if (fallback) { clearInterval(fallback); fallback = null; }
    };
    source.onerror = () => {
      onState('off');
      source.close();
      failures += 1;
      if (failures >= 2 && !fallback) fallback = setInterval(onRefresh, 5000);
      const delay = Math.min(15000, 500 * 2 ** Math.min(failures, 5));
      clearTimeout(retry);
      retry = setTimeout(start, delay);
    };
    source.addEventListener('resync', event => {
      observe(event);
      onResync();  // full snapshot; sequence dedupe prevents double UI effects
    });
    for (const type of TYPES) {
      source.addEventListener(type, event => {
        const previous = lastSeq;
        const parsed = observe(event);
        if (!parsed) { onResync(); return; }
        if (parsed.seq && parsed.seq <= previous) return;  // no duplicate effects
        onEvent(type, parsed.data);
      });
    }
  }

  start();
  return {
    get lastSeq() { return lastSeq; },
    stop() {
      disposed = true;
      clearTimeout(retry);
      if (fallback) clearInterval(fallback);
      if (source) source.close();
    },
  };
}
