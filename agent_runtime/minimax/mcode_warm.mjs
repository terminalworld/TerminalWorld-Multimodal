// Long-lived host for MiniMax Code's own headless exec runner.
//
// `mcode exec` creates mcode's runtime, runs one turn and tears the runtime
// down again: about 2.4 s per turn before the model is even asked, plus a
// fresh model-catalog fetch. This host imports the same two functions the
// `mcode exec` command uses -- runTuiExecCommand and createTuiRuntime -- and
// calls the runner once per turn against one runtime created on the first
// turn, the way mcode's own TUI keeps one runtime for a conversation. Each
// turn therefore runs exactly the code `mcode exec <options>` runs.
//
// The published package has no programmatic API: these functions live in
// bundler chunks with hashed file names. They are located by their export
// name, and the image build check runs this host, so an mcode release that
// renames or reshapes them fails the build, not an episode.
//
// Protocol on stdin/stdout, one JSON object per line:
//   -> {"type":"tw.host_ready", ...}             once, after the imports
//   <- {"id": n, "prompt": "...", "options": {...}}   options as `mcode exec` parses its flags
//   -> mcode's own stream-json events for the turn
//   -> {"type":"tw.turn_done","id": n,"exitCode": c,"stderr": "..."}
// Closing stdin shuts the runtime down and exits.
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';

const root = process.env.TW_MM_MCODE_ROOT || '/usr/local/lib/node_modules/@minimax-ai/code';

// A leading newline keeps a protocol line apart from any unterminated output.
const emit = (payload) => process.stdout.write(`\n${JSON.stringify(payload)}\n`);

async function importExport(chunkFiles, name) {
  const pattern = new RegExp(`export\\s*\\{[^}]*\\bas ${name}\\b`);
  const hits = [];
  for (const file of chunkFiles) {
    if (pattern.test(await readFile(file, 'utf8'))) hits.push(file);
  }
  if (hits.length !== 1) {
    throw new Error(`expected one mcode chunk exporting ${name}, found ${hits.length}`);
  }
  const value = (await import(pathToFileURL(hits[0]).href))[name];
  if (typeof value !== 'function') throw new Error(`${hits[0]} does not export a function ${name}`);
  return { value, file: path.basename(hits[0]) };
}

let runExec;
let createRuntime;
let shutdownRuntime;
let version;
try {
  // The CLI configures an HTTP proxy before it runs a command; this host does
  // not, so it refuses to run where one is set and the caller uses mcode exec.
  const proxy = ['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'].find((key) => process.env[key]);
  if (proxy) throw new Error(`${proxy} is set; the warm host does not configure proxies`);
  // Fail closed: mcode must never run here without the outbound allow-list
  // (egress_guard.cjs, preloaded through NODE_OPTIONS).
  if (!globalThis.__twMmEgressGuard) throw new Error('the egress guard is not loaded');
  version = JSON.parse(await readFile(path.join(root, 'package.json'), 'utf8')).version;
  const chunksDir = path.join(root, 'chunks');
  const chunkFiles = (await readdir(chunksDir))
    .filter((file) => file.endsWith('.js'))
    .map((file) => path.join(chunksDir, file));
  const runner = await importExport(chunkFiles, 'runTuiExecCommand');
  const create = await importExport(chunkFiles, 'createTuiRuntime');
  const shutdown = await importExport(chunkFiles, 'shutdownTuiRuntime');
  runExec = runner.value;
  createRuntime = create.value;
  shutdownRuntime = shutdown.value;
  emit({
    type: 'tw.host_ready',
    mcodeVersion: version,
    egressGuard: globalThis.__twMmEgressGuard,
    chunks: { runTuiExecCommand: runner.file, createTuiRuntime: create.file, shutdownTuiRuntime: shutdown.file },
  });
} catch (error) {
  emit({ type: 'tw.host_error', message: String(error?.stack || error) });
  process.exit(1);
}

let runtime;
let runtimeOptions;
const dependencies = {
  // The first turn creates the runtime; later turns must ask for the same one.
  createRuntime: async (options, extra) => {
    const key = JSON.stringify(options);
    if (!runtime) {
      runtime = await createRuntime(options, extra);
      runtimeOptions = key;
    } else if (key !== runtimeOptions) {
      throw new Error('mcode runtime options changed between turns; restart the host');
    }
    return runtime;
  },
  shutdownRuntime: async () => {},
};

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of input) {
  if (!line.trim()) continue;
  let request;
  try {
    request = JSON.parse(line);
  } catch (error) {
    emit({ type: 'tw.turn_done', id: null, exitCode: 2, stderr: `invalid request: ${error}` });
    continue;
  }
  const errors = [];
  // Stands in for `process` in the runner: it records the exit code and
  // ignores the per-run signal handlers (the caller stops a hung turn by
  // killing this host).
  const processRef = { exitCode: undefined, once() { return this; }, off() { return this; } };
  try {
    await runExec(undefined, request.options, version, {
      ...dependencies,
      processRef,
      writeError: (text) => errors.push(String(text)),
      readStdin: async () => String(request.prompt ?? ''),
    });
  } catch (error) {
    errors.push(String(error?.stack || error));
    processRef.exitCode ??= 70;
  }
  emit({
    type: 'tw.turn_done',
    id: request.id,
    exitCode: typeof processRef.exitCode === 'number' ? processRef.exitCode : 0,
    stderr: errors.join(''),
  });
}

try {
  if (runtime) await shutdownRuntime(runtime);
} finally {
  process.exit(0);
}
