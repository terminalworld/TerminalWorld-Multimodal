// Outbound allow-list for every mcode process of an episode (preloaded with
// NODE_OPTIONS=--require, so it is in place before mcode's own code runs).
//
// mcode's telemetry switches do not cover everything the published build
// sends: a resident runtime also posts runtime metrics to
// agent.minimax.cn/matrix/api/v1/metrics/batch whatever `telemetry.metrics`
// says. Rather than chase each channel, only what an episode needs leaves
// the container:
//   * any request to the model API host (TW_MM_EGRESS_MODEL_HOST: the Messages
//     endpoint, its token counter and its file upload);
//   * GETs of MiniMax's public model catalog, whose per-model limits (images
//     per message) mcode applies.
// Everything else fails as a network error, which mcode already tolerates
// for these optional channels, and is logged (method and URL only) to
// TW_MM_EGRESS_LOG.
'use strict';

const fs = require('node:fs');
const http = require('node:http');
const https = require('node:https');

const modelHost = (process.env.TW_MM_EGRESS_MODEL_HOST || '').toLowerCase();
const logPath = process.env.TW_MM_EGRESS_LOG || '';
const CATALOG = [
  { hosts: ['agent.minimax.cn', 'agent.minimax.io', 'agent.minimaxi.com'], prefix: '/mavis/api/v1/models' },
  { hosts: ['filecdn.minimax.chat', 'filecdn.minimaxi.com'], prefix: '/public/models-dev/' },
];
// Loopback stays reachable (local test endpoints, mcode's own helpers).
const LOOPBACK = new Set(['localhost', '127.0.0.1', '::1', '[::1]']);

function allowed(method, url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  const host = parsed.hostname.toLowerCase();
  if (LOOPBACK.has(host)) return true;
  if (modelHost && host === modelHost) return true;
  if (String(method || 'GET').toUpperCase() !== 'GET') return false;
  return CATALOG.some((rule) => rule.hosts.includes(host) && parsed.pathname.startsWith(rule.prefix));
}

function record(method, url) {
  if (!logPath) return;
  try {
    fs.appendFileSync(logPath, `${JSON.stringify({ blocked: true, method, url: String(url).split('?')[0] })}\n`);
  } catch {}
}

if (typeof globalThis.fetch === 'function') {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = function guardedFetch(input, init) {
    const url = typeof input === 'string' || input instanceof URL ? String(input) : input && input.url;
    const method = (init && init.method) || (input && typeof input === 'object' && input.method) || 'GET';
    if (!allowed(method, url)) {
      record(method, url);
      return Promise.reject(new TypeError(`fetch failed: blocked by TerminalWorld-MM egress guard (${url})`));
    }
    return originalFetch.call(this, input, init);
  };
}

for (const [scheme, module] of [['http:', http], ['https:', https]]) {
  for (const name of ['request', 'get']) {
    const original = module[name];
    module[name] = function guardedRequest(...args) {
      const first = args[0];
      let url;
      let method = 'GET';
      if (typeof first === 'string' || first instanceof URL) {
        url = String(first);
        if (args[1] && typeof args[1] === 'object' && args[1].method) method = args[1].method;
      } else if (first && typeof first === 'object') {
        url = `${scheme}//${first.hostname || first.host || ''}${first.path || '/'}`;
        method = first.method || 'GET';
      }
      if (url && !allowed(method, url)) {
        record(method, url);
        // Fail the way an unreachable host does: asynchronously, with a
        // connection error on the request, so no caller is surprised by a throw.
        const callback = args.find((arg) => typeof arg === 'function');
        return original.call(this, { host: '127.0.0.1', port: 9, path: '/', method }, callback);
      }
      return original.apply(this, args);
    };
  }
}

globalThis.__twMmEgressGuard = { modelHost };
