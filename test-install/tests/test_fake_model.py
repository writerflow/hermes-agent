import json
import threading
import urllib.request
from contextlib import contextmanager

from fake_model import server


@contextmanager
def running():
    srv = server.make_server('127.0.0.1', 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f'http://127.0.0.1:{srv.server_address[1]}'
    finally:
        srv.shutdown()
        srv.server_close()


def _post(base, body, headers=None):
    req = urllib.request.Request(base + '/v1/chat/completions', data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json', **(headers or {})})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.headers.get('Content-Type'), resp.read().decode()


def _turn(text, *after):
    return [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': text}, *after]


def test_models_endpoint_lists_stub():
    with running() as base:
        with urllib.request.urlopen(base + '/v1/models', timeout=5) as resp:
            data = json.loads(resp.read())
    assert data['object'] == 'list'
    assert {m['id'] for m in data['data']} >= {'hti-card', 'hti-text'}


def test_chat_completion_json_and_sse_shapes():
    with running() as base:
        status, ctype, body = _post(base, {'model': 'hti-text', 'messages': _turn('hi')})
        assert status == 200 and ctype.startswith('application/json')
        data = json.loads(body)
        assert data['object'] == 'chat.completion'
        assert data['choices'][0]['message'] == {'role': 'assistant', 'content': 'ok'}
        assert data['choices'][0]['finish_reason'] == 'stop'
        assert 'usage' in data
        status, ctype, body = _post(base, {'model': 'hti-text', 'messages': _turn('hi'), 'stream': True})
        assert ctype.startswith('text/event-stream')
        events = [l[len('data: '):] for l in body.split('\n') if l.startswith('data: ')]
        assert events[-1] == '[DONE]'
        chunks = [json.loads(e) for e in events[:-1]]
        assert all(c['object'] == 'chat.completion.chunk' for c in chunks)
        assert ''.join(c['choices'][0]['delta'].get('content') or '' for c in chunks) == 'ok'
        assert chunks[-1]['choices'][0]['finish_reason'] == 'stop'


def _card_round(base, messages, stream=False):
    _s, _c, body = _post(base, {'model': 'hti-card', 'messages': messages, 'stream': stream})
    return json.loads(body)['choices'][0]


def test_card_script_emits_tool_calls_in_order():
    with running() as base:
        msgs = _turn('card t_1: do the work')
        names = []
        for _ in range(4):
            choice = _card_round(base, msgs)
            msg = choice['message']
            if choice['finish_reason'] == 'stop':
                assert msg['content'].startswith('card done')
                break
            assert choice['finish_reason'] == 'tool_calls'
            call = msg['tool_calls'][0]
            assert call['type'] == 'function'
            json.loads(call['function']['arguments'])
            names.append(call['function']['name'])
            msgs = msgs + [msg, {'role': 'tool', 'tool_call_id': call['id'], 'content': 'done'}]
        assert names == ['write_file', 'read_file', 'terminal']
        side = json.loads(msgs[-2]['tool_calls'][0]['function']['arguments'])['command']
        assert msgs[-2]['tool_calls'][0]['id'] in side and 'hti-side-effects.log' in side


def test_call_id_is_stable_per_turn_and_unique_across_turns():
    with running() as base:
        a1 = _card_round(base, _turn('card t_1'))['message']['tool_calls'][0]['id']
        a2 = _card_round(base, _turn('card t_1'))['message']['tool_calls'][0]['id']
        b = _card_round(base, _turn('card t_2'))['message']['tool_calls'][0]['id']
        assert a1 == a2 and a1 != b
        step2 = _card_round(base, _turn('card t_1', {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': a1, 'type': 'function', 'function': {'name': 'write_file', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': a1, 'content': 'ok'}))
        assert step2['message']['tool_calls'][0]['id'] not in (a1, b)
        streamed = _card_round(base, _turn('card t_1'), stream=False)['message']['tool_calls'][0]['id']
        assert streamed == a1


def test_server_needs_no_key_and_accepts_any_bearer():
    with running() as base:
        for headers in ({}, {'Authorization': 'Bearer anything'}, {'Authorization': 'Bearer '}):
            status, _c, _b = _post(base, {'model': 'hti-text', 'messages': _turn('x')}, headers)
            assert status == 200


def test_fake_model_container_is_read_only_on_internal_network(tmp_path):
    from hti import config as hti_config
    from hti import launcher
    from helpers import write_config
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))
    argv = launcher.fake_model_run_argv(cfg, 'R', 'python@sha256:abc')
    assert '--read-only' in argv and argv[argv.index('--network') + 1] == 'hti-R'
    assert '--publish' not in argv and '-p' not in argv and '-v' not in argv
    assert f'type=bind,src={root}/R/fake_model,dst=/srv/fake_model,readonly' in argv
    assert argv[argv.index('--network-alias') + 1] == 'fake-model'


def test_slow_models_delay_their_answer_so_a_turn_stays_in_flight(monkeypatch):
    """Host binding: `hti-slow` keeps a managed worker in flight long enough to find the owner."""
    slept = []
    monkeypatch.setattr(server, '_sleep', slept.append)
    msg, finish = server.respond({'model': 'hti-slow', 'messages': _turn('hold')})
    assert finish == 'stop' and slept == [server.load_script('slow')['steps'][0]['delay_s']]
    slept.clear()
    server.respond({'model': 'hti-card-slow', 'messages': _turn('hti-card c7 go')})
    assert slept and slept[0] > 0


def test_card_scripts_record_the_card_with_each_call_id(monkeypatch):
    """The side-effect file maps call IDs to cards: lines are `<card> <call_id>`."""
    monkeypatch.setattr(server, '_sleep', lambda s: None)
    for model in ('hti-card', 'hti-card-slow'):
        msgs = _turn('Work the card. hti-card c42-x please')
        for _ in range(3):
            msg, _f = server.respond({'model': model, 'messages': msgs})
            msgs = msgs + [msg, {'role': 'tool', 'tool_call_id': msg['tool_calls'][0]['id'], 'content': 'ok'}]
        call = msgs[-2]['tool_calls'][0]
        cmd = json.loads(call['function']['arguments'])['command']
        assert cmd == f"echo c42-x {call['id']} >> /opt/data/hti-side-effects.log"
