"""What a recipe imports (src/rgym/recipe.py): the client, against a transport of the test's own. No request
leaves the machine; this is also how a recipe's own test stands in for its source."""

import json

import pytest

from rgym import recipe


def test_a_client_says_only_its_name_keeps_its_rate_and_its_answers_and_ends_the_recipe_by_the_answer(tmp_path):
    asked, slept, progress = [], [], []
    answers = [(503, {}, b"busy"), (200, {"Content-Type": "application/json"}, json.dumps({"rows": [1, 2]}).encode()),
               (451, {}, b""), (404, {}, b""), OSError("no route"), OSError("no route")]

    def source(url, headers, timeout):
        asked.append((url, dict(headers)))
        answer = answers.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    run = recipe.Run(tmp_path / "out", tmp_path / "work", ["toy-a-v1"], None, transport=source, sleep=slept.append,
                     log=progress.append)
    client = run.client("Toy", "https://toy.invalid/api", per_second=1000, retries=1)

    # a busy answer is asked again; the second answer is kept under --work, so the same URL is not asked twice
    assert client.get_json(client.url, {"page": 1}) == {"rows": [1, 2]}
    assert client.get_json(client.url, {"page": 1}) == {"rows": [1, 2]}
    assert [url for url, _ in asked] == ["https://toy.invalid/api?page=1"] * 2 and 1.0 in slept and progress
    # every request says the client's name and nothing about who runs it
    assert all(h == {"User-Agent": recipe.client_name(), "Accept-Encoding": "gzip"} for _, h in asked)
    assert recipe.client_name().startswith("rgym-recipe/")
    with pytest.raises(ValueError):
        run.client("Other", "https://toy.invalid/", per_second=1, headers={"From": "someone"})
    line = run.report()["sources"][0]
    assert (line["name"], line["requests"], line["cached"]) == ("Toy", 2, 1) and line["first_wall_iso"]

    # the answers that end a recipe, each with its exit code
    for url, error in (("/refused", recipe.Unreachable), ("/gone", recipe.Gone), ("/nowhere", recipe.Unreachable)):
        with pytest.raises(error) as err:
            client.get("https://toy.invalid" + url)
        assert err.value.code == {recipe.Unreachable: 4, recipe.Gone: 3}[error]
    assert not answers

    # the limiter: five calls at four a second take one second
    now = [100.0]
    limiter = recipe.RateLimiter(4, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    for _ in range(5):
        limiter.wait()
    assert now[0] == pytest.approx(101.0)
