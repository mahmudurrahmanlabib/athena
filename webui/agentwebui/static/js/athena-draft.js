// What a draft card shows after "Save" (athena-kit.js DraftCard). Athena answers an edit with the new revision; its
// warning keys say whether that revision still repeats an internal note, so a warning the edit took out goes with the
// old revision instead of staying on the card. Plain JavaScript (no imports), so the tests run it in node.

const WARNING = ['internal_list', 'internal_list_hint'];

// afterSave(shown, next): the card's fields after an edit. What only the approvals list sends (title, level words)
// stays; the warning comes from the new revision alone, null when it has none.
export function afterSave(shown, next) {
  const card = { ...shown, ...next };
  for (const key of WARNING) card[key] = next?.[key] ?? null;
  return card;
}
