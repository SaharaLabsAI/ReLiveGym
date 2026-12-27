# Licence texts a crate's package leaves out

The `licences` stage of `images/agent/codex.Dockerfile` copies the licence files of every crate the Codex build
fetches into `/usr/share/licenses/codex/third-party/` (`../licences.py`). Some packages on crates.io carry no
licence text of their own. The texts here fill that gap: `crates/<name>-<version>/`, or
`git/<repository>/<revision>/` for a crate cargo takes from a git repository, is copied into the folder of the same
name, and `third-party/INDEX` lists these files as "added by rgym". Each file is upstream's text,
unchanged, fetched at the version the build uses. The collector skips a folder here whose crate the build did not
fetch and says so in the build log, so after a change of `CODEX_VERSION` check the crate versions in this folder.

Codex 0.160.0 takes the `v8` crate 150.4.0 from crates.io, whose package leaves most of these texts out. Codex 0.180.0
takes `v8` 152.2.0 from a git repository, whose checkout holds V8 and the libraries beside it with their own licence
files, all but the one below.

| file | upstream source |
|---|---|
| `git/rusty_v8-2d66e6cfa36ad61f/90a65f8/third_party/partition_alloc/LICENSE` | Chromium's own `LICENSE`, which that library's files refer to: https://github.com/chromium/chromium at tag `152.0.7977.169` |
| `crates/v8-150.4.0/LICENSE` | the `v8` crate (rusty_v8), MIT: `LICENSE` at tag `v150.4.0` of https://github.com/denoland/rusty_v8 (commit `5c15a6995c9bb4bacd3e341b59fff32c909c80bf`, the commit the crate's `.cargo_vcs_info.json` names) |
| `crates/v8-150.4.0/v8/LICENSE`, `LICENSE.fdlibm`, `LICENSE.strongtalk`, `LICENSE.v8` | V8 15.0.245.2, the sources the crate bundles under `v8/`: the files of that name at the root of https://github.com/denoland/v8 at commit `ac1e23989121713ca642f6650b34deff7b686896`, the `v8` submodule of rusty_v8's tag `v150.4.0` |
| `crates/v8-150.4.0/v8/third_party/*/LICENSE` | the code V8 itself bundles: the same paths at the same commit |
| `crates/v8-150.4.0/third_party/`, all but `rust/` and `partition_alloc/`, and `buildtools/` | the libraries the crate bundles beside V8 (ICU, libc++, Abseil and others): the licence files of each submodule of rusty_v8's tag `v150.4.0`, at the commit that tag pins |
| `crates/v8-150.4.0/third_party/partition_alloc/LICENSE` | Chromium's own `LICENSE`, which that library's files refer to: https://github.com/chromium/chromium at tag `150.0.7871.96` |
| `crates/v8-150.4.0/third_party/rust/chromium_crates_io/vendor/*/` | the Rust crates V8's date and time support (`temporal_capi`) and the `cxx` bridge need: https://chromium.googlesource.com/chromium/src/third_party/rust at commit `26e8ff47f18a8d28d6187a04b6a16cb7332356f8`. Of a crate offered under MIT or another licence, the MIT text; the crates for Windows only are left out |

A file named `MISSING` in a crate's folder here would not be a licence text: it says which texts that crate's
folder still lacks. The collector does not copy it; it puts its words on the crate's line of `third-party/INDEX`
("still missing") and into `third-party/MISSING`, and the image's `SOURCE` repeats them. No folder here has one.

An agent image built on a Codex build image made before a text was added here lacks that text. The `codex` target of
`images/agent/Dockerfile` checks the build image against this folder (`../licences-check.sh`): a local build prints
the files it lacks and the command that rebuilds it, and a build for publishing (`RGYM_PUBLISH=1`) stops.
