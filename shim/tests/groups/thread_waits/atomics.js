// Group thread_waits, Node: Atomics.wait with a timeout in a worker thread.
// V8 implements it with pthread_cond_timedwait on a CLOCK_MONOTONIC condition
// variable (run.sh prints the kind of wait the clock saw). Timeout path: the
// wait ends at the virtual deadline. Notified path: the main thread notifies
// from a 1 s timer and the worker's 3600 s wait ends then.
const { Worker, isMainThread, parentPort, workerData } = require('worker_threads');

if (isMainThread) {
  const sab = new SharedArrayBuffer(8);
  const ia = new Int32Array(sab);
  const worker = new Worker(__filename, { workerData: sab });
  worker.on('message', (m) => {
    if (m.ready) {
      setTimeout(() => {
        Atomics.store(ia, 0, 1);
        Atomics.notify(ia, 0);
      }, 1000);
    } else {
      for (const f of m.failures) console.log('FAIL node:', f);
      process.exitCode = m.failures.length ? 1 : 0;
    }
  });
  worker.on('error', (e) => { console.log('FAIL node: worker error', e); process.exitCode = 1; });
} else {
  const ia = new Int32Array(workerData);
  const failures = [];
  const check = (name, value, lo, hi) => {
    if (!(value >= lo && value <= hi)) failures.push(`${name}: ${value} not in [${lo}, ${hi}]`);
  };
  let d0 = Date.now(), p0 = performance.now();
  let r = Atomics.wait(ia, 0, 0, 5000);
  check('Atomics.wait(5 s) timed out', r === 'timed-out' ? 1 : 0, 1, 1);
  check('Atomics.wait(5 s) by Date.now', Date.now() - d0, 5000 - 2, 5000 + 50);
  check('Atomics.wait(5 s) by performance.now', performance.now() - p0, 5000 - 2, 5000 + 50);

  r = Atomics.wait(ia, 0, 7, 5000);
  check('Atomics.wait on another value', r === 'not-equal' ? 1 : 0, 1, 1);

  parentPort.postMessage({ ready: true });
  d0 = Date.now();
  r = Atomics.wait(ia, 0, 0, 3600e3);
  check('Atomics.wait(3600 s) notified', r === 'ok' ? 1 : 0, 1, 1);
  check('Atomics.wait(3600 s) notified after 1 s', Date.now() - d0, 1000 - 2, 1500);
  parentPort.postMessage({ failures });
}
