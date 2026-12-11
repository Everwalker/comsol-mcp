import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError

import pytest

from comsol_mcp import _control_client as client


@contextmanager
def server(handler):
    listener = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=listener.serve_forever, daemon=True)
    thread.start()
    try:
        yield listener
    finally:
        listener.shutdown()
        thread.join()
        listener.server_close()


def test_loopback_request_bypasses_environment_proxy(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get('Authorization'),
                         json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *args):
            pass

    with server(Handler) as proxy, server(Handler) as target:
        monkeypatch.setenv('http_proxy', f'http://127.0.0.1:{proxy.server_port}')
        monkeypatch.setenv('HTTP_PROXY', f'http://127.0.0.1:{proxy.server_port}')
        monkeypatch.setenv('no_proxy', '')
        monkeypatch.setenv('NO_PROXY', '')
        result = client._submit_request({'port': target.server_port, 'token': 'test-secret'}, {'x': 1}, 2)
    assert result == {'ok': True}
    assert seen == [('/rpc', 'Bearer test-secret', {'x': 1})]


@pytest.mark.parametrize('code', [301, 302, 303, 307, 308])
def test_loopback_request_never_follows_redirect(code):
    redirected = []

    class Sink(BaseHTTPRequestHandler):
        def do_GET(self):
            redirected.append(self.headers.get('Authorization'))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args):
            pass

    with server(Sink) as sink:
        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(code)
                self.send_header('Location', f'http://127.0.0.1:{sink.server_port}/stolen')
                self.end_headers()

            def log_message(self, *args):
                pass

        with server(Redirect) as source:
            with pytest.raises(HTTPError) as exc:
                client._submit_request({'port': source.server_port, 'token': 'test-secret'}, {'x': 1}, 2)
            assert exc.value.code == code
            exc.value.close()
    assert not redirected
