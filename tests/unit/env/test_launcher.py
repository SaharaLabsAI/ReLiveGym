"""`python -m rgym.env <entry>`: a class is served with the runtime's run(), a module alone runs as a program."""
from rgym.env import __main__ as launcher
from rgym.env import runtime


def test_a_class_entry_is_served_and_anything_else_is_refused(tmp_path, monkeypatch, capsys):
    (tmp_path / "desk_env.py").write_text("from rgym.env.runtime import Environment\n"
                                          "class Desk(Environment):\n    pass\n"
                                          "class Other:\n    pass\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    served = []
    monkeypatch.setattr(runtime, "run", served.append)
    assert launcher.main(["desk_env:Desk"]) == 0 and [c.__name__ for c in served] == ["Desk"]
    assert launcher.main(["desk_env:Other"]) == 2 and "not an Environment" in capsys.readouterr().err
    assert launcher.main([]) == 2 and served[1:] == []


def test_a_module_entry_runs_as_a_program(tmp_path, monkeypatch):
    (tmp_path / "plain_env.py").write_text("import pathlib, sys\n"
                                           "pathlib.Path(sys.argv[0]).with_suffix('.ran').write_text(__name__)\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr("sys.argv", ["rgym.env", "plain_env"])
    assert launcher.main(["plain_env"]) == 0
    assert (tmp_path / "plain_env.ran").read_text() == "__main__"


def test_help_prints_the_usage_line_and_a_flag_is_never_run_as_a_module(capsys):
    assert launcher.main(["--help"]) == 0 and capsys.readouterr().out.startswith("usage: python -m rgym.env ")
    assert launcher.main(["--version"]) == 2 and capsys.readouterr().err.startswith("usage: ")
