# The opencode target of the agent image

OpenCode v2 (npm `@opencode/cli`) for rgym. Built by `rgym build --harness opencode`, which runs
`docker build -f images/agent/Dockerfile --target opencode -t rgym-agent-opencode:dev .`.

| file | role |
|---|---|
| `opencode.pin` | the version and the sha256 of both Linux tarballs. A bump changes this file and, when upstream's licence text changed at the new tag, `LICENSE`; then it reruns the pin check, `tests/integration/test_opencode_runtime.py` and the OpenCode stack tests before any run uses it |
| `LICENSE` | OpenCode's licence (MIT), upstream's text unchanged: `LICENSE` at tag `v2.0.32` of https://github.com/anomalyco/opencode (commit `843a6c514e606b436a7fe713422ace0a93ad3d61`), the repository the npm packages name |
| `managed.json` | installed as `/etc/opencode/opencode.json`, root-owned. OpenCode applies this managed layer last, so the agent cannot undo it: no update check, no sharing, no hosted web search, model calls over HTTP (the gate refuses WebSocket upgrades on model routes) |
| `pincheck.sh` | runs last in the build: version, glibc interpreter, managed-config pins, the pinned environment in `/etc/environment`; writes `/etc/opencode/PINCHECK` |

OpenCode's licence (MIT) goes into the image at `/usr/share/licenses/opencode/LICENSE`: the tarball's own licence
file when it carries one, else the `LICENSE` file in this folder. The tarballs of 2.0.32 carry none, so the image
gets this folder's copy, and its `SOURCE` says so. A build for publishing (`RGYM_PUBLISH=1`) fails when it finds
neither; a local build says so, writes the same in `SOURCE`, and goes on.

What the time library needs from OpenCode, and what it gets:
- **A dynamically linked glibc binary.** The tarball's `package/bin/opencode` is one (Bun 1.4.2, the Rust port).
- **Timers on libc clocks.** Bun 1.4 reads `clock_gettime` through libc.
- **One seccomp rule.** Bun's event loop calls `epoll_pwait2` as a raw syscall. The profile's
  `SECCOMP_ENOSYS = ("epoll_pwait2",)` makes compose run `main` with Docker's default profile plus an
  `ENOSYS` rule for it (`images/agent/seccomp/`). Bun then falls back to libc `epoll_pwait`, which
  libvtime interposes.

The timing evidence: in a probe of OpenCode 2.0.32 (Bun 1.4.2) under the time library, stock, a
`setTimeout(3600 s)` fired at 3,920.7 virtual seconds and `Bun.sleep(600 s)` lasted 1,560 virtual seconds;
with the `ENOSYS` rule they took 3,600.005 and 600.004.
