# Seccomp base profile of the agent container

`moby-default.json` is Docker's default seccomp profile, unmodified, as vendored by the engine it was
taken from (Docker 29.2.1, moby commit 6bc6209b88a7a834c91f77d848e025c79e0227a1, path
`vendor/github.com/moby/profiles/seccomp/default.json`, sha256
`01536f1d1df938ae611eba20d6349e0de7a99b6ecdee1549427a0b01b8301e28`).

A CLI profile that declares `SECCOMP_ENOSYS` (OpenCode: `epoll_pwait2`) gets this profile with each
named syscall moved from its allow rule to an errno rule (`errnoRet: 38`, `ENOSYS`), written by compose
next to the episode's compose file and applied to `main` in both modes
(`src/rgym/driver/seccomp.py`). A profile without rules gets Docker's own default.

Refreshing it: fetch the same path at the engine's commit (`docker version --format '{{.Server.GitCommit}}'`)
and update the commit and hash above.

Licence: Apache-2.0, as the Moby project publishes it (`github.com/moby/profiles`); the licence text is the
same as rgym's own `LICENSE`. The profile is not inside any image: rgym reads it on your machine and writes the
profile derived from it next to the run's compose file, as described above.
