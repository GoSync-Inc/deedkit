"""Never classify an unreadable control or command frame from its private bytes."""
import asyncio
from types import SimpleNamespace

import pytest

from messaging_service.operational import collector_stop
from messaging_service.whatsapp_collector import NodeProvider
from messaging_service.whatsapp_holder import HolderProvider, Lane


# spec: ANYM-292, ANYM-937
@pytest.mark.parametrize('holder', [False, True])
@pytest.mark.parametrize('sending', [False, True])
@pytest.mark.parametrize('frame', [b'{"error":"private fixture"\n', b'{"id":1,"result":"\xff"}\n'], ids=['json','encoding'])
def test_broken_reply_has_fixed_stop_code_and_discards_lane_once(tmp_path, holder, sending, frame):
    async def exercise():
        path = tmp_path / 'unused'
        reader = asyncio.StreamReader()
        reader.feed_data(frame)
        reader.feed_eof()
        if holder:
            provider = HolderProvider({'holder_socket_directory': str(tmp_path), 'native_executable': str(path)}, path)
            reader = Lane(reader, None)
            await reader.task
        else:
            provider = NodeProvider({}, path, None)
        provider.process = SimpleNamespace(stdout=reader)
        provider.send_reader = reader
        events = []

        async def request(method, params, *, sending=False):
            events.append(('request', method, sending))
            return 1

        async def disconnect():
            events.append('disconnect')

        provider.request, provider.disconnect = request, disconnect
        with pytest.raises(Exception) as stopped:
            if sending:
                await provider._call_unlocked('send_text', {}, sending=True)
            else:
                await provider.dialogs(10)
        method = 'send_text' if sending else 'dialogs'
        assert events == [('request', method, sending), 'disconnect']
        assert collector_stop(stopped.value, 'whatsapp')[2] == 'provider_protocol_error'
        assert type(stopped.value) is RuntimeError
        assert str(stopped.value) == 'provider_protocol_error'
        assert stopped.value.__suppress_context__

    asyncio.run(exercise())
