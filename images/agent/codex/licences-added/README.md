# Licence texts a crate's package leaves out

The `licences` stage of `images/agent/codex.Dockerfile` copies the licence files of every crate the Codex build
fetches into `/usr/share/licenses/codex/third-party/` (`../licences.py`). Some packages on crates.io carry no
licence text of their own. The texts here fill that gap: `crates/<name>-<version>/` is copied into the crate's
folder of the same name, and `third-party/INDEX` lists these files as "added by rgym". Each file is upstream's text,
unchanged, fetched at the version the build uses. The collector skips a folder here whose crate the build did not
fetch and says so in the build log, so after a bump of `CODEX_TAG` check the crate versions in this folder.

| file | upstream source |
|---|---|
| `crates/v8-150.4.0/LICENSE` | the `v8` crate (rusty_v8), MIT: `LICENSE` at tag `v150.4.0` of https://github.com/denoland/rusty_v8 (commit `5c15a6995c9bb4bacd3e341b59fff32c909c80bf`, the commit the crate's `.cargo_vcs_info.json` names) |
| `crates/v8-150.4.0/v8/LICENSE`, `LICENSE.fdlibm`, `LICENSE.strongtalk`, `LICENSE.v8` | V8 15.0.245.2, the sources the crate bundles under `v8/`: the files of that name at the root of https://github.com/denoland/v8 at commit `ac1e23989121713ca642f6650b34deff7b686896`, the `v8` submodule of rusty_v8's tag `v150.4.0` |

A file named `MISSING` in a crate's folder here is not a licence text: it says which texts that crate's folder still
lacks. The collector does not copy it; it puts its words on the crate's line of `third-party/INDEX` ("still
missing") and into `third-party/MISSING`, and the image's `SOURCE` repeats them. `crates/v8-150.4.0/MISSING` says
that the libraries the `v8` crate bundles under `third_party/` (ICU, libc++, Abseil and others) have no licence
text in the image: the crate's package leaves them out, and only Highway's `debian/copyright` is there.

An agent image built on a Codex build image made before a text was added here lacks that text. The `codex` target of
`images/agent/Dockerfile` checks the build image against this folder (`../licences-check.sh`): a local build prints
the files it lacks and the command that rebuilds it, and a build for publishing (`RGYM_PUBLISH=1`) stops.
