import assert from 'node:assert/strict';
import test from 'node:test';
import { compile, harness, elements, button, text } from './component-harness.mjs';

const { splitVariants, dealVariants, uniqueTexts } = compile('../src/lib/templateVariants.ts');

// A seeded generator, so a failure reproduces.
function seeded(seed) {
  let s = seed;
  return () => ((s = (s * 1664525 + 1013904223) % 4294967296) / 4294967296);
}

test('a template with no separator is one wording, as every template was before', () => {
  assert.deepEqual(splitVariants('{performer} on stage at {venue}. {date}.'),
    ['{performer} on stage at {venue}. {date}.']);
  assert.deepEqual(splitVariants(''), []);
  assert.deepEqual(splitVariants(null), []);
});

test('wordings are split on a dashed line, and keep their own line breaks', () => {
  const template = '{performer} at {venue}.\n---\n{performer}\n{venue} - {date}\n  ----  \n\n---\n{date}: {performer}';
  assert.deepEqual(splitVariants(template),
    ['{performer} at {venue}.', '{performer}\n{venue} - {date}', '{date}: {performer}']);
  // A dash inside a sentence is punctuation, not a separator.
  assert.deepEqual(splitVariants('{performer} - {venue} --- {date}'), ['{performer} - {venue} --- {date}']);
});

test('dealing uses every wording before repeating one, and never the same twice running', () => {
  const wordings = ['a', 'b', 'c', 'd'];
  for (let seed = 1; seed <= 200; seed++) {
    const dealt = dealVariants(wordings, 22, seeded(seed));
    assert.equal(dealt.length, 22);
    for (let i = 1; i < dealt.length; i++) assert.notEqual(dealt[i], dealt[i - 1], `seed ${seed} at ${i}`);
    for (let start = 0; start + 4 <= dealt.length; start += 4) {
      assert.deepEqual([...dealt.slice(start, start + 4)].sort(), wordings, `seed ${seed} deck ${start / 4}`);
    }
  }
  assert.deepEqual(dealVariants(['only'], 3), ['only', 'only', 'only']);
  assert.deepEqual(dealVariants([], 3), []);
  assert.deepEqual(uniqueTexts(['x', 'y', 'x', '']), ['x', 'y']);
});

test('the template dialog offers each wording in turn and hands all of them back', () => {
  const template = {
    id: 't1', name: 'Performance', title_template: '{performer} at {venue}',
    description_template: '{performer} on stage at {venue}.\n---\n{performer}\n{venue}\n---\nAt {venue}: {performer}.',
    fields: [{ key: 'performer', label: 'Performer' }, { key: 'venue', label: 'Venue' }],
  };
  const oldStorage = globalThis.localStorage, oldRandom = Math.random;
  globalThis.localStorage = { getItem: () => null, setItem() {} };
  Math.random = () => 0;
  try {
    let applied;
    const page = harness('../src/components/ApplyTemplateDialog.tsx', { queries: { 'title-templates': [template] } });
    const props = { context: { performers: ['Juju - @juju'], venue: 'Allways Lounge' }, onCancel() {}, onApply: v => { applied = v; } };

    assert.match(text(page.render(props)), /Juju - @juju on stage at Allways Lounge\./);
    assert.match(text(page.render(props)), /Wording 1 of 3/);

    button(page.render(props), 'Try another').props.onClick();
    assert.match(text(page.render(props)), /Wording 2 of 3/);
    // The second wording breaks onto its own line, and the break survives the tidy-up.
    assert.ok(text(page.render(props)).includes('Juju - @juju\nAllways Lounge'));

    button(page.render(props), 'Apply').props.onClick();
    assert.equal(applied.description, 'Juju - @juju\nAllways Lounge');
    assert.deepEqual(applied.descriptionVariants, [
      'Juju - @juju on stage at Allways Lounge.',
      'Juju - @juju\nAllways Lounge',
      'At Allways Lounge: Juju - @juju.',
    ]);
    page.unmount();
  } finally { globalThis.localStorage = oldStorage; Math.random = oldRandom; }
});

test('a single-wording template shows no shuffle and applies exactly as before', () => {
  const template = {
    id: 't1', name: 'Portrait', title_template: '{subject}', description_template: 'Portrait of {subject}.',
    fields: [{ key: 'subject', label: 'Subject' }],
  };
  const oldStorage = globalThis.localStorage;
  globalThis.localStorage = { getItem: () => null, setItem() {} };
  try {
    let applied;
    const page = harness('../src/components/ApplyTemplateDialog.tsx', { queries: { 'title-templates': [template] } });
    const props = { context: { performers: ['Juju'] }, onCancel() {}, onApply: v => { applied = v; } };
    assert.equal(button(page.render(props), 'Try another'), undefined);
    button(page.render(props), 'Apply').props.onClick();
    assert.equal(applied.description, 'Portrait of Juju.');
    assert.deepEqual(applied.descriptionVariants, ['Portrait of Juju.']);
    page.unmount();
  } finally { globalThis.localStorage = oldStorage; }
});

function bulkPage(saved) {
  return harness('../src/components/BulkEditDialog.tsx', {
    queries: { drafts: ['a', 'b', 'c', 'd', 'e', 'f'].map(id => ({ id, title: id })) },
    imports: { './MetadataEditor': { __esModule: true, default: 'MetadataEditor',
      formatTemplateDate: () => 'Jan 2026', formatPerformerForTemplate: p => p.display_name } },
    api: {
      getPost: async id => ({ id, status: 'pending', scheduled_at: null }),
      updatePost: async (id, body) => { saved[id] = body.description; return { id, ...body }; },
    },
  });
}
// "Use template" and the description hint are props on the field wrappers, not children.
const openTemplate = (page, props) =>
  elements(page.render(props)).find(e => e.props?.action).props.action.props.onClick();
const descriptionHint = (page, props) =>
  String(elements(page.render(props)).find(e => e.props?.label === 'Description').props.hint);
const WORDINGS = ['Juju on stage at Allways.', 'Juju\nAllways Lounge', 'At Allways: Juju.'];

test('a bulk apply deals each draft its own wording instead of one sentence for all', async () => {
  const oldWindow = globalThis.window;
  globalThis.window = { addEventListener() {}, removeEventListener() {} };
  try {
    const saved = {};
    const page = bulkPage(saved);
    const props = { postIds: ['a', 'b', 'c', 'd', 'e', 'f'], onCancel() {}, onApplied() {} };
    openTemplate(page, props);
    elements(page.render(props)).find(e => e.type === 'ApplyTemplateDialog').props.onApply({
      title: 'Juju at Allways', description: WORDINGS[0], descriptionVariants: WORDINGS,
    });
    assert.match(descriptionHint(page, props), /3 wordings/);
    button(page.render(props), 'Apply to 6').props.onClick();
    await page.settle();

    const texts = props.postIds.map(id => saved[id]);
    for (const t of texts) assert.ok(WORDINGS.includes(t), t);
    assert.equal(new Set(texts).size, 3, 'all three wordings are in use');
    for (let i = 1; i < texts.length; i++) assert.notEqual(texts[i], texts[i - 1]);
    page.unmount();
  } finally { globalThis.window = oldWindow; }
});

test('typing over the templated description puts exactly that text on every draft', async () => {
  const oldWindow = globalThis.window;
  globalThis.window = { addEventListener() {}, removeEventListener() {} };
  try {
    const saved = {};
    const page = bulkPage(saved);
    const props = { postIds: ['a', 'b', 'c'], onCancel() {}, onApplied() {} };
    openTemplate(page, props);
    elements(page.render(props)).find(e => e.type === 'ApplyTemplateDialog').props.onApply({
      title: 'Juju at Allways', description: WORDINGS[0], descriptionVariants: WORDINGS,
    });
    elements(page.render(props)).find(e => e.type === 'textarea')
      .props.onChange({ target: { value: 'My own words.' } });
    assert.doesNotMatch(descriptionHint(page, props), /3 wordings/);
    button(page.render(props), 'Apply to 3').props.onClick();
    await page.settle();
    assert.deepEqual(props.postIds.map(id => saved[id]), ['My own words.', 'My own words.', 'My own words.']);
    page.unmount();
  } finally { globalThis.window = oldWindow; }
});
