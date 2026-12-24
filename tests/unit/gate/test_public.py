import pytest

from rgym.gate.public import NonPublicAddress, PublicResolver, is_public


class _Fixed:
    def __init__(self, addrs):
        self.addrs = addrs

    async def resolve(self, host, port=0, family=0):
        return [{"hostname": host, "host": a, "port": port, "family": family, "proto": 0, "flags": 0}
                for a in self.addrs]

    async def close(self):
        pass


def test_is_public():
    assert is_public("93.184.216.34")
    for a in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.1.1", "::1", "::ffff:10.1.2.3", "fd00::1"):
        assert not is_public(a), a


async def test_resolver_drops_private_answers():
    r = PublicResolver(_Fixed(["10.0.0.5", "93.184.216.34"]))
    assert [i["host"] for i in await r.resolve("mixed.example", 443)] == ["93.184.216.34"]
    with pytest.raises(NonPublicAddress):
        await PublicResolver(_Fixed(["169.254.169.254"])).resolve("metadata.example", 80)
