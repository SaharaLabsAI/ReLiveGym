// The browser tool's filter: a pass-through between the CLI and Playwright MCP over stdio that hides the two tools
// running page JavaScript, browser_evaluate and browser_run_code_unsafe, as the ReLiveGym paper's OpenCode
// permissions denied them. Without them a form can be sent only by the page's own controls (a click carries
// navigate + document + Sec-Fetch-User, and so does a script-triggered submit, which is why they go).
//   node mcp-filter.js <server command> [args...]
// - tools/list answers lose the hidden tools (the requests' ids are remembered to find the answers);
// - a tools/call naming one is answered here as an unknown tool, and never reaches the server;
// - everything else passes unchanged, one newline-delimited JSON-RPC message at a time, in order.
'use strict';
const { spawn } = require('child_process');

const HIDDEN = new Set(['browser_evaluate', 'browser_run_code_unsafe']);
const [cmd, ...args] = process.argv.slice(2);
if (!cmd) { process.stderr.write('mcp-filter: no server command\n'); process.exit(2); }

const child = spawn(cmd, args, { stdio: ['pipe', 'pipe', 'inherit'] });
const listIds = new Set();

function lines(stream, onLine) {
  let buf = '';
  stream.on('data', (d) => {
    buf += d.toString('utf8');
    let i;
    while ((i = buf.indexOf('\n')) >= 0) { onLine(buf.slice(0, i)); buf = buf.slice(i + 1); }
  });
  stream.on('end', () => { if (buf.length) onLine(buf); buf = ''; });
}

function each(msg, fn) { return Array.isArray(msg) ? msg.map(fn).filter((m) => m !== null) : fn(msg); }

// CLI -> server
lines(process.stdin, (line) => {
  let msg;
  try { msg = JSON.parse(line); } catch (e) { child.stdin.write(line + '\n'); return; }
  const forward = each(msg, (m) => {
    if (m && m.method === 'tools/list' && m.id !== undefined) listIds.add(m.id);
    if (m && m.method === 'tools/call' && m.params && HIDDEN.has(m.params.name)) {
      if (m.id !== undefined) {
        process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: m.id,
          error: { code: -32602, message: `Tool ${m.params.name} not found` } }) + '\n');
      }
      return null;
    }
    return m;
  });
  if (Array.isArray(forward) ? forward.length : forward !== null) child.stdin.write(JSON.stringify(forward) + '\n');
});
process.stdin.on('end', () => child.stdin.end());

// server -> CLI
lines(child.stdout, (line) => {
  let msg;
  try { msg = JSON.parse(line); } catch (e) { process.stdout.write(line + '\n'); return; }
  const out = each(msg, (m) => {
    if (m && m.id !== undefined && listIds.has(m.id) && m.result && Array.isArray(m.result.tools)) {
      listIds.delete(m.id);
      return { ...m, result: { ...m.result, tools: m.result.tools.filter((t) => !HIDDEN.has(t.name)) } };
    }
    return m;
  });
  process.stdout.write(JSON.stringify(out) + '\n');
});

for (const sig of ['SIGTERM', 'SIGINT', 'SIGHUP']) process.on(sig, () => { try { child.kill(sig); } catch (e) {} });
child.on('exit', (code, signal) => process.exit(code === null ? (signal ? 1 : 0) : code));
