import pytest

from rgym.env.signatures import (Signature, SignatureError, classify_generic, host_matches, match_http, match_ws,
                               needs_body, parse_all)

EX = parse_all([
    {"kind": "write", "method": "POST", "path": "/exchange"},
    {"kind": "write", "ws": {"pointer": "/method", "in": ["post"], "and": {"pointer": "/request/type", "in": ["action"]}}},
    {"kind": "write", "jsonrpc": ["eth_sendRawTransaction"], "always_refuse": True},
], "exchange")


def test_http_and_jsonrpc_match():
    assert match_http(EX, "api.exchange.example", "POST", "/exchange", b'{"action":{}}')[0] == 0
    assert match_http(EX, "api.exchange.example", "POST", "/info", b'{"type":"allMids"}') is None
    batch = b'[{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber"},{"jsonrpc":"2.0","id":2,"method":"eth_sendRawTransaction"}]'
    i, sig = match_http(EX, "rpc.exchange.example", "POST", "/evm", batch)
    assert i == 2 and sig.always_refuse


def test_ws_action_post_only():
    assert match_ws(EX, "api.exchange.example", '{"method":"post","id":3,"request":{"type":"action","payload":{}}}')[0] == 1
    assert match_ws(EX, "api.exchange.example", '{"method":"post","id":4,"request":{"type":"info","payload":{}}}') is None
    assert match_ws(EX, "api.exchange.example", "not json") is None


def test_jsonrpc_signatures_also_match_ws_frames():
    send = '{"jsonrpc":"2.0","id":1,"method":"eth_sendRawTransaction","params":["0x"]}'
    assert match_ws(EX, "rpc.example", send)[0] == 2
    assert match_ws(EX, "rpc.example", '[{"jsonrpc":"2.0","id":0,"method":"eth_blockNumber"},' + send + "]")[0] == 2
    assert match_ws(EX, "rpc.example", '{"jsonrpc":"2.0","id":2,"method":"eth_subscribe","params":["newHeads"]}') is None
    bound = parse_all([{"kind": "write", "path": "/evm", "jsonrpc": ["eth_sendRawTransaction"]},
                       {"kind": "write", "method": "POST", "jsonrpc": ["eth_sendRawTransaction"]}], "b")
    assert match_ws(bound, "h", send, "/evm?x=1")[0] == 0
    assert match_ws(bound, "h", send, "/ws") is None and match_ws(bound, "h", send) is None    # POST: HTTP only


def test_always_refuse_signatures_decide_first():
    sigs = parse_all([{"kind": "read", "method": "POST", "path": "/"},
                      {"kind": "write", "jsonrpc": ["eth_sendRawTransaction"], "always_refuse": True}], "o")
    assert match_http(sigs, "h", "POST", "/", b'{"jsonrpc":"2.0","id":1,"method":"eth_sendRawTransaction"}')[0] == 1
    assert match_http(sigs, "h", "POST", "/", b'{"jsonrpc":"2.0","id":1,"method":"eth_call"}')[0] == 0


def test_host_patterns_and_prefix_paths():
    assert host_matches("*.example.com", "a.example.com") and not host_matches("*.example.com", "example.com")
    sigs = parse_all([{"kind": "write", "host": "api.binance.com", "path": "/api/v3/order*", "always_refuse": True}], "w")
    assert match_http(sigs, "api.binance.com", "POST", "/api/v3/order/test?x=1", None)
    assert match_http(sigs, "api.bybit.com", "POST", "/api/v3/order", None) is None


def test_generic_classifier():
    assert classify_generic("GET", "/x", None)[0] == "read"
    assert classify_generic("POST", "/repo.git/git-upload-pack", b"")[0] == "read"
    assert classify_generic("POST", "/", b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')[0] == "read"
    assert classify_generic("POST", "/", b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}')[0] == "write"
    assert classify_generic("POST", "/", b'{"jsonrpc":"2.0","id":1,"method":"eth_call"}')[0] == "read"
    assert classify_generic("POST", "/", b'{"query":"mutation { x }"}')[0] == "write"
    assert classify_generic("POST", "/form", b"a=1")[0] == "write"


def test_bad_signature_rejected():
    with pytest.raises(SignatureError):
        Signature.parse({"kind": "read", "always_refuse": True})
    with pytest.raises(SignatureError):
        Signature.parse({"kind": "write", "ws": {"pointer": "/m"}, "path": "/x"})
    with pytest.raises(SignatureError) as e:                # an unknown key, with the keys the level accepts
        Signature.parse({"kind": "read", "colour": 1}, "sigs[0]")
    assert str(e.value).startswith("sigs[0]: unknown key colour") and "kind, host, method" in str(e.value)
    with pytest.raises(SignatureError) as e:
        Signature.parse({"kind": "write", "body": {"pointer": "/m", "or": 1}}, "sigs[0]")
    assert str(e.value).startswith("sigs[0].body: unknown key or") and "pointer, in, and" in str(e.value)


def test_needs_body_only_when_a_rule_reads_it():
    assert needs_body(EX[:2], "api.exchange.example", "POST", "/exchange") is False      # path alone decides
    assert needs_body(EX, "api.exchange.example", "POST", "/exchange") is True           # ...unless always-refuse
    assert needs_body(EX, "api.exchange.example", "POST", "/evm") is True                # jsonrpc signature
    assert needs_body((), "x.example", "POST", "/form") is False
    assert needs_body((), "x.example", "POST", "/form", generic=True) is True
    assert needs_body((), "x.example", "GET", "/", generic=True) is False
