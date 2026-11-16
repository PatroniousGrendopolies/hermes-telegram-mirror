"""A network failure while fetching an attachment must not consume the update (Telegram redelivers
it once the network is back), but a long outage still ends with the user-facing error after 30 min."""
import importlib.util
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if 'telegram_mirror_test' not in sys.modules:
    spec = importlib.util.spec_from_file_location('telegram_mirror_test', ROOT / '__init__.py',
                                                  submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(spec)
    sys.modules['telegram_mirror_test'] = package
    spec.loader.exec_module(package)

from telegram_mirror_test import mirror as M  # noqa: E402
from telegram_mirror_test.transport import UncertainSend  # noqa: E402

UPDATE = {'update_id': 7, 'message': {'message_id': 3, 'from': {'id': 1}, 'chat': {'id': 1, 'type': 'private'},
                                      'photo': [{'file_id': 'x', 'file_size': 10}]}}


def _mirror():
    obj = M.Mirror.__new__(M.Mirror)
    obj.settings = {'allowlist': [1], 'chat_id': 1}
    obj.store = mock.Mock()
    obj.api = None
    return obj


def test_network_error_leaves_update_for_redelivery():
    obj = _mirror()
    with mock.patch.object(M.media, 'fetch', side_effect=UncertainSend('net')):
        with pytest.raises(UncertainSend):
            obj.handle_update(UPDATE)
    obj.store.accept.assert_not_called()


def test_gives_up_with_user_message_after_30_minutes():
    obj = _mirror()
    obj._media_retry = {7: time.time() - 2000}
    with mock.patch.object(M.media, 'fetch', side_effect=UncertainSend('net')):
        obj.handle_update(UPDATE)
    assert 'Could not download' in obj.store.accept.call_args[0][2]


def test_non_network_error_is_reported_at_once():
    obj = _mirror()
    with mock.patch.object(M.media, 'fetch', side_effect=OSError('disk')):
        obj.handle_update(UPDATE)
    assert 'Could not download' in obj.store.accept.call_args[0][2]
