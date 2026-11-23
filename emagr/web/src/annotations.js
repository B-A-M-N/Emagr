// Draft staging and saved-annotation inspector.
import { api } from './api.js';
import { state, changed, notice, saveDrafts } from './state.js';

const el = tag => document.createElement(tag);

export function renderDrafts(root, onRemove) {
  root.replaceChildren();
  state.drafts.forEach((draft, index) => {
    const card = el('div');
    card.className = 'card';
    const head = el('div');
    head.className = 'head';
    const title = el('strong');
    title.textContent = `#${index + 1} · ${draft.kind}`;
    const remove = el('button');
    remove.className = 'small';
    remove.textContent = 'Remove';
    remove.onclick = () => onRemove(index);
    head.append(title, remove);
    const text = el('p');
    text.textContent = draft.comment;
    card.append(head, text);
    card.onclick = () => notice(`Draft ${index + 1}: ${draft.comment}`);
    root.append(card);
  });
  if (!state.drafts.length) root.textContent = 'No notes yet';
  document.getElementById('draftCount').textContent = `(${state.drafts.length})`;
  document.getElementById('submit').disabled = !state.drafts.length || !state.artifact;
  saveDrafts();
}

export function renderSavedAnnotations(root, onSelect) {
  root.replaceChildren();
  if (!state.annotations.length) { root.textContent = 'No saved annotations'; return; }
  for (const annotation of state.annotations) {
    const card = el('div');
    card.className = 'card';
    const head = el('div');
    head.className = 'head';
    const label = el('strong');
    label.textContent = `${annotation.kind} · ${annotation.id.slice(0, 8)}`;
    const edit = el('button');
    edit.className = 'small';
    edit.textContent = 'Edit';
    const remove = el('button');
    remove.className = 'small';
    remove.textContent = 'Remove';
    head.append(label, edit, remove);
    const text = el('p');
    text.textContent = annotation.comment;
    card.append(head, text);
    card.onclick = () => onSelect(annotation);
    edit.onclick = event => {
      event.stopPropagation();
      if (card.querySelector('textarea')) return;
      const input = el('textarea');
      input.className = 'note-edit';
      input.value = annotation.comment;
      const save = el('button');
      save.className = 'small';
      save.textContent = 'Save';
      save.onclick = async attempt => {
        attempt.stopPropagation();
        try {
          await api(`/v1/annotations/${annotation.id}/update`, { comment: input.value });
          notice('Annotation updated');
        } catch (error) { notice(error.message); }
      };
      card.append(input, save);
    };
    remove.onclick = async event => {
      event.stopPropagation();
      try {
        await api(`/v1/annotations/${annotation.id}/delete`, {});
        notice('Annotation removed');
      } catch (error) { notice(error.message); }
    };
    root.append(card);
  }
}

export function stageDraft({ kind, mask, comment }) {
  if (!state.artifact) { notice('Choose an artifact first'); return false; }
  if (state.drafts.length >= 20) { notice('Maximum 20 notes per batch'); return false; }
  state.drafts.push({ kind, comment, mask_data_url: mask });
  changed('draft-added');
  return true;
}
