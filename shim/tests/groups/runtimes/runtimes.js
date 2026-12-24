// Group runtimes, Node: setTimeout (libuv timer -> epoll_pwait), Date.now
// (virtual REALTIME), performance.now and hrtime (virtual MONOTONIC).
//
// A libuv timer is due at the loop's cached time (whole milliseconds, taken
// at the start of the loop iteration) plus the delay, so against a clock read
// taken later in the same iteration it may fire up to about 2 ms early. That
// is Node's behaviour with or without the shim; hence the lower bounds.
const failures = [];
function check(name, value, lo, hi) {
  if (!(value >= lo && value <= hi)) failures.push(`${name}: ${value} not in [${lo}, ${hi}]`);
}
const d0 = Date.now(), p0 = performance.now(), h0 = process.hrtime.bigint();
check('Date.now is in April 2026', new Date(d0).toISOString().slice(0, 7) === '2026-04' ? 1 : 0, 1, 1);
setTimeout(() => {
  check('setTimeout(3600 s) by Date.now', Date.now() - d0, 3600e3 - 2, 3600e3 + 50);
  check('setTimeout(3600 s) by performance.now', performance.now() - p0, 3600e3 - 2, 3600e3 + 50);
  check('setTimeout(3600 s) by hrtime', Number(process.hrtime.bigint() - h0) / 1e6, 3600e3 - 2, 3600e3 + 50);
  let ticks = 0;
  const t1 = Date.now();
  const iv = setInterval(() => {
    if (++ticks < 3) return;
    clearInterval(iv);
    check('3 x setInterval(60 s)', Date.now() - t1, 180e3 - 2, 180e3 + 100);
    for (const f of failures) console.log('FAIL node:', f);
    process.exit(failures.length ? 1 : 0);
  }, 60e3);
}, 3600e3);
