// Group files, Node: fs.statSync (libuv calls syscall(SYS_statx)) shows
// virtual file times.
//
//   node files.js DIR [p2b]
//
// A new file's mtime is Date.now() (never the future); statSync, lstatSync,
// fstatSync and coreutils `stat` agree. With `p2b`: fs.utimesSync,
// futimesSync and lutimesSync round-trip explicit times exactly.
const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const failures = [];
function check(cond, what) { if (!cond) failures.push(what); }

const dir = process.argv[2];
const p2b = process.argv[3] === 'p2b';
const f = path.join(dir, 'node_new');

const d0 = Date.now();                       // whole milliseconds, truncated
fs.writeFileSync(f, 'x');
const d1 = Date.now();
const st = fs.statSync(f, { bigint: true });
const lo = BigInt(d0 - 20) * 1000000n, hi = BigInt(d1 + 2) * 1000000n;
check(st.mtimeNs >= lo && st.mtimeNs <= hi, `statSync mtime ${st.mtimeNs} outside [${lo}, ${hi}]`);
check(st.ctimeNs >= lo && st.ctimeNs <= hi, `statSync ctime ${st.ctimeNs} outside [${lo}, ${hi}]`);
if (st.birthtimeNs !== 0n) check(st.birthtimeNs >= lo && st.birthtimeNs <= hi, `statSync birthtime ${st.birthtimeNs} outside [${lo}, ${hi}]`);
check(fs.lstatSync(f, { bigint: true }).mtimeNs === st.mtimeNs, 'lstatSync disagrees with statSync');
const fd = fs.openSync(f, 'r+');
check(fs.fstatSync(fd, { bigint: true }).mtimeNs === st.mtimeNs, 'fstatSync disagrees with statSync');
const cu = execFileSync('stat', ['-c', '%.9Y', f], { encoding: 'utf8' }).trim().replace('.', '');
check(BigInt(cu) === st.mtimeNs, `coreutils stat says ${cu}, statSync says ${st.mtimeNs}`);
check(Math.abs(fs.statSync(f).mtime.getTime() - Date.now()) < 1000, 'statSync().mtime is not near new Date()');

if (p2b) {
  // 2026-03-31 and 2026-04-02 (seconds), then a time with milliseconds
  fs.utimesSync(f, 1775000000, 1775100000);
  let s = fs.statSync(f, { bigint: true });
  check(s.atimeNs === 1775000000000000000n && s.mtimeNs === 1775100000000000000n, `utimesSync read back ${s.atimeNs}, ${s.mtimeNs}`);
  fs.futimesSync(fd, new Date(1775200000250), new Date(1775300000750));
  s = fs.statSync(f);
  check(s.atimeMs === 1775200000250 && s.mtimeMs === 1775300000750, `futimesSync read back ${s.atimeMs}, ${s.mtimeMs}`);
  const link = path.join(dir, 'node_link');
  fs.rmSync(link, { force: true });
  fs.symlinkSync('node_new', link);
  fs.lutimesSync(link, 1775400000, 1775500000);
  s = fs.lstatSync(link, { bigint: true });
  check(s.mtimeNs === 1775500000000000000n, `lutimesSync read back ${s.mtimeNs}`);
  check(fs.statSync(f).mtimeMs === 1775300000750, 'lutimesSync changed the target');
}
fs.closeSync(fd);

for (const what of failures) console.log('FAIL node:', what);
process.exit(failures.length ? 1 : 0);
