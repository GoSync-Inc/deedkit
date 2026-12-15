"""An update and an image use different addressing even on the same phone conversation."""
from agent_gateway.catalog import caller_tool


# spec: ANYM-1008, ANYM-993, ANYM-997
def test_conversation_reader_can_switch_from_wake_to_image_with_the_device():
    visible = ['android_agent', 'android_capabilities', 'android_task']
    update = caller_tool('android_agent', visible)
    assert 'device_id' not in update['inputSchema']['properties']
    assert 'fetch with wake_id only' in update['description']
    assert 'read_receipt' in update['description'] and 'wake_digest' in update['description']
    assert 'android_task requires device_id' in update['description']
    for capabilities in ({'images'}, {'images', 'originals'}):
        task = caller_tool('android_task', visible, capabilities)
        assert 'device_id' in task['inputSchema']['required']
        image = task['description'].split('action=image', 1)[1]
        assert 'device_id' in image and 'image_id' in image and 'one hour' in image
        assert 'same pixels' in image
    assert 'action=image' not in caller_tool('android_task', visible, set())['description']
