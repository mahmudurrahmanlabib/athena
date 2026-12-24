// The draft card in athena-kit.js (issue 178): when a draft's ticket controls change without a new revision (an Admin
// turned closing or tags on or off), the card takes in the new switches instead of keeping the old ones.
// Run with `node --test webui/tests/js/*.test.mjs`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const kit = readFileSync(new URL('../../agentwebui/static/js/athena-kit.js', import.meta.url), 'utf8');

test('the draft card follows a change to what its ticket controls allow, not only a new revision', () => {
  const effect = kit.match(/useEffect\(\(\) => \{\s*if \(draft\.revision === shown\.revision[\s\S]*?\}, \[([^\]]*)\]\);/);
  assert.ok(effect, 'the card has an effect that takes in a changed draft');
  const deps = effect[1].split(',').map((x) => x.trim());
  for (const field of ['draft.revision', 'draft.content_hash', 'draft.ticket_editable', 'draft.ticket_close_editable',
    'draft.ticket_tags_editable']) {
    assert.ok(deps.includes(field), `${field} is in the effect's dependencies: ${deps.join(', ')}`);
  }
});
