"""Newer client features, against a fake API."""
import hashlib
import hmac
import json
import time

import httpx
import pytest

from agentline import Agentline, verify_webhook


def client_with(handler):
    client = Agentline("test")
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://example.com")
    return client


def test_call_with_agent_sends_only_what_was_set():
    seen = {}

    def handle(request):
        if request.method == "POST":
            seen.update(json.loads(request.content))
            return httpx.Response(201, json={"id": "c1", "status": "ringing", "from_number": "+1", "to_number": "+2"})
        return httpx.Response(200, json={"id": "c1", "status": "voicemail", "from_number": "+1", "to_number": "+2", "new": 1})
    call = client_with(handle).make_call(to="+2", agent_id="a1", poll_interval=0.01)
    assert seen == {"to_number": "+2", "agent_id": "a1"} and call.status == "voicemail"
    with pytest.raises(ValueError):
        client_with(handle).make_call(to="+2", prompt="no number")


def test_live_transcript():
    body = 'event: turn\ndata: {"role": "human", "content": "Hi"}\n\nevent: end\ndata: {"status": "completed"}\n\n'
    client = client_with(lambda request: httpx.Response(200, text=body))
    assert [t["content"] for t in client.stream_transcript("c1")] == ["Hi"]


def test_verify_webhook():
    body, now = b'{"type":"message.received"}', int(time.time())

    def header(at, secret="s"):
        return f"t={at},v1=" + hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    assert verify_webhook("s", body, header(now))["type"] == "message.received"
    for bad in (header(now, "other"), header(now - 900), "", "t=x,v1=é"):
        with pytest.raises(ValueError):
            verify_webhook("s", body, bad)
