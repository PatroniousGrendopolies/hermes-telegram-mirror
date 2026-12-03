"""Outbound MEDIA: tags become Telegram voice/document sends, never literal text."""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('telegram_mirror_media_out', ROOT / '__init__.py',
                                             submodule_search_locations=[str(ROOT)])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
from telegram_mirror_media_out.mirror import Mirror
from telegram_mirror_media_out.store import split_media


@pytest.fixture
def mirror(tmp_path):
    settings = dict(chat_id=123, allowlist=[123], user_label='Owner', bot_label='Test Bot',
                    profile='test', hermes_executable='/unused')
    delivery = Mock()
    delivery.session.return_value = 'canonical'
    api = Mock()
    api.send.return_value = {'message_id': 12}
    api.send_file.return_value = {'message_id': 13}
    return Mirror(tmp_path, settings, api=api, delivery=delivery)


def drain(m):
    for _ in range(20):
        m.store.set('next_send_at', 0)
        m.send_one()


def outbox(m):
    with m.store.tx() as db:
        return [dict(r) for r in db.execute('SELECT * FROM outbox ORDER BY seq')]


def test_split_media_strips_tags_and_hint():
    text, files = split_media('Here you go\n\nMEDIA:/x/cache/audio/a.ogg\n[[audio_as_voice]]')
    assert text == 'Here you go'
    assert files == [('/x/cache/audio/a.ogg', True)]
    assert split_media('no media') == ('no media', [])
    assert split_media('MEDIA:/x/r.pdf')[1] == [('/x/r.pdf', False)]


def test_voice_reply_sends_voice_note_not_path(mirror, tmp_path):
    audio = tmp_path / 'cache' / 'audio' / 'tts.ogg'
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b'OggS')
    reply = f'Short test voice note ♪\n\nMEDIA:{audio}\n[[audio_as_voice]]'
    assert mirror.on_turn(session_id='canonical', turn_id='t', user_message='send tts', assistant_response=reply)
    rows = outbox(mirror)
    assert all('MEDIA:' not in r['body'] or r['kind'] == 'voice' for r in rows)
    assert any(r['kind'] == 'voice' and r['body'] == str(audio) for r in rows)
    drain(mirror)
    mirror.api.send_file.assert_called_once()
    path, voice, root = mirror.api.send_file.call_args.args
    assert path == str(audio) and voice is True
    assert all('MEDIA:' not in c.args[0] for c in mirror.api.send.call_args_list)
    assert {r['status'] for r in outbox(mirror)} == {'sent'}


def test_missing_attachment_fails_without_wedging_queue(mirror):
    mirror.api.send_file.side_effect = ValueError('Attachment is missing')
    mirror.on_turn(session_id='canonical', turn_id='t2', user_message='x', assistant_response='hi\nMEDIA:/nope/a.ogg')
    drain(mirror)
    statuses = {r['kind']: r['status'] for r in outbox(mirror)}
    assert statuses['voice'] == 'failed'
    assert statuses['final'] == 'sent'


def test_legacy_queued_row_with_raw_media_tag_is_cleaned_at_send(mirror, tmp_path):
    # Simulates a hook process running pre-0.3.8 code: the MEDIA tag sits in a plain text row.
    with mirror.store.tx() as db:
        db.execute("INSERT INTO outbox(id,body,html,kind,created,ready) VALUES (?,?,?,?,?,0)",
                   ('turn:x:reply:1', 'Have a sparkly day\n\nMEDIA:/h/.hermes/cache/audio/b.ogg\n[[audio_as_voice]]',
                    'Have a sparkly day\n\nMEDIA:/h/.hermes/cache/audio/b.ogg\n[[audio_as_voice]]', 'final', 0))
    drain(mirror)
    sent_text = [c.args[0] for c in mirror.api.send.call_args_list]
    assert sent_text == ['Have a sparkly day']
    assert all('MEDIA:' not in (c.kwargs.get('html') or '') for c in mirror.api.send.call_args_list)
    assert mirror.api.send_file.call_args.args[:2] == ('/h/.hermes/cache/audio/b.ogg', True)


def test_media_root_is_shared_hermes_home_for_named_profiles(tmp_path):
    home = tmp_path / '.hermes' / 'profiles' / 'chief'
    home.mkdir(parents=True)
    settings = dict(chat_id=1, allowlist=[1], user_label='O', bot_label='B', profile='chief', hermes_executable='/x')
    m = Mirror(home, settings, api=Mock(), delivery=Mock())
    assert m.media_root() == (tmp_path / '.hermes').resolve()


def test_send_file_routes_by_type_and_respects_media_roots(tmp_path, monkeypatch):
    import json, transport
    home, extra, outside = tmp_path / 'home', tmp_path / 'Movies', tmp_path / 'secret'
    for d in (home, extra, outside):
        d.mkdir()
    (extra / 'still.jpg').write_bytes(b'x'); (extra / 'clip.mp4').write_bytes(b'x')
    (extra / 'notes.zip').write_bytes(b'x'); (outside / 'id_rsa').write_bytes(b'x')
    api = transport.Telegram.__new__(transport.Telegram)
    api._token, api.chat_id, calls = 'T', -5, []

    class Resp:
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(self.data).encode()

    class Opener:
        def open(self, req, timeout=0):
            calls.append(req.full_url.rsplit('/', 1)[1])
            return Resp({'ok': True, 'result': {'chat': {'id': -5}, 'message_id': 1}})
    api._opener = Opener()
    monkeypatch.setattr(transport.json, 'load', lambda r: json.loads(r.read()))
    roots = [home, str(extra)]
    for name in ('still.jpg', 'clip.mp4', 'notes.zip'):
        api.send_file(str(extra / name), False, roots)
    assert calls == ['sendPhoto', 'sendVideo', 'sendDocument']
    with pytest.raises(ValueError):
        api.send_file(str(outside / 'id_rsa'), False, roots)
    with pytest.raises(ValueError):  # default (no media_roots) still refuses folders outside Hermes home
        api.send_file(str(extra / 'still.jpg'), False, home)
