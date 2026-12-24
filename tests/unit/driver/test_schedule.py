"""A run's schedule: the commands and crontab lines a schedule writes itself beside its wakes, and the resolved
schedule, in which every wake is the crontab line or the command it stands for."""

import subprocess
from dataclasses import replace
from types import SimpleNamespace

from rgym import manifest
from rgym.driver import compose, run
from rgym.harness import cron, firing

AGENT = manifest.Agent(id="a0", image="rgym-agent-codex:dev", cron=True, profile="codex")
WAKES = {"first_run": "setup", "restart_wake": "hourly", "wakes": [
    {"id": "setup", "limit": "3h", "message": None, "workdir": "/workspace/desk"},
    {"id": "hourly", "cron": "5 * * * *", "message": None}]}
OWN = {"start": ["cd /workspace && python3 tools/warmup.py"],
       "crontab": ["*/5 * * * * cd /workspace && date +\\%s >>ticks"],        # `\%`: a `%` as cron wants it
       "restart": ["cd /workspace && python3 tools/warmup.py --after-restart"]}


def _schedule(block, agent=AGENT):
    e = manifest._Errors()
    return manifest._session(block, agent, e), [str(p) for p in e.items]


def test_a_schedule_reads_its_own_commands_and_lines_beside_its_wakes():
    assert manifest.SCHEDULE_KEYS == ("first_run", "wakes", "start", "crontab", "restart", "thread", "restart_wake",
                                      "workdir_crontabs")
    s, problems = _schedule({**WAKES, **OWN})
    assert not problems, problems
    assert (s.start, s.crontab_extra, s.restart) == tuple(tuple(OWN[k]) for k in ("start", "crontab", "restart"))
    assert (s.policy, s.crontab, s.first_run, s.restart_wake) == ("cron", "seeded", "setup", "hourly")
    # the runner starts a command and a first-run wake itself: neither needs the cron service, nor a crontab
    off = replace(AGENT, cron=False)
    only, problems = _schedule({"start": OWN["start"], "first_run": "setup", "wakes": WAKES["wakes"][:1]}, off)
    assert not problems and (only.crontab, only.start) == ("none", tuple(OWN["start"]))
    assert run.starts_at_begin(SimpleNamespace(session=replace(only, first_run=())))
    assert not run.starts_at_begin(SimpleNamespace(session=manifest.Session()))


def test_any_wake_id_is_a_wake_s_and_no_word_of_first_run_is_reserved():
    s, problems = _schedule({"first_run": "immediate", "wakes": [
        {"id": "immediate", "limit": "1h", "message": None}, {"id": "next_slot", "cron": "0 * * * *", "message": None}]})
    assert not problems, problems
    assert s.first_run == "immediate" and [w.id for w in s.first_wakes()] == ["immediate"]
    assert _schedule({"wakes": WAKES["wakes"]})[0].first_run == ()


def test_what_a_schedule_may_not_hold_is_refused_at_its_place():
    off = replace(AGENT, cron=False)
    first_only = {"first_run": "setup", "wakes": WAKES["wakes"][:1]}
    for block, agent, place in (
        ({"crontab": ["0 * * * * date +%s"]}, AGENT, "agent.schedule.crontab[0]"),          # a bare %
        ({"crontab": ["0 * * * * date +\\\\%s"]}, AGENT, "agent.schedule.crontab[0]"),       # an escaped backslash
        ({"crontab": ["@reboot true"]}, AGENT, "agent.schedule.crontab[0]"),
        ({"start": ["first\nsecond"]}, AGENT, "agent.schedule.start[0]"),
        ({"start": "python3 main.py"}, AGENT, "agent.schedule.start"),
        ({"restart": ["x" * (manifest.MAX_START_COMMAND + 1)]}, AGENT, "agent.schedule.restart[0]"),
        ({"thread": "last", "start": ["true"]}, AGENT, "agent.schedule.thread"),            # no wake to continue
        ({"thread": "last", **WAKES}, AGENT, "agent.schedule.thread"),                      # two
        ({**WAKES, "first_run": "next_slot"}, AGENT, "agent.schedule.first_run"),           # ids only
        ({"wakes": WAKES["wakes"][:1]}, AGENT, "agent.schedule.wakes[0]"),                  # it never starts
        ({**WAKES, "workdir_crontabs": True}, AGENT, "agent.schedule.wakes[1].cron"),
        ({**first_only, "workdir_crontabs": True, "crontab": OWN["crontab"]}, AGENT, "agent.schedule.crontab"),
        (WAKES, off, "agent.schedule"),                                                     # a wake with cron
        ({"crontab": OWN["crontab"]}, off, "agent.schedule"),
        ({**first_only, "workdir_crontabs": True}, off, "agent.schedule"),
    ):
        problems = _schedule(block, agent)[1]
        assert place in [p.split(":")[0] for p in problems], (block, problems)
    assert "\\%" in " ".join(_schedule({"crontab": ["0 * * * * date +%s"]})[1])            # says how to write it


def test_the_resolved_schedule_lists_the_wakes_entries_then_the_schedule_s_own():
    s, problems = _schedule({**WAKES, **OWN})
    r = manifest.resolve_schedule(SimpleNamespace(agent=AGENT, session=s))
    assert not problems and r.harness == "codex" and r.header == firing.CRONTAB_HEADER
    assert [(x.wake, x.workdir) for x in r.start] == [("setup", "/workspace/desk"), (None, "/workspace")]
    assert [x.wake for x in r.crontab] == [x.wake for x in r.restart] == ["hourly", None]
    assert [x[1].text for x in (r.start, r.crontab, r.restart)] == [OWN[k][0] for k in ("start", "crontab", "restart")]
    # a command reads its minute as a crontab line does, without cron's escape: the restart command of `hourly`
    # is what cron runs for its line
    line, command = r.crontab[0].text, r.restart[0].text
    assert line.startswith("5 * * * * cd /workspace && flock -n ") and firing.CRON_WHEN in line
    assert command == line.split(" ", 5)[5].replace("\\%", "%") and firing.START_WHEN in command
    assert r.start[0].text.startswith("cd /workspace/desk && ") and firing.START_WHEN in r.start[0].text
    assert r.crontab_text().splitlines() == [*firing.CRONTAB_HEADER, line, OWN["crontab"][0]]
    doc = r.as_json()
    assert list(doc) == ["schema", "harness", "crontab", "start", "restart", "workdir_crontabs"]
    assert doc["schema"] == "rgym/schedule/v1" and doc["crontab"]["installed"] is True
    assert doc["crontab"]["lines"][1] == {"line": OWN["crontab"][0], "wake": None}
    assert doc["start"][0] == {"wake": "setup", "workdir": "/workspace/desk", "command": r.start[0].text}
    # a schedule written `null` has nothing in it, and each wake's own folder is listed with workdir_crontabs
    nothing = manifest.resolve_schedule(SimpleNamespace(agent=AGENT, session=_schedule(None)[0]))
    assert (nothing.crontab, nothing.start, nothing.restart, nothing.crontab_text()) == ((), (), (), None)
    folders = _schedule({"workdir_crontabs": True, "first_run": "setup", "wakes": WAKES["wakes"][:1]})[0]
    doc = manifest.resolve_schedule(SimpleNamespace(agent=AGENT, session=folders)).as_json()
    assert (doc["crontab"]["installed"], doc["workdir_crontabs"]) == (False, ["/workspace/desk"])


def test_a_crontab_is_seeded_only_when_the_schedule_has_a_line(smoke, load):
    def crontab(x):
        return {target: text for _, target, text in compose.seed_configs(x)}.get(f"{compose.SEED_DIR}/crontab")
    cfg = smoke.codex("sim")
    cfg["agent"].update(cron=True, schedule={"first_run": "setup",
                                             "wakes": [{"id": "setup", "limit": "1h", "message": None}]})
    x = load(cfg)
    assert x.session.crontab == "none" and crontab(x) is None           # only a first run: the agent has no crontab
    cfg["agent"]["schedule"]["crontab"] = ["@daily true"]
    own = load(cfg)
    assert crontab(own).splitlines() == [*firing.CRONTAB_HEADER, "@daily true"]
    # a line needs no wake: the schedule's own lines are installed for the user's own program too
    bare = smoke("sim")
    bare["agent"].update(cron=True, schedule={"crontab": ["@daily true"]})
    assert crontab(load(bare)) == crontab(own)
    assert crontab(load(smoke("sim"))) is None                           # no schedule at all


def test_a_started_command_s_output_is_kept_in_its_log(tmp_path):
    log = tmp_path / "cron-logs" / "start.log"                           # its folder is made when missing
    argv = cron.job_argv("echo out; echo err >&2", firing.CRONTAB_HEADER, home=str(tmp_path), log=str(log))
    for _ in range(2):
        done = subprocess.run(argv, capture_output=True, check=True)
        assert (done.stdout, done.stderr) == (b"", b"")
    assert log.read_text() == "out\nerr\nout\nerr\n"                     # appended, both streams
    (tmp_path / "taken").write_text("")                                  # a log that cannot be opened
    argv = cron.job_argv("echo out", firing.CRONTAB_HEADER, home=str(tmp_path), log=str(tmp_path / "taken" / "x.log"))
    assert subprocess.run(argv, capture_output=True, check=True).stdout == b"out\n"     # the command runs anyway
