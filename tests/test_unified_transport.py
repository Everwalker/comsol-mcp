import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from comsol_mcp import _unified_transport as transport


_SERVER = r"""
import json, os, sys

def record(value):
    with open(sys.argv[1], 'a') as f:
        print(value, file=f)

def send(**msg):
    print(json.dumps(dict(jsonrpc='2.0', **msg)), flush=True)

def respond(req):
    args = req['params']['arguments']
    send(id=req['id'], result={'content':[{'type':'text','text':'ok'}],
                               'structuredContent':args})

record('start')
assert os.environ['ONLY'] == 'yes' and 'HOME' not in os.environ
init = json.loads(input())
assert init['method'] == 'initialize'
send(id=init['id'], result={'protocolVersion':init['params']['protocolVersion'],
     'capabilities':{'tools':{}}, 'serverInfo':{'name':'fake','version':'1.22.0'}})
assert json.loads(input())['method'] == 'notifications/initialized'
batch = []
for line in sys.stdin:
    req = json.loads(line)
    assert req['method'] == 'tools/call'
    name = req['params']['name']
    record(name)
    if name == 'drop':
        sys.exit('secret')
    elif name == 'hang':
        continue
    elif name == 'error':
        send(id=req['id'], error={'code':-1,'message':'secret'})
    elif name == 'large':
        send(id=req['id'], result={'content':['x'*8192]})
    elif name == 'batch':
        batch.append(req)
        if len(batch) == 8:
            send(method='notifications/progress', params={})
            for request in reversed(batch):
                respond(request)
    else:
        respond(req)
"""


@pytest.fixture
def backend(tmp_path):
    trace = tmp_path / "trace"
    client = transport.StdioBackend([sys.executable, "-B", "-c", _SERVER, str(trace)],
                                    {"ONLY": "yes"})
    assert not trace.exists()
    try:
        yield client, trace
    finally:
        client.close()


def test_concurrent_first_calls_reverse_order(backend):
    client, trace = backend
    barrier = threading.Barrier(8)

    def run(i):
        barrier.wait(timeout=5)
        return client.call("batch", {"i": i}, timeout=5)

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(run, range(8))) == [
            {"structuredContent": {"i": i}, "content": [{"type": "text", "text": "ok"}]}
            for i in range(8)]
    assert trace.read_text().splitlines() == ["start"] + ["batch"] * 8


@pytest.mark.parametrize("name, error", [("drop", ConnectionError), ("hang", TimeoutError),
                                         ("large", ConnectionError)])
def test_failure_no_replay_and_reconnect(backend, monkeypatch, name, error):
    client, trace = backend
    monkeypatch.setattr(transport, "_MAX_LINE", 1024)
    client.call("warm", {}, 5)
    with pytest.raises(error) as exc:
        client.call(name, {"token": "secret"}, 0.5 if name == "hang" else 5)
    assert "secret" not in str(exc.value)
    assert client.call("query", {}, 5)["structuredContent"] == {}
    assert trace.read_text().splitlines() == ["start", "warm", name, "start", "query"]


def test_close_interrupts_inflight_and_reaps_child(backend):
    client, trace = backend
    with ThreadPoolExecutor(1) as pool:
        client.call("warm", {}, 5)
        process = client._channel.process
        pending = pool.submit(client.call, "hang", {}, 5)
        for _ in range(100):
            if "hang" in trace.read_text():
                break
            threading.Event().wait(0.01)
        assert "hang" in trace.read_text()
        client.call("query", {}, 2)
        client.close()
        client.close()
        with pytest.raises(ConnectionError):
            pending.result(1)
        assert process.poll() is not None


def test_safe_rpc_error_and_large_result(backend):
    client, trace = backend
    with pytest.raises(RuntimeError, match="^MCP request failed$"):
        client.call("error", {}, 5)
    assert client.call("large", {}, 5)["content"] == ["x" * 8192]
    assert trace.read_text().splitlines() == ["start", "error", "large"]


def test_unsupported_protocol_never_sends_tool(tmp_path):
    trace = tmp_path / "trace"
    server = _SERVER.replace("init['params']['protocolVersion']", "'unsupported'")
    client = transport.StdioBackend([sys.executable, "-B", "-c", server, str(trace)],
                                    {"ONLY": "yes"})
    try:
        with pytest.raises(ConnectionError):
            client.call("submit", {}, 5)
        assert trace.read_text().splitlines() == ["start"]
    finally:
        client.close()
