const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const fs = require('node:fs/promises');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');
let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

const VOICE_MAP = {
  enabled: true, voice: 'MekaHime_Amika', native_character: 'MekaHime_Amika', v1_voices: ['MekaHime_Amika'],
  v1_ids: ['neutral1', 'happy1'], v2_grouped: { casual: ['happy', 'neutral'] }, map: {},
  defaults: { casual_happy: 'happy1', casual_neutral: 'neutral1' },
};
const DONE = 'Voice map reset to the shipped default (adapter ON, MekaHime_Amika, built-in map).';

// The real Setup page through routing, as use-page.test.cjs serves the Use page: no server, no running stack.
// reset: how the gateway answers POST /api/voice_map/reset (a route.fulfill() answer, or 'abort'); save: how it
// answers POST /api/voice_map (the same).
async function openSetup(t, reset, save) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  t.after(() => context.close());
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  t.after(() => assert.deepEqual(errors, [], 'no browser script errors'));
  const resets = [], saves = [];
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    const p = url.pathname;
    if (url.hostname !== 'localhost') return route.fulfill({ body: '', contentType: 'text/css' });
    if (p === '/setup' || p.startsWith('/ui/')) {
      const f = path.join(root, p === '/setup' ? 'ui/setup.html' : p.slice(1));
      const contentType = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png',
        '.webp': 'image/webp', '.woff2': 'font/woff2' }[path.extname(f)];
      return route.fulfill({ body: await fs.readFile(f), contentType });
    }
    if (p === '/api/voice_map/reset') {
      resets.push(route.request().method());
      return reset === 'abort' ? route.abort() : route.fulfill(reset);
    }
    if (p === '/api/voice_map' && route.request().method() === 'POST') {
      saves.push(JSON.parse(route.request().postData() || 'null'));
      return save === 'abort' ? route.abort() : route.fulfill(save);
    }
    if (p === '/api/voice_map') return route.fulfill({ json: VOICE_MAP });
    return route.fulfill({ json: {} });
  });
  await page.goto('http://localhost:53999/setup');
  await page.waitForFunction(() => document.querySelector('#vmapGrid .vmap-register'));
  return { page, resets, saves };
}

async function press(page, id) {
  // the button is one of the Professional controls: pressed as the page's own click handler sees it
  await page.evaluate(button => document.getElementById(button).click(), id);
  await page.waitForFunction(() => document.querySelector('.oa-toast.show'));
  return page.evaluate(() => {
    const toast = document.querySelector('.oa-toast');
    return { text: toast.textContent, error: toast.classList.contains('err') };
  });
}

test('the voice map Reset says it is done only when the gateway did it', async t => {
  const { page, resets } = await openSetup(t, { json: { ok: true, enabled: true, voice: 'MekaHime_Amika', map: {} } });
  assert.deepEqual(await press(page, 'vmapReset'), { text: DONE, error: false });
  assert.deepEqual(resets, ['POST']);
});

test('a refused voice map Reset shows the refusal in the gateway\'s words', async t => {
  const { page, resets } = await openSetup(t, { status: 403, json: { detail: 'Use the OpenAmika page for this action.' } });
  assert.deepEqual(await press(page, 'vmapReset'), { text: 'Use the OpenAmika page for this action.', error: true });
  assert.deepEqual(resets, ['POST']);
});

test('a voice map Reset without an answer or a reason is not reported as done', async t => {
  for (const reset of ['abort', { status: 502, body: 'Bad Gateway', contentType: 'text/plain' }]) {
    const { page } = await openSetup(t, reset);
    const shown = await press(page, 'vmapReset');
    assert.equal(shown.error, true, JSON.stringify(reset));
    assert.notEqual(shown.text, DONE);
    if (reset !== 'abort') assert.equal(shown.text, 'reset failed (502)');
  }
});

test('a refused voice map Save shows the refusal in the gateway\'s words, as the Reset does', async t => {
  const refusal = 'Use the OpenAmika page for this action.';
  const { page, saves } = await openSetup(t, undefined, { status: 403, json: { detail: refusal } });
  assert.deepEqual(await press(page, 'vmapSave'), { text: refusal, error: true });
  assert.equal(saves.length, 1);
  assert.equal(saves[0].voice, 'MekaHime_Amika');
});

test('a voice map Save without an answer or a reason is not reported as done, and one that is done says so', async t => {
  const failed = await openSetup(t, undefined, { status: 502, body: 'Bad Gateway', contentType: 'text/plain' });
  assert.deepEqual(await press(failed.page, 'vmapSave'), { text: 'save failed (502)', error: true });
  const unanswered = await openSetup(t, undefined, 'abort');
  const shown = await press(unanswered.page, 'vmapSave');
  assert.equal(shown.error, true);
  assert.ok(!shown.text.startsWith('Voice adapter'), shown.text);
  const done = await openSetup(t, undefined, { json: { ok: true } });
  assert.deepEqual(await press(done.page, 'vmapSave'),
    { text: 'Voice adapter ON — speaking through MekaHime_Amika.', error: false });
});
