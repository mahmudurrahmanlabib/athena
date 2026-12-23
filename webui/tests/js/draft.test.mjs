// A draft card after "Save" (static/js/athena-draft.js): the revision Athena returns replaces what the card showed, so a
// warning the edit took out goes with it. Run with `node --test webui/tests/js/`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { afterSave } from '../../agentwebui/static/js/athena-draft.js';

const shown = {
  id: 'drf_1', revision: 1, body: 'Set memory limit, upload size', title: 'Reply to Ada', level_words: 'Needs a person',
  internal_list: 'Repeats an internal note word for word: Ticket note',
  internal_list_hint: 'Take that out, or approve only if the note may reach the customer.',
};

test('an edit that takes the note out drops the warning, whether Athena says null or leaves the key out', () => {
  for (const next of [{ id: 'drf_2', revision: 2, body: 'Try again', internal_list: null, internal_list_hint: null },
                      { id: 'drf_2', revision: 2, body: 'Try again' }]) {
    const card = afterSave(shown, next);
    assert.equal(card.internal_list, null);
    assert.equal(card.internal_list_hint, null);
    assert.equal(card.revision, 2);
    assert.equal(card.title, 'Reply to Ada'); // what only the approvals list sends stays
  }
});

test('an edit that keeps a list shows its new line and hint', () => {
  const next = { revision: 2, internal_list: 'Repeats a list from an internal note: Panel (a, b)', internal_list_hint: 'Check it.' };
  const card = afterSave(shown, next);
  assert.equal(card.internal_list, next.internal_list);
  assert.equal(card.internal_list_hint, 'Check it.');
});
