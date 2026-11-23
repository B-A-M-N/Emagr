// Application wiring: one SSE stream drives every panel; no polling by default.
import { api, fileDataUrl } from './api.js';
import { connectEvents } from './events.js';
import { state, subscribe, changed, notice, activeRevision, restoreDrafts, saveDrafts } from './state.js';
import { CanvasEditor } from './canvas.js';
import { renderDrafts, renderSavedAnnotations, stageDraft } from './annotations.js';
import { renderRevisions, openCompare } from './revisions.js';
import { renderJobs } from './queue.js';

const $ = id => document.getElementById(id);
const editor = new CanvasEditor({
  stage: $('stage'), canvas: $('view'),
  onChange: reason => {
    if (reason === 'selection' || reason === 'undo') state.editing.dirty = editor.selected;
    if (reason === 'clear') state.editing.dirty = false;
    if (reason === 'image-loaded') {
      state.editing.dirty = false;
      state.editing.pendingRevision = null;
    }
    $('zoomLabel').textContent = `${Math.round(editor.view.zoom * 100)}%`;
    $('selectionState').textContent = editor.selected ? 'Selection ready' : 'No selection';
    $('undo').disabled = !editor.undoStack.length;
    $('redo').disabled = !editor.redoStack.length;
  },
});

let loadedRevisionUrl = null;
let refreshGeneration = 0;
let refreshTimer = null;

function applyArtifact() {
  const artifact = state.artifact;
  if (!artifact) { $('empty').hidden = false; $('view').hidden = true; return; }
  const revision = activeRevision();
  if (!revision) return;
  $('empty').hidden = true;
  $('view').hidden = false;
  if (loadedRevisionUrl !== revision.url) {
    if (state.editing.dirty) {
      state.editing.pendingRevision = revision;
      $('newRevisionBanner').hidden = false;
      return;
    }
    loadedRevisionUrl = revision.url;
    editor.setImage(revision.url);
  }
  editor.setOverlays(state.annotations);
}

function render() {
  const library = $('library');
  library.replaceChildren();
  state.artifacts.forEach(item => {
    const button = document.createElement('button');
    button.className = 'artifact' + (item.id === state.currentId ? ' active' : '');
    const image = document.createElement('img');
    image.src = item.url;
    image.alt = '';
    const label = document.createElement('span');
    label.className = 'name';
    label.textContent = (item.prompt || 'Imported image').slice(0, 60);
    button.append(image, label);
    button.onclick = () => chooseArtifact(item.id);
    library.append(button);
  });
  $('artifactCount').textContent = `(${state.artifacts.length})`;

  const artifact = state.artifact;
  $('imageTitle').textContent = artifact ? (artifact.prompt || 'Imported image') : 'Choose an artifact';
  const revision = activeRevision();
  const isBranch = artifact && revision && artifact.branch_head_revision_id === revision.id &&
    revision.id !== artifact.accepted_revision_id;
  $('revisionLabel').textContent = artifact && revision
    ? `revision ${revision.number} · ${isBranch ? 'branch head' : revision.status} · ${artifact.id.slice(0, 12)}`
    : 'No revision';
  $('provider').textContent = state.providers.map(p => `${p.provider_id} (${p.configured ? 'ready' : 'unconfigured'})`).join(', ') || 'none';
  $('status').textContent = state.status;
  const pill = $('streamState');
  pill.textContent = `stream ${state.stream}`;
  pill.className = `pill ${state.stream === 'on' ? 'on' : 'off'}`;

  applyArtifact();
  renderDrafts($('drafts'), index => {
    state.drafts.splice(index, 1);
    changed('draft-removed');
  });
  renderSavedAnnotations($('annotations'), annotation => {
    const geometry = annotation.geometry || {};
    $('selectionState').textContent = geometry.bbox
      ? `Comment at ${geometry.bbox.slice(0, 2).map(v => v.toFixed(3)).join(', ')}`
      : `Comment ${annotation.id.slice(0, 8)}`;
  });
  renderRevisions($('revisions'), id => openCompare($('compareModal'), state.compareLeft, id));
  renderJobs($('jobs'));
  $('newRevisionBanner').hidden = !state.editing.pendingRevision;
}

subscribe(render);

async function fetchArtifact(id) {
  const [artifact, annotations] = await Promise.all([
    api(`/v1/artifacts/${id}`),
    api(`/v1/artifacts/${id}/annotations`),
  ]);
  state.artifact = artifact;
  state.annotations = annotations.annotations;
}

async function refresh() {
  const generation = ++refreshGeneration;
  try {
    const [listing, jobs, providers] = await Promise.all([
      api('/v1/artifacts'), api('/v1/jobs'), api('/v1/providers'),
    ]);
    if (generation !== refreshGeneration) return;  // a stale response must not win
    state.artifacts = listing.artifacts;
    state.jobs = jobs.jobs;
    state.providers = providers.providers;
    if (!state.currentId && state.artifacts.length) state.currentId = state.artifacts[0].id;
    if (state.currentId) {
      const [artifact, annotations] = await Promise.all([
        api(`/v1/artifacts/${state.currentId}`),
        api(`/v1/artifacts/${state.currentId}/annotations`),
      ]);
      if (generation !== refreshGeneration) return;
      state.artifact = artifact;
      state.annotations = annotations.annotations;
    }
    changed('refresh');
  } catch (error) { if (generation === refreshGeneration) notice(error.message); }
}

function requestRefresh() {
  if (refreshTimer) return;  // coalesce event bursts into one snapshot
  refreshTimer = setTimeout(() => { refreshTimer = null; refresh(); }, 40);
}

async function chooseArtifact(id, force = false) {
  if (state.currentId === id && !force) return;
  if (state.editing.dirty && !force) {
    notice('Unsaved selection retained — resolve it before switching artifacts');
    return;
  }
  state.currentId = id;
  state.drafts = [];
  loadedRevisionUrl = null;
  await fetchArtifact(id);
  restoreDrafts();
  changed('artifact-chosen');
}

function wireControls() {
  document.querySelectorAll('.tool').forEach(button => {
    button.onclick = () => {
      document.querySelectorAll('.tool').forEach(other => other.classList.toggle('primary', other === button));
      editor.setTool(button.dataset.tool);
    };
  });
  $('brushSize').oninput = event => editor.setBrush(event.target.value);
  $('undo').onclick = () => editor.undo();
  $('redo').onclick = () => editor.redo();
  $('clearMask').onclick = () => editor.clearMask();
  $('fit').onclick = () => editor.fit();
  $('actual').onclick = () => editor.actual();

  $('addDraft').onclick = () => {
    const comment = $('comment').value.trim();
    if (!comment || !editor.selected) { notice('Select a region and enter an instruction first'); return; }
    if (stageDraft({ kind: editor.tool, mask: editor.exportMask(), comment })) {
      $('comment').value = '';
      editor.clearMask();
      notice('Note staged');
    }
  };
  $('discard').onclick = () => { state.drafts = []; editor.clearMask(); changed('discard'); };
  $('submit').onclick = async () => {
    const artifact = state.artifact;
    if (!artifact || !state.drafts.length) return;
    const button = $('submit');
    button.disabled = true;
    try {
      const saved = await api(`/v1/artifacts/${artifact.id}/annotations`, {
        revision: activeRevision().number,
        annotations: state.drafts.map(d => ({ comment: d.comment, kind: d.kind, mask_data_url: d.mask_data_url })),
      });
      await api(`/v1/artifacts/${artifact.id}/submissions`, {
        image_id: artifact.id, revision: activeRevision().number,
        annotation_ids: saved.annotations.map(a => a.id),
      });
      state.drafts = [];
      saveDrafts();
      notice('Review submitted');
      await refresh();
    } catch (error) { notice(error.message); }
    finally { button.disabled = false; }
  };

  $('upload').onchange = async event => {
    const file = event.target.files[0];
    if (!file) return;
    try {
      const created = await api('/v1/artifacts/import', { data_url: await fileDataUrl(file) });
      await refresh();
      await chooseArtifact(created.id, true);
    } catch (error) { notice(error.message); }
  };
  $('generate').onclick = async () => {
    const prompt = $('prompt').value.trim();
    if (!prompt) { notice('Enter a prompt'); return; }
    $('generate').disabled = true;
    try {
      const created = await api('/v1/artifacts/generate', { prompt });
      await refresh();
      await chooseArtifact(created.id, true);
    } catch (error) { notice(error.message); }
    finally { $('generate').disabled = false; }
  };

  $('switchRevision').onclick = async () => {
    const pending = state.editing.pendingRevision;
    state.editing.pendingRevision = null;
    await refresh();
    if (pending) { loadedRevisionUrl = pending.url; editor.setImage(pending.url); }
    changed('switch');
  };
  $('compareRevision').onclick = () => {
    const pending = state.editing.pendingRevision;
    if (pending && activeRevision()) openCompare($('compareModal'), activeRevision().id, pending.id);
  };
  $('dismissBanner').onclick = () => { state.editing.pendingRevision = null; changed('dismiss'); };
  window.addEventListener('emagr:review-candidate', event => {
    const { revisionId } = event.detail || {};
    if (!revisionId || !state.artifact || !activeRevision()) return;
    openCompare($('compareModal'), activeRevision().id, revisionId);
  });
  $('closeCompare').onclick = () => { $('compareModal').hidden = true; };

  window.addEventListener('keydown', event => {
    const typing = ['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName);
    if (typing) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') {
      event.preventDefault();
      event.shiftKey ? editor.redo() : editor.undo();
      return;
    }
    const keys = { p: 'pin', r: 'rect', b: 'brush', e: 'eraser', l: 'lasso' };
    if (keys[event.key.toLowerCase()]) {
      const tool = keys[event.key.toLowerCase()];
      document.querySelector(`.tool[data-tool="${tool}"]`)?.click();
    } else if (event.key === 'f') editor.fit();
    else if (event.key === '0') editor.actual();
    else if (event.key === '+' || event.key === '=') editor.zoomAt(1.2, window.innerWidth / 2, window.innerHeight / 2);
    else if (event.key === '-') editor.zoomAt(1 / 1.2, window.innerWidth / 2, window.innerHeight / 2);
    else if (event.key === ' ') { event.preventDefault(); editor.spaceDown = true; }
  });
  window.addEventListener('keyup', event => { if (event.key === ' ') editor.spaceDown = false; });
  window.addEventListener('resize', () => editor.render());
}

async function ensurePaired() {
  const response = await fetch('/v1/session', { credentials: 'same-origin' });
  const info = await response.json();
  if (info.authenticated) return true;
  const overlay = document.getElementById('pairing');
  const form = document.getElementById('pairingForm');
  const error = document.getElementById('pairingError');
  overlay.hidden = false;
  return new Promise(resolve => {
    form.onsubmit = async event => {
      event.preventDefault();
      error.textContent = '';
      const result = await fetch('/v1/session', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ owner_token: document.getElementById('ownerToken').value }),
      });
      if (result.ok) { overlay.hidden = true; resolve(true); }
      else { error.textContent = 'Owner credential was rejected.'; }
    };
  });
}

async function start() {
  window.__emagr = { editor, state };  // inspection hook for browser tests
  if (!await ensurePaired()) return;
  wireControls();
  await refresh();
  if (state.currentId) restoreDrafts();
  render();
  connectEvents({
    onEvent: (type) => {
      if (type === 'frontend.changed') window.location.reload();
      else requestRefresh();
    },
    onResync: () => requestRefresh(),
    onRefresh: () => requestRefresh(),
    onState: value => { state.stream = value; changed('stream'); },
  });
}

start();
