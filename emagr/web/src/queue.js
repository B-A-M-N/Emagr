// Live job timeline. Only stage names are shown — no invented percentages.
import { state } from './state.js';

const STAGE = {
  queued: 'queued', reserved: 'queued', retry: 'queued', processing: 'generating',
  completed: 'ready', conflicted: 'error', failed: 'error', cancelled: 'cancelled',
};
const el = tag => document.createElement(tag);

export function renderJobs(root) {
  root.replaceChildren();
  if (!state.jobs.length) { root.textContent = 'No submissions'; return; }
  for (const job of [...state.jobs].reverse().slice(0, 30)) {
    const conflicted = job.error_code === 'branch_conflict';
    const card = el('div');
    card.className = 'card job';
    const head = el('div');
    head.className = 'head';
    const title = el('strong');
    title.textContent = `${job.id.slice(0, 8)} · ${conflicted ? 'conflict' : (STAGE[job.status] || job.status)}`;
    const tag = el('span');
    tag.className = `tag ${job.status}`;
    tag.textContent = job.execution_type || 'provider_edit';
    head.append(title, tag);
    card.append(head);
    const meta = el('p');
    meta.className = 'muted';
    meta.textContent = [job.assigned_agent_id ? `agent ${job.assigned_agent_id}` : null,
      job.assigned_provider_id ? `provider ${job.assigned_provider_id}` : null,
      job.error_code || null].filter(Boolean).join(' · ') ||
      `${job.annotation_ids.length} notes · attempt ${job.attempt}`;
    card.append(meta);
    if (conflicted && job.final_candidate_revision_id) {
      const review = el('button');
      review.textContent = 'Review detached candidate';
      review.onclick = () => window.dispatchEvent(new CustomEvent('emagr:review-candidate', {
        detail: { revisionId: job.final_candidate_revision_id, jobId: job.id },
      }));
      card.append(review);
    }
    root.append(card);
  }
}
