// Per-request image cap for Kimi models on Amazon Bedrock, preloaded into
// every kimi process of a Bedrock episode (NODE_OPTIONS=--require).
//
// Bedrock answers a Chat Completions request carrying more than 100 images
// with a 400 ("Request contains 101 image inputs but this model supports at
// most 100"). Kimi Code drops images only past its 20 MiB media budget, so a
// long pixel episode of small screenshots failed once it had seen 100.
// Claude Code meets the same kind of limit by dropping the oldest image
// blocks before each request; this applies that algorithm (claude_media.py,
// item part) to the images Kimi Code is about to send: walking them oldest
// first, once more than LIMIT are in the window the oldest are left out
// until SLACK fewer remain, so the cut does not move with every new image.
// Text parts stay, and so do the placeholders Kimi Code put where its budget
// dropped an image.
//
// An image left out once stays out (the set is kept in TW_MM_MEDIA_STATE, so
// a restarted process keeps it too): the window holds only images not yet
// left out, so when Kimi Code's budget later drops the oldest of the rest,
// none of the older ones comes back. The runtime mirrors both cuts with its
// KimiMediaLedger and tells the model which steps' images it no longer sees;
// each request's counts are appended to TW_MM_MEDIA_LOG so the runtime can
// check the two agree.

'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');

const LIMIT = Number.parseInt(process.env.TW_MM_MEDIA_ITEM_LIMIT || '0', 10);
const SLACK = Number.parseInt(process.env.TW_MM_MEDIA_ITEM_SLACK || '20', 10);
const logPath = process.env.TW_MM_MEDIA_LOG || '';
const statePath = process.env.TW_MM_MEDIA_STATE || '';

// One id per image part: its data URL's digest and how many parts before it
// carry the same one. Kimi Code drops every copy of a URL at once, so an
// image keeps its id from request to request.
function identities(urls) {
  const seen = new Map();
  return urls.map((url) => {
    const digest = crypto.createHash('sha256').update(url).digest('hex');
    const copy = seen.get(digest) || 0;
    seen.set(digest, copy + 1);
    return `${digest}#${copy}`;
  });
}

// Adds to `capped` the ids the window walk leaves out (the item part of
// claude_media.stripped_indices, run over the ids not left out before).
function cut(ids, capped, limit = LIMIT, slack = SLACK) {
  if (!(limit > 0)) return capped;
  const keep = Math.max(0, limit - slack);
  let window = [];
  for (const id of ids) {
    if (capped.has(id)) continue;
    window.push(id);
    if (window.length > limit) {
      const drop = window.length - keep;
      for (const old of window.slice(0, drop)) capped.add(old);
      window = window.slice(drop);
    }
  }
  return capped;
}

function loadCapped() {
  if (!statePath) return new Set();
  try {
    return new Set(JSON.parse(fs.readFileSync(statePath, 'utf8')));
  } catch {
    return new Set();
  }
}

function saveCapped(capped) {
  if (!statePath) return;
  try {
    fs.writeFileSync(statePath, JSON.stringify([...capped]));
  } catch {}
}

function record(entry) {
  if (!logPath) return;
  try {
    fs.appendFileSync(logPath, `${JSON.stringify(entry)}\n`);
  } catch {}
}

// The body with its left-out image parts removed, or null when nothing changes.
function capBody(text) {
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    record({ unparsed: true });
    return null;
  }
  const parts = [];
  for (const message of Array.isArray(body.messages) ? body.messages : []) {
    if (!Array.isArray(message.content)) continue;
    for (const part of message.content) {
      if (part && part.type === 'image_url') parts.push(part);
    }
  }
  const ids = identities(parts.map((part) => String((part.image_url && part.image_url.url) || '')));
  const capped = loadCapped();
  const before = capped.size;
  cut(ids, capped);
  if (capped.size !== before) saveCapped(capped);
  const gone = new Set(parts.filter((_, index) => capped.has(ids[index])));
  record({ images: parts.length, stripped: gone.size, sent: parts.length - gone.size });
  if (gone.size === 0) return null;
  for (const message of body.messages) {
    if (Array.isArray(message.content)) {
      message.content = message.content.filter((part) => !gone.has(part));
    }
  }
  return JSON.stringify(body);
}

function isChatRequest(input, init) {
  const url = typeof input === 'string' || input instanceof URL ? String(input) : input && input.url;
  const method = String((init && init.method) || (input && typeof input === 'object' && input.method) || 'GET');
  let path = '';
  try {
    path = new URL(url).pathname;
  } catch {}
  return method.toUpperCase() === 'POST' && path.endsWith('/chat/completions');
}

// Kimi Code's OpenAI client sends through the global fetch with a JSON
// string body (openai 6.34.0, bundled in 2.1.1); the build check fails the
// image if a release stops doing so.
if (LIMIT > 0 && typeof globalThis.fetch === 'function') {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = function cappedFetch(input, init) {
    if (init && typeof init.body === 'string' && isChatRequest(input, init)) {
      const capped = capBody(init.body);
      if (capped !== null) init = { ...init, body: capped };
    } else if (isChatRequest(input, init)) {
      record({ unparsed: true });
    }
    return originalFetch.call(this, input, init);
  };
}

globalThis.__twMmMediaCap = { limit: LIMIT, slack: SLACK, cut };
