'use strict';

// NODE_OPTIONS carries this through npm and shell wrappers. Ordinary Node
// programs never import node:test here and keep their original output.
const events = process.env.ELIRA_TEST_EVENTS;
if (events && parseInt(process.versions.node, 10) >= 16 && require('worker_threads').isMainThread) observe();

function observe() {
  const fs = require('fs');
  const { registerHooks } = require('module');
  const worker = Boolean(process.env.NODE_TEST_CONTEXT);
  let runnerRegistered = false;

  function emit(path, kind, fields = {}) {
    try {
      const event = { kind, pid: process.pid, at_ms: Date.now(), ...fields };
      fs.appendFileSync(path, JSON.stringify(event) + '\n', { encoding: 'utf8', mode: 0o600 });
      return true;
    } catch (error) {
      // Observation is best effort. The command owns its output and outcome.
      return false;
    }
  }

  function registerRunner() {
    if (worker || runnerRegistered) return;
    runnerRegistered = true;
    const lifecycle = events + '.runners';
    if (!emit(lifecycle, 'runner_start')) return;
    process.on('exit', code => emit(lifecycle, 'runner_exit', { exit_code: code }));
    if (process.platform === 'win32' && process.env.ELIRA_TEST_EXIT_WATCH === '1') {
      // Give the worker time to open an OS handle, including for a runner
      // that aborts immediately. A missing observer must not block startup.
      const ack = events + '.watch-' + process.pid;
      const wait = new Int32Array(new SharedArrayBuffer(4));
      const until = Date.now() + 400;
      while (!fs.existsSync(ack) && Date.now() < until) Atomics.wait(wait, 0, 0, 10);
    }
  }

  // The CLI parent owns the real runner exit; isolated workers report cases.
  const explicitRunner = process.execArgv.includes('--test');
  if (explicitRunner) registerRunner();
  if (typeof registerHooks !== 'function') return;
  const hook = registerHooks({
    resolve(specifier, context, nextResolve) {
      const resolved = nextResolve(specifier, context);
      if (resolved.url === 'node:test') {
        hook.deregister();
        const test = require('node:test');
        if (worker || explicitRunner) {
          observeCases(test);
        } else {
          // Importing only mock/assert helpers is legal in a non-test program.
          // Installing test hooks would itself start the harness and add an
          // unwanted empty summary. Wait for Node to instantiate its first
          // test resource, then register the hooks before its body executes.
          const activation = require('async_hooks').createHook({
            init(id, type) {
              if (type !== 'Test') return;
              activation.disable();
              registerRunner();
              queueMicrotask(() => observeCases(test));
            },
          });
          activation.enable();
        }
      }
      return resolved;
    },
  });

  function observeCases(test) {
    const ids = new WeakMap();
    let sequence = 0;
    // Hooks execute in the worker BEFORE a synchronous test body can block
    // the event loop. A reporter's formatted stdout may be buffered for minutes.
    test.beforeEach(context => {
      const id = ++sequence;
      ids.set(context, id);
      emit(events, 'test_start', {
        id,
        name: (context.fullName || context.name).slice(0, 512),
        file: (context.filePath || process.argv[1] || '').slice(0, 1024),
      });
    });
    test.afterEach(context => {
      const id = ids.get(context);
      if (!id) return;
      const fields = { id };
      const error = context.error;
      if (error) {
        // A thrown value can supply a message getter which itself throws.
        fields.message = 'Test failed';
        try {
          const descriptor = Object.getOwnPropertyDescriptor(error, 'message');
          if (descriptor && typeof descriptor.value === 'string' && descriptor.value) {
            fields.message = descriptor.value.slice(0, 1024);
          }
        } catch (ignore) { /* Retain the generic message. */ }
      }
      emit(events, 'test_finish', fields);
    });
  }
}
