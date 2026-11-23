// Revision lineage UI: accept / reject / restore / branch / compare.
import { api } from './api.js';
import { state, changed, notice } from './state.js';

const el = tag => document.createElement(tag);

function action(label, handler) {
  const button = el('button');
  button.className = 'small';
  button.textContent = label;
  button.onclick = handler;
  return button;
}

export function renderRevisions(root, onCompare) {
  root.replaceChildren();
  const artifact = state.artifact;
  if (!artifact) { root.textContent = 'No artifact selected'; return; }
  for (const revision of [...artifact.revisions].reverse()) {
    const card = el('div');
    card.className = 'card';
    const head = el('div');
    head.className = 'head';
    const title = el('strong');
    title.textContent = `r${revision.number} · ${revision.status}`;
    const tag = el('span');
    tag.className = `tag ${revision.status}`;
    const onBranch = artifact.branch_head_revision_id === revision.id &&
      revision.id !== artifact.accepted_revision_id;
    tag.textContent = onBranch ? 'branch head' :
      (revision.id === artifact.accepted_revision_id ? 'current' : revision.status);
    head.append(title, tag);
    card.append(head);
    const detail = el('p');
    detail.className = 'muted';
    detail.textContent = [revision.provider_id, revision.model_id,
      revision.parent_revision_id ? `parent ${revision.parent_revision_id.slice(0, 8)}` : '']
      .filter(Boolean).join(' · ');
    card.append(detail);
    const buttons = el('div');
    buttons.className = 'row-buttons';
    if (revision.status === 'candidate') {
      buttons.append(action('Accept', async () => {
        try { await api(`/v1/revisions/${revision.id}/accept`, {}); notice('Candidate accepted'); }
        catch (error) { notice(error.message); }
      }));
      buttons.append(action('Reject', async () => {
        try { await api(`/v1/revisions/${revision.id}/reject`, {}); notice('Candidate rejected'); }
        catch (error) { notice(error.message); }
      }));
    }
    if (revision.id !== artifact.accepted_revision_id) {
      buttons.append(action('Restore', async () => {
        try { await api(`/v1/revisions/${revision.id}/restore`, {}); notice('Revision restored'); }
        catch (error) { notice(error.message); }
      }));
    }
    buttons.append(action('Branch', async () => {
      try {
        await api(`/v1/revisions/${revision.id}/branch`, {
          expected_head: artifact.branch_head_revision_id || artifact.accepted_revision_id,
        });
        notice('Branch created as candidate');
      } catch (error) { notice(error.message); }
    }));
    buttons.append(action('Compare', () => onCompare(revision.id)));
    card.append(buttons);
    root.append(card);
  }
}

export async function openCompare(modal, leftId, rightId) {
  if (!leftId) { state.compareLeft = rightId; notice('Left selected — choose a second revision'); return; }
  if (leftId === rightId) { notice('Choose a different revision'); return; }
  try {
    const result = await api(`/v1/revisions/${leftId}/compare/${rightId}`);
    document.getElementById('compareLeft').src = result.left.url;
    document.getElementById('compareRight').src = result.right.url;
    modal.hidden = false;
  } catch (error) { notice(error.message); }
  state.compareLeft = null;
  changed('compare');
}
