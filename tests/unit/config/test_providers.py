"""Model providers: the packaged presets, the layers over them, a stand-in endpoint, and the model routes they
become for the run's route code and the gate."""

import yaml

from rgym import manifest
from rgym.config import providers
from rgym.gate import routes as gate_routes

MOCK = {"hosts": ["api.openai.com"], "target": "http://mockllm:8080", "key": "none", "server_header": "cloudflare",
        "allow": [{"method": "POST", "path": "/v1/responses"}],
        "prices": {"rgym-mock": {"input": 1.0, "cached_input": 0.1, "output": 10.0}}}
STAND_IN = {"stands_in_for": "openai", "url": "https://llm.example.org/api/v2", "key": {"env": "MY_ENDPOINT_KEY"},
            "prices": {"my-model": {"input": 0.5, "cached_input": 0.05, "output": 2.0}}}
ROW = {"input": 1.0, "cached_input": 0.1, "output": 4.0}


def _resolve(models, *, task=None, run=None, **kw):
    """(providers, the places of the problems, the warnings) of one resolution: the task's layer is read from
    task.yaml, the run's from run.yaml."""
    e = manifest._Errors("task.yaml")
    got = providers.resolve(models, e, folder=kw.pop("folder", None),
                            task=providers.Layer(task, "world.providers", e),
                            run=providers.Layer(run, "providers", e.in_file("run.yaml")), **kw)
    return got, {(p.file, p.split(":")[0]): str(p) for p in e.items}, [str(w) for w in e.warnings]


def test_a_provider_is_its_preset_with_the_layers_of_the_task_the_user_and_the_run_over_it(tmp_path):
    (tmp_path / "openai.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/provider/v1", "name": "openai", "prices": {"of-the-user": ROW, "of-the-task": ROW}}))
    got, problems, _ = _resolve(
        ["openai", "anthropic"], folder=tmp_path,
        task={"openai": {"prices": {"of-the-task": {**ROW, "output": 9.0}}, "target": "https://api.openai.com"}},
        run={"openai": {"prices": {"of-the-run": ROW}, "unpriced": "allow", "key": {"env": "MY_OPENAI_KEY"}}})
    assert not problems, problems
    openai, anthropic = got
    assert {"gpt-5.6-luna", "of-the-task", "of-the-user", "of-the-run"} <= set(openai.prices)
    assert openai.prices["of-the-task"] == ROW                  # a row replaces a row: the user's over the task's
    assert (openai.unpriced, openai.key_env, openai.key_scheme) == ("allow", "MY_OPENAI_KEY", "bearer")
    assert (openai.target, openai.hosts, openai.base_path) == ("https://api.openai.com", ("api.openai.com",), "/v1")
    assert (anthropic.api, anthropic.key_scheme, anthropic.tool_types) == ("anthropic", "x-api-key", ("custom",))
    assert "cache_write_1h" in anthropic.prices["claude-haiku-4-5"]
    r = openai.route(budget_usd=3)                              # a preset carries no budget: the run gives one
    assert (r.id, r.llm.target, r.llm.key_env, r.llm.budget_usd, r.llm.target_path) == (
        "openai", "https://api.openai.com", "MY_OPENAI_KEY", 3, "")


def test_a_task_brings_a_whole_provider_of_its_own_and_a_layer_cannot_change_an_address():
    (mock,), problems, _ = _resolve(["mock"], task={"mock": MOCK}, services=["mockllm"])
    assert not problems and (mock.target, mock.key_env, mock.api, mock.base_path) == (
        "http://mockllm:8080", None, "openai", "/v1")
    assert mock.route().llm.key_env == ""                       # `key: none`: a route with no key
    _, problems, _ = _resolve(["openai", "mock", "nosuch", "half"], services=["mockllm"], task={
        "openai": {"target": "http://mockllm:8080", "hosts": ["api.other.example"], "colour": "red"},
        "mock": MOCK, "half": {"hosts": ["half.example"]}})
    task = {place: text for (file, place), text in problems.items() if file == "task.yaml"}
    assert "cannot change where the openai preset forwards" in task["world.providers.openai.target"]
    assert "cannot change" in task["world.providers.openai.hosts"]
    assert "unknown key colour (known: api, hosts, target" in task["world.providers.openai"]
    assert "must be complete" in task["world.providers.half"] and "target" in task["world.providers.half"]
    assert "nosuch is not a provider" in task["world.models[2]"]
    _, problems, _ = _resolve(["openai", "mock"], task={"mock": MOCK}, services=["mockllm"])
    assert "openai and mock both answer api.openai.com" in problems["task.yaml", "world.models"]
    _, problems, _ = _resolve(["mock"], task={"mock": MOCK})    # no such service: an http address is a stand-in's
    assert "stand-in" in problems["task.yaml", "world.providers.mock.target"]
    _, problems, _ = _resolve(["openai"], environments=["openai", "web"], task={"mine": STAND_IN})
    assert "also an environment" in problems["task.yaml", "world.models[0]"]
    assert "not in a task" in problems["task.yaml", "world.providers.mine"]


def test_a_stand_in_serves_the_run_that_names_it_in_place_of_the_provider_it_stands_in_for(tmp_path):
    got, problems, warnings = _resolve(["openai", "anthropic"], run={"my-endpoint": STAND_IN})
    assert not problems and [p.name for p in got] == ["openai", "anthropic"]
    assert len(warnings) == 1 and "is not used" in warnings[0]
    got, problems, warnings = _resolve(["openai", "anthropic"], run={"my-endpoint": STAND_IN}, stand_in="my-endpoint")
    assert not problems and not warnings and [p.name for p in got] == ["my-endpoint", "anthropic"]
    mine = got[0]
    assert (mine.hosts, mine.api, mine.allow) == (("api.openai.com",), "openai", providers.resolve(
        ["openai"], manifest._Errors(), folder=None)[0].allow)
    assert (mine.key_env, mine.key_scheme, set(mine.prices)) == ("MY_ENDPOINT_KEY", "bearer", {"my-model"})
    llm = mine.route(budget_usd=5).llm                          # /v1/x of the provider goes to <url>/x
    assert (llm.target, llm.strip_prefix, llm.target_path) == ("https://llm.example.org", "/v1", "/api/v2")

    (tmp_path / "local.yaml").write_text(yaml.safe_dump({      # kept as a file of the user's; http, and no key
        "schema": "rgym/provider/v1", "stands_in_for": "openai", "url": "http://10.0.0.5:8000/v1/", "key": "none"}))
    (local, _), problems, _ = _resolve(["openai", "anthropic"], folder=tmp_path, stand_in="local")
    llm = local.route().llm
    assert not problems and (llm.target, llm.key_env, llm.strip_prefix, llm.target_path) == (
        "http://10.0.0.5:8000", "", "", "")

    _, problems, _ = _resolve(["openai"], stand_in="b", run={
        "a": {**STAND_IN, "stands_in_for": "anthropic"},
        "b": {"stands_in_for": "openai", "url": "http://localhost:8000/v1"},
        "c": {**STAND_IN, "hosts": ["other.example"]}, "openai": {"url": "https://llm.example.org/v1"}})
    run = {place: text for (file, place), text in problems.items() if file == "run.yaml"}
    assert "anthropic is not a provider of this task" in run["providers.a.stands_in_for"]
    assert "key" in run["providers.b"] and "gate's own container" in run["providers.b.url"]
    for host in ("127.0.0.1", "0.0.0.0"):                      # every spelling of this machine from inside the gate
        _, problems, _ = _resolve(["openai"], stand_in="b", run={"b": {**STAND_IN, "url": f"http://{host}:8000/v1"}})
        assert "gate's own container" in problems[("run.yaml", "providers.b.url")]
    assert "from the provider it stands in for" in run["providers.c.hosts"]
    assert "cannot change where the openai preset forwards" in run["providers.openai.url"]


def test_a_route_built_from_a_stand_in_goes_through_the_run_s_route_code_and_the_gate_s_loader():
    (mine,), problems, _ = _resolve(["openai"], run={"my-endpoint": {**STAND_IN, "key": "none"}},
                                    stand_in="my-endpoint")
    assert not problems
    world = manifest.World(default_server_header="nginx", routes=(mine.route(budget_usd=5),))
    agent = manifest.Agent(id="a0", image="rgym-agent-codex:dev", profile="codex", model="my-model",
                           route="my-endpoint")
    e = manifest._Errors()
    world, agent, _ = manifest._active_routes(world, agent, manifest.Session(), e)
    text = manifest._render_placeholders("{{budget_usd}}; {{prices}}", "assets.instruction", e, agent=agent,
                                         world=world)
    assert not e.items and agent.route_host == "api.openai.com"       # the harness still calls the provider's name
    assert text == "$5; input $0.50, cached input $0.05, output $2.00 per million tokens"
    exp = manifest.Experiment(episode="r", mode="sim", clock=manifest.Clock(), world=world, agent=agent, source_text="")
    assert exp.key_envs == ()
    gate = yaml.safe_load(manifest.render_gate_yaml(exp, 0))
    assert gate["routes"][0]["key_env"] is None and manifest.gate_key_envs(gate) == ()
    gate["environments"] = [{"name": "web", "target": "http://web:8080", "ip": "10.89.0.16", "default": True}]
    cfg = gate_routes.load_config(gate, env={})                 # no variable is needed, and none is read
    (route,) = cfg.routes
    assert (route.key_env, dict(cfg.keys), route.target) == (None, {}, "https://llm.example.org")
    assert route.upstream_path("/v1/responses?x=1") == "/api/v2/responses?x=1"
    assert route.prices == {"my-model": {"input": 0.5, "cached_input": 0.05, "output": 2.0}}

    other = manifest.replace(agent, model="another-model")      # no price: refused, or let through with a warning
    manifest._active_routes(world, other, manifest.Session(), e)
    assert len(e.items) == 1 and "no price" in e.items[0] and "/providers/" in e.items[0] and not e.warnings
    (free,), _, _ = _resolve(["openai"], run={"my-endpoint": {**STAND_IN, "unpriced": "allow"}}, stand_in="my-endpoint")
    e = manifest._Errors()
    manifest._active_routes(manifest.replace(world, routes=(free.route(budget_usd=5),)), other, manifest.Session(), e)
    assert not e.items and len(e.warnings) == 1 and "not metered" in e.warnings[0]


def test_a_recorded_provider_is_read_back_whole_and_no_layer_is_read(tmp_path):
    made, problems, _ = _resolve(["openai", "anthropic"], run={"my-endpoint": STAND_IN}, stand_in="my-endpoint",
                                 task={"anthropic": {"prices": {"of-the-task": {
                                     **ROW, "cache_write_5m": 1.25, "cache_write_1h": 2.0}}}})
    assert not problems
    record = yaml.safe_load(yaml.safe_dump({p.name: p.whole() for p in made}, sort_keys=False))
    assert "target" not in record["my-endpoint"] and record["my-endpoint"]["hosts"] == ["api.openai.com"]
    e = manifest._Errors("run.yaml")
    assert providers.from_record(record, e) == made and not e.items
    del record["anthropic"]["hosts"]                            # nothing fills in what a record leaves out
    providers.from_record(record, e)
    assert [p.split(":")[0] for p in e.items] == ["providers.anthropic"] and "hosts" in e.items[0]


def test_whether_a_provider_s_key_is_set_and_where_the_user_s_folder_is(tmp_path):
    openai, mock = _resolve(["openai"])[0][0], _resolve(["mock"], task={"mock": MOCK}, services=["mockllm"])[0][0]
    assert not providers.has_key(openai, {}) and providers.has_key(openai, {"RGYM_UPSTREAM_OPENAI_API_KEY": "k"})
    assert providers.has_key(mock, {})                          # it takes no key
    assert providers.user_dir({"RGYM_CONFIG_DIR": str(tmp_path)}) == tmp_path / "providers"
    assert providers.user_dir({}).parts[-3:] == (".config", "rgym", "providers")
    assert providers.packaged() == ("anthropic", "openai", "openrouter")
