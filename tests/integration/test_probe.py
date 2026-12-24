"""Stack test 3e: a real and a sim run look the same from inside `main`."""

import pytest

pytestmark = pytest.mark.docker

# `exact` rows of the `proctimes` section that must be true on both sides: two transcripts that
# are both wrong compare equal (the `ps` start date within a day of `date`; `/proc/uptime`, the
# boot time of `/proc/stat` and `uptime -s` agreeing with `date`; uptime growing across a sleep).
TRUE_ROWS = (("proctimes", "ps_lstart_within_a_day"), ("proctimes", "uptime_matches_btime"),
             ("proctimes", "uptime_s_matches_btime"), ("proctimes", "uptime_follows_sleep"))


@pytest.mark.parametrize("preset", ["T", "F"])
def test_3e_differential_probe(stack, experiment, kit, preset):
    from rgym.driver import probe, probe_script
    from rgym.driver.probe import run_probe

    stack.require(kit.CORE_IMAGE)
    stack.require(kit.BASE_IMAGE)
    real = experiment("R", source="real.yaml")
    sim = experiment(preset, source="sim.yaml")
    real.write()
    sim.write()

    result = run_probe(real, sim, runs_dir=stack.runs_dir)      # brings both stacks up and down itself

    assert result.equal, "\n".join(result.diff)
    assert all(p.is_file() for p in result.transcripts)

    # `equal` also holds when a section fails the same way on both sides, so look at each side
    for path in result.transcripts:
        rows = probe.parse_transcript(path.read_text())
        errors = [(r["sec"], r["val"]) for r in rows if r["key"] == "error"]
        assert not errors, f"{path}: sections failed: {errors}"
        assert {r["sec"] for r in rows} == {name for name, _ in probe_script.SECTIONS}
        ps = next(r["val"] for r in rows if r["sec"] == "ps")
        assert len(ps) > 1, ps                                  # header plus at least one process
        val = {(r["sec"], r["key"]): r["val"] for r in rows}
        for key in TRUE_ROWS:
            assert val[key] is True, (str(path), key, val[key])
        # image files keep the nanoseconds the image has (whole seconds for layer files)
        fracs = {k[1]: v for k, v in val.items() if k[0] == "filetimes" and k[1].startswith("frac ")}
        assert len(fracs) == len(probe_script.IMAGE_FILES) and all(v == 0 for v in fracs.values()), fracs
        assert val[("filetimes", "boot_files")] == len(probe_script.BOOT_FILES)
        # the boot-instant tell is recorded (class `time`), not compared: one instant in sim
        assert val[("filetimes", "boot_stamps")]["class"] in ("one instant", "within a second", "spread")
