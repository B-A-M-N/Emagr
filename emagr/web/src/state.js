// Single client-side state holder. Renderers subscribe to changes.
export const state = {
  artifacts: [], currentId: null, artifact: null, annotations: [],
  drafts: [], jobs: [], providers: [], editing: { dirty: false, pendingRevision: null },
  compareLeft: null, stream: 'off', status: 'Ready',
};

const listeners = new Set();

export function subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); }
export function changed(reason = '') { for (const fn of listeners) fn(state, reason); }
export function notice(message) { state.status = message; changed('status'); }

export function currentArtifact() { return state.artifacts.find(a => a.id === state.currentId) || null; }

export function activeRevision() {
  const artifact = state.artifact;
  if (!artifact) return null;
  const branchHead = artifact.branch_head_revision_id;
  return artifact.revisions.find(r => r.id === branchHead) ||
         artifact.revisions.find(r => r.id === artifact.accepted_revision_id) ||
         artifact.revisions.at(-1) || null;
}

function draftKey() {
  const revision = activeRevision();
  return `emagr.drafts.${state.currentId || 'none'}.${revision ? revision.number : 0}`;
}

export function restoreDrafts() {
  try {
    const saved = JSON.parse(localStorage.getItem(draftKey()) || 'null');
    if (saved && Array.isArray(saved.drafts)) state.drafts = saved.drafts;
    else state.drafts = [];
  } catch { state.drafts = []; }
}

export function saveDrafts() {
  try {
    localStorage.setItem(draftKey(), JSON.stringify({ drafts: state.drafts }));
  } catch { /* storage is best-effort */ }
}
