"""Keep the holder's private RPC inventory in step with the actual Telethon callers."""
import ast
from pathlib import Path

from telethon import functions

from services.telegram_holder import requests


ROOT = Path(__file__).resolve().parents[1]
MESSAGING = ROOT / 'services' / 'messaging' / 'messaging_service'


# reads: services/calls/telegram_broker.py
# reads: services/messaging/messaging_service/telegram_operations.py
# reads: services/messaging/messaging_service/telegram_collector.py
# reads: services/messaging/messaging_service/telegram_differences.py
# reads: services/messaging/messaging_service/button_press_executor.py
# reads: services/messaging/messaging_service/telegram_open_chat.py
def surface():
    methods, constructors, dynamic = set(), set(), []
    for path in [MESSAGING/'telegram_collector.py', MESSAGING/'telegram_differences.py', MESSAGING/'telegram_operations.py',
                 MESSAGING/'button_press_executor.py', MESSAGING/'telegram_open_chat.py',
                 ROOT/'services'/'calls'/'telegram_broker.py']:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('telethon.tl.functions.'):
                constructors.update((node.module.split('.')[-1], name.name) for name in node.names)
            if isinstance(node, ast.Attribute):
                if node.attr.endswith('Request') and isinstance(node.value, ast.Attribute):
                    constructors.add((node.value.attr, node.attr))
                if getattr(node.value, 'id', None) == 'client' or getattr(node.value, 'attr', None) == 'client':
                    methods.add(node.attr)
            if isinstance(node, ast.Call) and (getattr(node.func, 'id', None) == 'client'
                                               or getattr(node.func, 'attr', None) == 'client'):
                if not node.args or not isinstance(node.args[0], ast.Call):
                    dynamic.append((path.name, ast.unparse(node)))
    return methods, {getattr(getattr(functions, module), name) for module, name in constructors}, sorted(dynamic)


# spec: ANYM-938
def test_holder_classifies_real_telegram_calls_and_keeps_account_security_out():
    methods, constructors, dynamic = surface()
    assert methods == set('''_message_box _sender add_event_handler remove_event_handler catch_up connect disconnect
        disconnected mutation_account send_receipt get_input_entity get_entity get_me get_messages iter_dialogs iter_download iter_messages session
        send_message delete_messages edit_folder edit_message forward_messages pin_message unpin_message'''.split())
    assert dynamic == [('telegram_broker.py', 'self.provider.client(request)'),
                       *[('telegram_operations.py', 'client(request)')]*3]
    reads = requests.READ_REQUESTS | requests.MEDIA_REQUESTS
    assert not (requests.MUTATIONS & reads)
    assert not (constructors - reads - requests.MUTATIONS)
    for rpc in reads | requests.MUTATIONS:
        assert not rpc.__module__.endswith('.auth')
        if rpc.__module__.endswith('.account'):
            assert rpc in {functions.account.UpdateNotifySettingsRequest, functions.account.UpdateProfileRequest}
    for mutation in requests.MUTATIONS:
        assert requests.request_lane(mutation.__new__(mutation)) is None
