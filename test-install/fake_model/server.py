"""Fake OpenAI-compatible model server for the test install (stdlib only).

Copies only the wire shape of upstream's MIT-licensed `ModelPeer` test fixture. It
needs no key and accepts any bearer. The model name picks a script from
`scripts/`: `hti-card` (tool calls in order, then a final text), `hti-text`, and the
slow variants `hti-slow` and `hti-card-slow`, whose steps wait `delay_s` before they
answer so a worker turn stays in flight (owner identification, outages).

A card prompt names its card as `hti-card <card>`; scripts may use `{card}`, so the
side-effect file gets `<card> <call_id>` lines that map call IDs back to cards.

Call IDs are derived from the messages up to the turn's last user message, the step
and the call index: a retried request gets the same ID, and turns with different
messages get different IDs. Drivers therefore give each card a unique prompt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent / 'scripts'
MODELS = {'hti-card': 'card', 'hti-text': 'text', 'hti-slow': 'slow', 'hti-card-slow': 'card-slow'}
CARD = re.compile(r'hti-card (\S+)')
_sleep = time.sleep


def _card(messages):
    for m in messages:
        content = m.get('content')
        if m.get('role') == 'user' and isinstance(content, str):
            found = CARD.search(content)
            if found:
                return found.group(1)
    return 'none'


def load_script(name, scripts_dir=SCRIPTS_DIR):
    return json.loads((Path(scripts_dir) / f'{name}.json').read_text(encoding='utf-8'))


def _turn_and_step(messages):
    last_user = max((i for i, m in enumerate(messages) if m.get('role') == 'user'), default=-1)
    head = messages[:last_user + 1]
    key = hashlib.sha256(json.dumps(head, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    step = sum(1 for m in messages[last_user + 1:] if m.get('role') == 'assistant' and m.get('tool_calls'))
    return key, step


def _subst(value, mapping):
    if isinstance(value, str):
        for k, v in mapping.items():
            value = value.replace('{' + k + '}', v)
        return value
    if isinstance(value, dict):
        return {k: _subst(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_subst(v, mapping) for v in value]
    return value


def respond(body, scripts_dir=SCRIPTS_DIR):
    """The assistant message and finish reason for one request."""
    script = load_script(MODELS.get(body.get('model'), 'text'), scripts_dir)
    key, step = _turn_and_step(body.get('messages') or [])
    steps = script['steps']
    spec = steps[min(step, len(steps) - 1)]
    turn = key[:12]
    card = _card(body.get('messages') or [])
    if spec.get('delay_s'):
        _sleep(float(spec['delay_s']))
    if 'tool_calls' in spec:
        calls = []
        for i, call in enumerate(spec['tool_calls']):
            cid = 'call_' + hashlib.sha256(f'{key}:{step}:{i}'.encode()).hexdigest()[:24]
            args = _subst(call['arguments'], {'turn': turn, 'call_id': cid, 'card': card})
            calls.append({'id': cid, 'type': 'function',
                          'function': {'name': call['name'], 'arguments': json.dumps(args)}})
        return {'role': 'assistant', 'content': None, 'tool_calls': calls}, 'tool_calls'
    return {'role': 'assistant', 'content': _subst(spec['content'], {'turn': turn, 'card': card})}, 'stop'


class Handler(BaseHTTPRequestHandler):
    server_version = 'hti-fake-model/1'
    scripts_dir = SCRIPTS_DIR

    def log_message(self, fmt, *args):  # quiet
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split('?', 1)[0].rstrip('/')
        if path.endswith('/v1/models'):
            return self._json(200, {'object': 'list', 'data': [
                {'id': m, 'object': 'model', 'created': 0, 'owned_by': 'hti'} for m in MODELS]})
        if path in ('/health', ''):
            return self._json(200, {'status': 'ok'})
        return self._json(404, {'error': {'message': 'not found'}})

    def do_POST(self):
        if not self.path.split('?', 1)[0].rstrip('/').endswith('/v1/chat/completions'):
            return self._json(404, {'error': {'message': 'not found'}})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
        except ValueError:
            return self._json(400, {'error': {'message': 'invalid JSON'}})
        message, finish = respond(body, self.scripts_dir)
        created = int(time.time())
        rid = 'chatcmpl-' + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
        model = body.get('model', 'hti-text')
        if not body.get('stream'):
            return self._json(200, {
                'id': rid, 'object': 'chat.completion', 'created': created, 'model': model,
                'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}})
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()

        def chunk(delta, finish_reason=None):
            obj = {'id': rid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                   'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish_reason}]}
            self.wfile.write(b'data: ' + json.dumps(obj).encode() + b'\n\n')

        chunk({'role': 'assistant'})
        if message.get('tool_calls'):
            chunk({'tool_calls': [dict(c, index=i) for i, c in enumerate(message['tool_calls'])]})
        else:
            chunk({'content': message['content']})
        chunk({}, finish)
        self.wfile.write(b'data: [DONE]\n\n')


def make_server(host='0.0.0.0', port=8000, scripts_dir=SCRIPTS_DIR):
    handler = type('H', (Handler,), {'scripts_dir': Path(scripts_dir)})
    return ThreadingHTTPServer((host, port), handler)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Fake OpenAI-compatible model server')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8000)
    a = ap.parse_args(argv)
    make_server(a.host, a.port).serve_forever()


if __name__ == '__main__':
    main()
