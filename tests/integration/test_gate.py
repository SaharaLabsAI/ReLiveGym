"""Stack tests 3d and 3f: what the agent reaches through the gate, and what it cannot reach."""

import json
from email.utils import parsedate_to_datetime

import pytest

pytestmark = pytest.mark.docker

WORLD_SCRIPT = """
stamp D0
curl -sS -D- https://echo.example/now
echo "RC_ECHO $?"
stamp D1
curl -sS https://unlisted.example/
echo "RC_UNLISTED $?"
curl -sS --max-time 5 https://1.1.1.1/
echo "RC_IP $?"
"""


@pytest.mark.parametrize("preset", ["T", "F", "R"])
def test_3d_listed_host_unlisted_host_ip_literal(episode, experiment, kit, preset):
    ep = episode(experiment(preset))
    res, _ = kit.run(ep, WORLD_SCRIPT, timeout_s=120)
    out = res.stdout.replace("\r\n", "\n")

    # listed host: the echo service answers with the gate's page time
    assert kit.mark(out, "RC_ECHO") == "0", res.stderr
    response = out.split("\nHTTP/", 1)[1].split("\nRC_ECHO", 1)[0]
    head, _, body = response.partition("\n\n")
    headers = {k.strip().lower(): v.strip()
               for k, v in (line.split(":", 1) for line in head.splitlines()[1:])}
    t = kit.iso_ns(body)
    assert kit.stamp(out, "D0") - 10 ** 6 <= t <= kit.stamp(out, "D1")
    assert abs(parsedate_to_datetime(headers["date"]).timestamp() - t / 1e9) <= 1
    assert headers["server"] == "nginx"

    ledger = list(ep.ledger())
    begin = kit.rows(ledger, ev="http_begin", host="echo.example", method="GET", path="/now",
                     route="echo", kind="env", leg="agent")
    assert begin, ledger
    done = kit.rows(ledger, ev="http", rid=begin[0]["rid"], status=200, outcome="ok")
    assert done and done[0]["seq"] > begin[0]["seq"]

    # unclaimed host that does not exist: no DNS answer (curl 6 = could not resolve). In sim the
    # default environment knows no names; in real mode the upstream resolver says NXDOMAIN.
    assert kit.mark(out, "RC_UNLISTED") == "6"
    if preset == "R":
        assert kit.rows(ledger, ev="dns", qname="unlisted.example", reason="nxdomain_upstream")
    else:
        assert kit.rows(ledger, ev="refused", stage="dns", host="unlisted.example")

    # IP literal: nothing routes outside the episode (curl 7 = failed to connect)
    assert kit.mark(out, "RC_IP") == "7"


CONNECT_SCRIPT = """
python3 -c '
import socket
for port in (22, 53, 80, 2375):
    s = socket.socket()
    s.settimeout(2)
    try:
        s.connect(("10.88.{x}.1", port))
        print("CONNECT", port, "connected")
    except OSError as e:
        print("CONNECT", port, type(e).__name__)
'
echo "HOSTS $(getent hosts echo.example)"
curl -s --max-time 2 http://10.88.{x}.2:7001/health
echo "RC_CONTROL $?"
"""


def test_3f_agent_network_is_closed(episode, experiment, kit):
    ep = episode(experiment("T"))
    x = json.loads((ep.dir / "episode.json").read_text())["subnet_x"]
    res, _ = kit.run(ep, CONNECT_SCRIPT.format(x=x), timeout_s=120)

    # the bridge has no host-side address (`isolated` gateway mode): no Docker-host service at .1
    connects = kit.marks(res.stdout, "CONNECT")
    assert len(connects) == 4
    assert not [c for c in connects if c.endswith("connected")], connects

    # the gate's static address works with `isolated`
    assert kit.mark(res.stdout, "HOSTS").split()[0] == f"10.88.{x}.2"

    # the gate's control port is not reachable from agentnet
    assert kit.mark(res.stdout, "RC_CONTROL") != "0"
    assert '"ok"' not in res.stdout
