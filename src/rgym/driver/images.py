"""Image builds. Images are a prerequisite of an episode. `rgym build` builds them on request; `rgym run`,
`rgym bash` and `rgym fork` build the ones a run lacks after the question before the run
(rgym.driver.needs.prepare), with the same builds (run_builds), and never a harness's own image.

Build context is rgym's own content for the fixed images (context_root). An
environment whose env.yaml names a Dockerfile (`image:`) is built with its
own directory as the context and tagged `rgym-env-<task>-<name>:dev`
(`rgym build --task <task>`), or
`rgym-world-<family>-<name>:dev` when its directory is `worlds/<family>/<name>/` or it comes from an installed
content package, whose prefix is then the family
(built once whichever task references it). The manifest derives the tag
(`rgym.manifest.env_image`); `env_builds` takes it as given.
The same verb builds the task's agent layer, `<task>/agent/Dockerfile`, as
`rgym-agent-<task>-<harness>:dev`, and the task's
grader, the Dockerfile of its grader's folder, as `rgym-grader-<task>:dev`
(rgym.driver.grade runs it). A task that was loaded names its grader's folder itself (`World.grader`), and
grader_build_in builds from that folder.

A task's builds are read from its task.yaml (_world), loaded as a run loads it; a world with no task's from its
world.yaml. The task may be one found by name in an installed content package
(rgym.discovery): its environments, its agent layer and its grader are then built in their installed folders,
which are the build contexts, and tagged by the names the package gives them.

`<task>` in a tag is the task's tag name (task_tag): its public name with `/` written `.`
(`relivegym/price-check` gives `relivegym.price-check`); a task given by its folder gets the name that folder
has (task_tag_of). A task's name holds no period, so two tasks never share a tag name.

Harnesses: each harness's image is the
images/agent/Dockerfile target its profile names (IMAGE, TARGET, BUILD_NEEDS), built with
`--harness <name>` on the agent base image, which is built first (the target starts from the build argument
RGYM_AGENT_BASE, whose default is AGENT_BASE_IMAGE; a release passes the published base instead).
`--harness <name>@<version>` builds it with another release of the CLI than the one rgym is tested with, for a
profile that gives VERSION and release() (Codex). The tag is the same: a machine has one release at a time. What such
an image is built from is downloaded when rgym publishes it and compiled here when it does not. A task layer
that starts `ARG RGYM_HARNESS_IMAGE` / `FROM ${RGYM_HARNESS_IMAGE}` is harness-neutral: it is built once per harness, from that harness's image, as
`rgym-agent-<task><TASK_IMAGE_SUFFIX>:dev` (the suffix is `-<name>` for every harness); without `--harness` for
the harnesses the task's own files name (task_clis). `--harness command` builds the same layer on the
agent base, `rgym-agent-<task>-command:dev`, for a run of the user's own program. A layer with a literal FROM
is built once.
Builds are deduplicated by tag. This module names no harness.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Sequence

import yaml

from rgym import discovery
from rgym import harness as profiles
from rgym import roots

log = logging.getLogger("rgym.driver")

CORE_IMAGE = "rgym-core:dev"                    # the clock, the gate, the detector and the environments run on it
AGENT_BASE_IMAGE = "rgym-agent-base:dev"
AGENT_DOCKERFILE = "images/agent/Dockerfile"    # the base target and every CLI's
HARNESS_IMAGE_ARG = "RGYM_HARNESS_IMAGE"        # a CLI-neutral task layer's base image
_HARNESS_IMAGE_REFS = ("${" + HARNESS_IMAGE_ARG + "}", "$" + HARNESS_IMAGE_ARG)
# The task layer built on the agent base, which carries no harness: `--harness command`, tagged
# rgym-agent-<task>-command:dev
COMMAND = "command"
# The release of the CLI a harness image holds (images/agent/Dockerfile), for a harness with more than one
VERSION_LABEL = "rgym.harness.version"
# Reusable agent layers (images/agent/layers/<name>/, e.g. the browser affordance): every task layer is built with
# this named build context, so its Dockerfile can `COPY --from=rgym-layers <name>/ …` files from outside its own
# directory. A path relative to the build root.
LAYERS_CONTEXT = ("rgym-layers", "images/agent/layers")
# What every command says on a machine with no docker command (rgym.driver.episode.docker_problem gives the other
# reasons Docker cannot be asked)
NO_DOCKER = "Docker is not reachable: there is no docker command on PATH"


class BuildError(RuntimeError):
    pass


@dataclass(frozen=True)
class ImageBuild:
    key: str                        # name accepted by `rgym build --only`
    tag: str
    dockerfile: str                 # relative to the build context
    target: str | None = None
    needs: tuple[str, ...] = ()     # images that must already be in the local store
    context: str = "."              # relative to the build root, or absolute
    build_args: tuple[tuple[str, str], ...] = ()    # `--build-arg NAME=value`, in order
    contexts: tuple[tuple[str, str], ...] = ()      # `--build-context NAME=path` (BuildKit), in order
    release: Any = None             # a CLI image's, of a profile with release(): where its first need comes from

    def argv(self) -> list[str]:
        cmd = ["docker", "build", "-f", self.dockerfile]
        if self.target:
            cmd += ["--target", self.target]
        for k, v in self.build_args:
            cmd += ["--build-arg", f"{k}={v}"]
        for k, v in self.contexts:
            cmd += ["--build-context", f"{k}={v}"]
        return cmd + ["-t", self.tag, self.context]


def cli_names() -> tuple[str, ...]:
    """Every harness `rgym build --harness` builds an image of its own for: profiles.NAMES but `command`, which
    runs on the agent base."""
    return tuple(n for n in profiles.NAMES if profiles.image(n) is not None)


def _profile(name: str) -> ModuleType:
    p = profiles.get(name) if name in cli_names() else None
    if p is None:
        raise BuildError(f"unknown CLI {name!r}; choose from {', '.join(cli_names())}")
    return p


RE_VERSION = re.compile(r"\d+(\.\d+)+(-[0-9A-Za-z.]+)?")


def tested_version(name: str) -> str | None:
    """The CLI release rgym is tested with, for a harness `rgym build` can install at another one; None for any
    other harness, whose image recipe pins its release."""
    return getattr(profiles.get(name), "VERSION", None)


def split_version(text: str) -> tuple[str, str | None]:
    """`--harness` as given, `NAME` or `NAME@VERSION`: (name, the version or None)."""
    name, at, version = text.partition("@")
    if not at:
        return name, None
    if name not in profiles.NAMES or tested_version(name) is None:
        raise BuildError(f"{text!r}: only {' and '.join(n for n in profiles.NAMES if tested_version(n))} takes a "
                         "version")
    if not RE_VERSION.fullmatch(version):
        raise BuildError(f"{text!r}: a version is written {name}@{tested_version(name)}")
    return name, version


def cli_build(name: str, version: str | None = None) -> ImageBuild:
    """The CLI's image: its target of images/agent/Dockerfile, key `agent-<name>`. It needs what its profile says
    (BUILD_NEEDS), then the agent base image it starts from. `version`: another release of the CLI than the
    profile's VERSION."""
    p = _profile(name)
    r = p.release(version or p.VERSION) if tested_version(name) else None
    return ImageBuild(f"agent-{name}", p.IMAGE, AGENT_DOCKERFILE, target=p.TARGET,
                      needs=(*((r.needs,) if r else p.BUILD_NEEDS), AGENT_BASE_IMAGE),
                      build_args=r.build_args if r else (), release=r)


FIXED: tuple[ImageBuild, ...] = (
    ImageBuild("core", CORE_IMAGE, "images/core/Dockerfile"),
    ImageBuild("agent-base", AGENT_BASE_IMAGE, AGENT_DOCKERFILE, target="base"),
)
# every build `--only` names: the fixed ones, then one per CLI profile
BUILDS: tuple[ImageBuild, ...] = FIXED + tuple(cli_build(n) for n in cli_names())


def context_root() -> Path:
    """The build root of the fixed images: rgym's own content (rgym.roots.first_party), the source tree of a
    checkout or the copy an installed package carries, wherever the command runs from."""
    root = roots.first_party()
    if (root / "images" / "core" / "Dockerfile").is_file():
        return root
    raise BuildError(f"this install of rgym carries no image recipes ({root / 'images/core/Dockerfile'} does not "
                     "exist): install rgym from its git repository, or use a checkout")


def plan(clis: Sequence[str] = (), only: Sequence[str] | None = None) -> list[ImageBuild]:
    """Builds in this order: core, agent-base, then `agent-<cli>` for
    each of `clis`, `NAME` or `NAME@VERSION` (`command` has no image of its own: it runs on the agent base).
    `only` restricts the list to the named builds."""
    versions: dict[str, str | None] = {}
    for c, v in (split_version(c) for c in clis if c != COMMAND):
        v = v or tested_version(_profile(c).NAME)
        if versions.setdefault(c, v) != v:
            raise BuildError(f"{c} is asked for at two versions, and {_profile(c).IMAGE} holds one: build one of them")
    if only:
        unknown = sorted(set(only) - {b.key for b in BUILDS})
        if unknown:
            raise BuildError(f"unknown image(s) {unknown}; choose from {[b.key for b in BUILDS]}")
        builds = {b.key: b for b in (*BUILDS, *(cli_build(c, v) for c, v in versions.items()))}
        return [b for b in builds.values() if b.key in only]
    return [*FIXED, *(cli_build(c, v) for c, v in versions.items())]


def _world(path: str | Path):
    """The world a task's images are read from. `path` is the task's task.yaml (or its folder), whose world is the
    same set of environments under every variant, so its default variant's (else its first) is read; or the
    world.yaml of a world with no task. Either is loaded without its model providers: no image depends on one, and
    a provider that only the user's own folder of provider files defines must not stop a build. The task's name,
    and so its tags, are those its folder has (rgym.discovery.name_of): a task of an installed content package is
    built under the package's prefix."""
    from rgym.manifest import TASK_FILE, load_task, load_world_file      # the manifest imports this module
    p = Path(path)
    if p.is_file() and p.name != TASK_FILE:
        return load_world_file(p, models=False).world()
    task = load_task(p, models=False)
    return task.world(task.default_variant or next(iter(task.variants)))


def env_builds(world_path: str | Path) -> list[ImageBuild]:
    """The environment images of a world: one per environment whose env.yaml
    names a Dockerfile, built after the core image they start from, with the environment's folder as the build
    context (an installed content package's environment: its installed folder)."""
    return env_builds_of(_world(world_path))


def env_builds_of(world) -> list[ImageBuild]:
    """env_builds for a world that is loaded already (rgym.manifest.World), such as a run's."""
    return [ImageBuild(f"env:{e.name}", e.image, str(e.dockerfile), needs=(CORE_IMAGE,), context=str(e.dir))
            for e in world.environments if e.dockerfile is not None]


_RE_FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.IGNORECASE | re.MULTILINE)


def task_tag(name: str) -> str:
    """A task's tag name, the part of an image tag that names the task: its public name with `/` written `.`
    (`relivegym/price-check` -> `relivegym.price-check`; a name without a group is its own tag name)."""
    return name.replace("/", ".")


def task_tag_of(d: str | Path) -> str:
    """The tag name of a task given by its folder: that of the name the folder has (rgym.discovery.name_of). A
    task of an installed content package is under the package's prefix, however its folder was reached; any
    other is named by the path's shape, as an environment's family is: `<…>/tasks/<group>/<name>` gives
    `<group>.<name>`, any other path `<name>`."""
    return task_tag(discovery.name_of(discovery.TASK, d).name)


def _layer_base(name: str) -> tuple[str, str, str]:
    """(name, the image a task layer for `name` starts from, the layer's tag suffix)."""
    if name == COMMAND:
        return COMMAND, AGENT_BASE_IMAGE, f"-{COMMAND}"
    p = _profile(name)
    return p.NAME, p.IMAGE, p.TASK_IMAGE_SUFFIX


def task_image(task: str, cli: str) -> str:
    """The tag of the task's agent layer for one CLI, or for `command`: rgym-agent-<task>-<name>:dev. `task` is
    the task's tag name (task_tag, task_tag_of)."""
    return f"rgym-agent-{task}{_layer_base(cli)[2]}:dev"


def run_image(task_dir: str | Path | None, task: str, harness: str) -> str:
    """The agent's image of a run that names none. A task with an agent layer (`<task folder>/agent/Dockerfile`)
    runs on that layer: task_image for the harness (for `command`, the layer on the agent base), or the one tag
    `rgym-agent-<task>:dev` of a layer with a literal FROM. A task without a layer, and a run of a world with no
    task (`task_dir` None), runs on the harness's own image, `command` on the agent base."""
    df = Path(task_dir) / "agent" / "Dockerfile" if task_dir is not None else None
    if df is not None and df.is_file():
        m = _RE_FROM.search(df.read_text(encoding="utf-8"))
        return task_image(task, harness) if m and m.group(1) in _HARNESS_IMAGE_REFS else f"rgym-agent-{task}:dev"
    return _layer_base(harness)[1]


def task_clis(world_path: str | Path) -> tuple[str, ...]:
    """The harnesses whose task layer the task's runs use: the layers a build makes without `--harness`, in the order
    of rgym.harness.NAMES. `world_path` is the task's task.yaml or its folder; the harnesses are the `agent.harness` of
    each run config the task ships (rgym.manifest.task_configs; read as YAML, not validated: a config that does
    not parse is passed over)."""
    from rgym.manifest import TASK_FILE, task_configs
    p = Path(world_path)
    task_dir = p.parent if p.name == TASK_FILE else p
    harnesses = set()
    for config in task_configs(task_dir).values():
        try:
            raw = yaml.safe_load(config.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        agent = raw.get("agent") if isinstance(raw, dict) else None
        harness = agent.get("harness") if isinstance(agent, dict) else None
        if isinstance(harness, str):
            harnesses.add(harness)
    return tuple(c for c in profiles.NAMES if c in harnesses)


def agent_builds(world_path: str | Path, clis: Sequence[str] = ()) -> list[ImageBuild]:
    """The task's agent layer: `<task directory>/agent/Dockerfile`, built in that
    directory; none when the task has no such Dockerfile. A layer whose first
    `FROM` is `${RGYM_HARNESS_IMAGE}` is one build per CLI of `clis` (default: task_clis),
    `--build-arg RGYM_HARNESS_IMAGE=<the CLI's IMAGE>`, tagged task_image and needing that
    image; for `command` the image is the agent base. One with a literal FROM is
    `rgym-agent-<task>:dev` after that image, whatever `clis` says."""
    world = _world(world_path)
    found = _layer_file(world)
    if found is not None and found[1] in _HARNESS_IMAGE_REFS and not clis:
        clis = task_clis(world_path)
        if not clis:
            log.warning("%s: no --harness was given, and none of the task's own files names a harness to build "
                        "the layer for (rgym-agent-%s-<harness>:dev); the agent layer is not built", found[0],
                        world.task)
    return layer_builds(world, clis)


def _layer_file(world) -> tuple[Path, str | None] | None:
    """The task's agent layer, `<task directory>/agent/Dockerfile`, with the image its first FROM names (None
    when it names none); None for a world with no such file."""
    if world.path is None:
        return None
    df = world.path.parent / "agent" / "Dockerfile"
    if not df.is_file():
        return None
    m = _RE_FROM.search(df.read_text(encoding="utf-8"))
    return df, (m.group(1) if m else None)


def layer_builds(world, clis: Sequence[str]) -> list[ImageBuild]:
    """agent_builds for a world that is loaded already (rgym.manifest.World), such as a run's, and the harnesses
    `clis` as given: a harness-neutral layer is built for each of them, none when `clis` is empty."""
    found = _layer_file(world)
    if found is None:
        return []
    df, base = found
    d = df.parent
    if base not in _HARNESS_IMAGE_REFS:
        return [ImageBuild(f"agent:{world.task}", f"rgym-agent-{world.task}:dev", str(df),
                           needs=(base,) if base else (), context=str(d), contexts=(LAYERS_CONTEXT,))]
    out = []
    for c in dict.fromkeys(clis):
        name, image, _ = _layer_base(c)
        out.append(ImageBuild(f"agent:{world.task}:{name}", task_image(world.task, name), str(df),
                              needs=(image,), context=str(d), build_args=((HARNESS_IMAGE_ARG, image),),
                              contexts=(LAYERS_CONTEXT,)))
    return out


def grader_build(world_path: str | Path) -> ImageBuild | None:
    """The task's grader: the Dockerfile of the grader's folder the task names (`grader/` unless `grader.path`
    says another), tagged `rgym-grader-<task>:dev`, built in that folder; it starts from a public base, so it
    needs nothing of ours. None when the task has no grader. `rgym grade` runs the image (rgym.driver.grade)."""
    return grader_build_of(_world(world_path))


def grader_build_of(world) -> ImageBuild | None:
    """grader_build for a world that is loaded already (rgym.manifest.World), such as a run's."""
    if world.grader is None:
        return None
    return grader_build_in(world.grader.dir, world.task)


def grader_build_in(folder: str | Path, task: str) -> ImageBuild | None:
    """The grader in `folder`, the grader's folder of a loaded task (`World.grader.dir`), whose tag name is `task`:
    its Dockerfile built there as `rgym-grader-<task>:dev`; None when the folder holds no Dockerfile."""
    d = Path(folder)
    df = d / "Dockerfile"
    if not df.is_file():
        return None
    return ImageBuild(f"grader:{task}", f"rgym-grader-{task}:dev", str(df), context=str(d))


def image_exists(tag: str) -> bool:
    r = subprocess.run(["docker", "image", "inspect", tag],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


def label(tag: str, name: str) -> str | None:
    """The label `name` of an image on this machine; None when there is no such image, label or Docker."""
    try:
        r = subprocess.run(["docker", "image", "inspect", "--format", f'{{{{index .Config.Labels "{name}"}}}}', tag],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    return r.stdout.decode("utf-8", "replace").strip() or None if r.returncode == 0 else None


def _layers(tag: str) -> list[str] | None:
    """The file system layers of an image on this machine; None when Docker names none."""
    try:
        r = subprocess.run(["docker", "image", "inspect", "--format", "{{json .RootFS.Layers}}", tag],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError):
        return None


def outdated(b: ImageBuild) -> bool:
    """Whether a task's layer on this machine (a build of layer_builds) was built on another image than the one that
    now has its base's tag: its harness image was rebuilt, with another release of the CLI for one. Said only of a
    Dockerfile whose last stage starts from that base, and only when both images are here."""
    refs = _RE_FROM.findall(Path(b.dockerfile).read_text(encoding="utf-8"))
    if not refs or refs[-1] != refs[0]:
        return False
    base, layer = _layers(b.needs[0]), _layers(b.tag)
    return bool(base and layer) and layer[:len(base)] != base


_RE_ABSENT = re.compile(r"no such manifest|manifest unknown|not found", re.I)


def _absent(ref: str) -> bool:
    """Whether the registry answers that it has no image `ref`; False when it has it or gives no answer."""
    try:
        r = subprocess.run(["docker", "manifest", "inspect", ref], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError:
        return False
    return r.returncode != 0 and _RE_ABSENT.search(r.stderr.decode("utf-8", "replace")) is not None


def _obtain(b: ImageBuild, *, root: Path, run: Callable[..., subprocess.CompletedProcess]) -> None:
    """Put the image a CLI's image is built from (ImageBuild.release) in the local store: download the published one,
    or compile it here when the registry has none for this release."""
    r = b.release

    def ok(*argvs: Sequence[str]) -> bool:
        try:
            return all(run(list(argv), cwd=root).returncode == 0 for argv in argvs)
        except FileNotFoundError as e:
            raise BuildError(NO_DOCKER) from e
    if r.build_args and _absent(r.published):       # the release rgym is tested with is always published
        print(f"rgym: {r.published} is not published: compiling {r.needs} here, once, which takes 20 to 50 minutes",
              file=sys.stderr, flush=True)
        if not ok(r.compile):
            raise BuildError(f"{r.needs}: `{' '.join(r.compile)}` failed in {root}")
        return
    print(f"rgym: downloading {r.published}", file=sys.stderr, flush=True)
    if not ok(["docker", "pull", r.published], ["docker", "tag", r.published, r.needs]):
        raise BuildError(f"{r.published} could not be downloaded. {b.tag} needs it: run the command again, or "
                         f"compile it here, which takes 20 to 50 minutes: `{' '.join(r.compile)}` in {root}")


def _hint(dep: str, root: Path) -> str:
    """How to make a missing image: a CLI's own command for what its image is built from (BUILD_HINTS), run in
    the build root `root`, `rgym build --harness <name>` for a CLI's image, else `rgym build`."""
    for name in cli_names():
        p = _profile(name)
        if dep in p.BUILD_HINTS:
            return f"`{p.BUILD_HINTS[dep]}` in {root}"
        if dep == p.IMAGE:
            return f"`rgym build --harness {name}`"
    return "`rgym build`"


def build(clis: Sequence[str] = (), only: Sequence[str] | None = None, *, root: Path | None = None,
          run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
          exists: Callable[[str], bool] = image_exists, worlds: Sequence[str | Path] = ()) -> list[str]:
    """Run the builds; docker's output goes straight to the terminal.
    Returns the tags built. Raises BuildError on the first failure.
    `clis`: also build those harnesses' images, each `NAME` or `NAME@VERSION`. `worlds`: the files that declare
    tasks (_world); also build each one's environment images and the task's agent layer (for each of
    `clis`, default the harnesses the task's own files name; `only` does not limit them)
    and grader image, last. A tag is built once."""
    root = Path(root) if root is not None else context_root()
    builds = plan(clis, only)
    names = [split_version(c)[0] for c in clis]
    for w in worlds:
        builds += env_builds(w)
        builds += agent_builds(w, names)
        g = grader_build(w)
        if g is not None:
            builds.append(g)
    return run_builds(builds, root=root, run=run, exists=exists)


def run_builds(builds: Sequence[ImageBuild], *, root: Path | None = None,
               run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
               exists: Callable[[str], bool] | None = None,
               before: Callable[[ImageBuild], None] | None = None) -> list[str]:
    """Run `builds` one after another, in their order, each tag once: what `rgym build` and a run's own builds
    (rgym.driver.needs.prepare) both do. A build's `needs` must be built earlier in the list or be in the local
    image store (`exists`, by default image_exists). `root` is the build root, which a relative Dockerfile,
    context or named context is read from (a task layer's LAYERS_CONTEXT is one): by default rgym's own content
    (context_root). The image a CLI's image is built from is downloaded, or compiled, when it is not there (_obtain).
    `before` is called with each build as it starts. Returns the tags built; raises BuildError on the first
    failure."""
    root = Path(root) if root is not None else context_root()
    exists = image_exists if exists is None else exists
    seen: set[str] = set()
    built: list[str] = []
    for b in [b for b in builds if not (b.tag in seen or seen.add(b.tag))]:
        if not (root / b.dockerfile).is_file():
            raise BuildError(f"{b.tag}: {b.dockerfile} does not exist under {root}")
        for dep in b.needs:
            if dep in built:
                continue
            if exists(dep):
                continue
            if b.release is None or dep != b.release.needs:
                raise BuildError(f"{b.tag} needs {dep} in the local image store; build it first with "
                                 f"{_hint(dep, root)}")
            _obtain(b, root=root, run=run)
        if before is not None:
            before(b)
        try:
            r = run(b.argv(), cwd=root)
        except FileNotFoundError as e:
            raise BuildError(NO_DOCKER) from e
        if r.returncode != 0:
            raise BuildError(f"{b.tag}: `{' '.join(b.argv())}` exited {r.returncode}")
        built.append(b.tag)
    return built
