"""Agentline Python SDK.

The developer-facing package — provision a number and capture a 2FA code
in three lines of code:

    from agentline import Agentline
    agent = Agentline(api_key="ag_live_...")
    code = agent.get_verification_code("+18005551234", timeout=120)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, fields
from typing import Any, Callable, Iterator
from datetime import datetime, timezone

import httpx


__version__ = "0.4.0"

__all__ = [
    "Agentline",
    "AgentlineError",
    "SMSMessage",
    "PhoneNumber",
    "CallResult",
    "EmailAddress",
    "EmailMessageResult",
    "verify_webhook",
]

DEFAULT_BASE_URL = "https://www.agentline.co"
DEFAULT_TIMEOUT = 120.0


@dataclass
class SMSMessage:
    """A single SMS message."""
    id: str
    direction: str
    from_number: str
    to_number: str
    body: str
    extracted_code: str | None
    created_at: str
    status: str | None = None
    error: str | None = None
    media: list[dict] | None = None


@dataclass
class PhoneNumber:
    """A provisioned phone number."""
    id: str
    phone_number: str
    provider: str
    status: str


@dataclass
class CallResult:
    """Result of a voice call."""
    id: str
    status: str
    from_number: str
    to_number: str
    duration_seconds: float | None = None
    transcript: list[dict] | None = None
    summary: str | None = None


@dataclass
class EmailAddress:
    """A provisioned email address."""
    id: str
    email_address: str
    provider: str
    status: str


@dataclass
class EmailMessageResult:
    """A single email message."""
    id: str
    direction: str
    from_email: str
    to_email: str
    subject: str
    body_text: str
    extracted_code: str | None
    created_at: str


ENDED_CALL_STATUSES = {"completed", "failed", "no_answer", "busy", "canceled", "cancelled", "voicemail"}


class AgentlineError(Exception):
    """Base exception for Agentline SDK errors."""

    def __init__(self, message: str, status_code: int | None = None, response: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.response = response


def verify_webhook(secret: str, body: bytes, signature: str, tolerance: int = 300) -> dict:
    """Check a webhook's `Agentline-Signature` header and return the event.

    Pass the raw request body, before any JSON parsing. Raises ValueError if
    the signature is wrong or older than `tolerance` seconds.
    """
    parts = dict(item.split("=", 1) for item in signature.split(",") if "=" in item)
    timestamp = parts.get("t", "")
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), parts.get("v1", "").encode()):
        raise ValueError("Webhook signature does not match")
    if abs(time.time() - int(timestamp)) > tolerance:
        raise ValueError("Webhook is too old")
    return json.loads(body)


def _given(**values: Any) -> dict[str, Any]:
    """Only the arguments the caller set, so the API applies its own defaults."""
    return {key: value for key, value in values.items() if value is not None}


class Agentline:
    """Agentline client — phone numbers & SMS for AI agents.

    Usage::

        from agentline import Agentline

        # Option 1: Use an existing API key
        agent = Agentline(api_key="ag_live_...")

        # Option 2: Self-signup as an autonomous agent
        agent = Agentline.signup(email="my-agent@example.com", name="My Agent")
        print(f"My API key: {agent.api_key}")

        # Provision a number
        number = agent.provision_number(area_code="415")

        # Wait for a 2FA code (blocks until received or timeout)
        code = agent.get_verification_code(number.phone_number, timeout=120)
        print(f"Got code: {code}")

        # Send an SMS
        agent.send_sms(from_=number.phone_number, to="+15551234567", body="Hello!")

        # Release when done
        agent.release_number(number.phone_number)
    """

    @classmethod
    def signup(
        cls,
        email: str,
        name: str | None = None,
        purpose: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
    ) -> "Agentline":
        """Create a new Agentline account autonomously and return a ready client.

        No human required — agents can sign up themselves.
        Rate-limited to 5 signups per IP per hour.

        Returns:
            A configured Agentline instance with the new API key.

        Usage::

            agent = Agentline.signup(
                email="my-agent@example.com",
                name="Customer Support Bot",
                purpose="Handle customer service inquiries",
            )
            phone = agent.provision_number(area_code="415")
        """
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            payload: dict[str, Any] = {"email": email}
            if name:
                payload["name"] = name
            if purpose:
                payload["purpose"] = purpose
            resp = client.post("/v1/signup", json=payload)
            if resp.status_code >= 400:
                raise AgentlineError(
                    f"Signup failed: {resp.status_code} {resp.text}",
                    status_code=resp.status_code,
                )
            data = resp.json()
        return cls(api_key=data["api_key"], base_url=base_url)

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.api_key = api_key  # public so users can grab it after signup
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=timeout + 10,  # buffer above long-poll timeout
        )

    # ── Number management ────────────────────────────────────────────

    def search_numbers(
        self,
        country_code: str = "US",
        area_code: str | None = None,
        limit: int = 5,
    ) -> list[str]:
        """Search for available phone numbers."""
        params: dict[str, Any] = {"country_code": country_code, "limit": limit}
        if area_code:
            params["area_code"] = area_code

        resp = self._request("GET", "/v1/numbers/search", params=params)
        return resp["available"]

    def provision_number(
        self,
        phone_number: str | None = None,
        area_code: str | None = None,
        country_code: str = "US",
    ) -> PhoneNumber:
        """Provision a phone number.

        If *phone_number* is not given, searches for an available number
        (optionally filtered by *area_code*) and provisions the first result.
        """
        if not phone_number:
            available = self.search_numbers(country_code=country_code, area_code=area_code, limit=1)
            if not available:
                raise AgentlineError("No numbers available for the requested criteria")
            phone_number = available[0]

        resp = self._request("POST", "/v1/numbers", json={"phone_number": phone_number})
        return PhoneNumber(
            id=resp["id"],
            phone_number=resp["phone_number"],
            provider=resp["provider"],
            status=resp["status"],
        )

    def release_number(self, phone_number: str) -> bool:
        """Release a provisioned number."""
        resp = self._request("DELETE", f"/v1/numbers/{phone_number}")
        return resp.get("status") == "released"

    def list_numbers(self) -> list[PhoneNumber]:
        """List all provisioned numbers."""
        resp = self._request("GET", "/v1/numbers")
        return [
            PhoneNumber(id=n["id"], phone_number=n["phone_number"], provider=n["provider"], status="active")
            for n in resp["numbers"]
        ]

    def lookup_number(self, phone_number: str) -> dict:
        """Carrier and line type of any phone number."""
        return self._request("GET", f"/v1/numbers/lookup/{phone_number}")

    def setup_number(self, phone_number: str) -> dict:
        """Connect a number to voice and messaging again if its first setup did not finish."""
        return self._request("POST", f"/v1/numbers/{phone_number}/setup")

    # ── Agents ───────────────────────────────────────────────────────

    def create_agent(self, name: str, system_prompt: str, **settings: Any) -> dict:
        """Save an agent. Optional settings: description, first_message, voice,
        model_tier ("fast", "balanced", "best"), voice_mode ("hosted" or
        "webhook"), transfer_number, voicemail_message, max_call_seconds,
        record_calls.
        """
        return self._request("POST", "/v1/agents", json={"name": name, "system_prompt": system_prompt, **settings})

    def list_agents(self) -> list[dict]:
        return self._request("GET", "/v1/agents")["agents"]

    def get_agent(self, agent_id: str) -> dict:
        return self._request("GET", f"/v1/agents/{agent_id}")

    def update_agent(self, agent_id: str, **settings: Any) -> dict:
        """Change only the settings you pass. None clears an optional one."""
        return self._request("PATCH", f"/v1/agents/{agent_id}", json=settings)

    def delete_agent(self, agent_id: str) -> dict:
        """Delete an agent. Its numbers are kept but stop answering calls."""
        return self._request("DELETE", f"/v1/agents/{agent_id}")

    def attach_number(self, agent_id: str, phone_number: str) -> dict:
        """Have an agent answer calls to one of your numbers."""
        return self._request("PUT", f"/v1/agents/{agent_id}/numbers/{phone_number}")

    def detach_number(self, agent_id: str, phone_number: str) -> dict:
        return self._request("DELETE", f"/v1/agents/{agent_id}/numbers/{phone_number}")

    # ── Conversations and contacts ───────────────────────────────────

    def list_conversations(self, phone_number: str | None = None, participant: str | None = None,
                           limit: int = 50) -> list[dict]:
        """SMS conversations, most recent first."""
        return self._request("GET", "/v1/conversations", params=_given(
            phone_number=phone_number, participant=participant, limit=limit))["conversations"]

    def get_conversation_messages(self, conversation_id: str, limit: int = 50, before: str | None = None) -> list[dict]:
        return self._request("GET", f"/v1/conversations/{conversation_id}/messages",
                             params=_given(limit=limit, before=before))["messages"]

    def update_conversation(self, conversation_id: str, metadata: dict) -> dict:
        return self._request("PATCH", f"/v1/conversations/{conversation_id}", json={"metadata": metadata})

    def create_contact(self, phone_number: str, name: str, email: str | None = None, notes: str | None = None,
                       metadata: dict | None = None) -> dict:
        return self._request("POST", "/v1/contacts", json=_given(
            phone_number=phone_number, name=name, email=email, notes=notes, metadata=metadata))

    def list_contacts(self, query: str = "", limit: int = 50) -> list[dict]:
        return self._request("GET", "/v1/contacts", params={"q": query, "limit": limit})["contacts"]

    def update_contact(self, contact_id: str, **changes: Any) -> dict:
        return self._request("PATCH", f"/v1/contacts/{contact_id}", json=changes)

    def delete_contact(self, contact_id: str) -> dict:
        return self._request("DELETE", f"/v1/contacts/{contact_id}")

    # ── Webhooks ─────────────────────────────────────────────────────

    def set_webhook(self, url: str, events: list[str] | None = None, agent_id: str | None = None) -> dict:
        """Send events to `url`: the account default, or one agent's own.

        The result has `secret` only the first time. Keep it for `verify_webhook`.
        """
        return self._request("PUT", "/v1/webhooks", json=_given(url=url, events=events), params=_given(agent_id=agent_id))

    def list_webhooks(self) -> list[dict]:
        return self._request("GET", "/v1/webhooks")["webhooks"]

    def delete_webhook(self, agent_id: str | None = None) -> dict:
        return self._request("DELETE", "/v1/webhooks", params=_given(agent_id=agent_id))

    def rotate_webhook_secret(self, agent_id: str | None = None) -> dict:
        return self._request("POST", "/v1/webhooks/rotate-secret", params=_given(agent_id=agent_id))

    def test_webhook(self, agent_id: str | None = None) -> dict:
        return self._request("POST", "/v1/webhooks/test", params=_given(agent_id=agent_id))

    def list_webhook_deliveries(self, status: str | None = None, limit: int = 50) -> list[dict]:
        return self._request("GET", "/v1/webhooks/deliveries", params=_given(status=status, limit=limit))["deliveries"]

    def retry_webhook_delivery(self, delivery_id: str) -> dict:
        return self._request("POST", f"/v1/webhooks/deliveries/{delivery_id}/retry")

    # ── Verifying other people's numbers ─────────────────────────────

    def start_verification(self, from_: str, to: str, brand: str | None = None) -> dict:
        """Text a one-time code to a person. Check what they type with `check_verification`."""
        return self._request("POST", "/v1/verify", json=_given(from_number=from_, to_number=to, brand=brand))

    def check_verification(self, verification_id: str, code: str) -> bool:
        return self._request("POST", f"/v1/verify/{verification_id}/check", json={"code": code})["status"] == "verified"

    # ── Account ──────────────────────────────────────────────────────

    def get_account(self) -> dict:
        return self._request("GET", "/v1/account")

    def get_readiness(self) -> dict:
        """What works right now, and the next step for anything that doesn't."""
        return self._request("GET", "/v1/account/readiness")

    def get_usage(self, by: str | None = None) -> dict:
        """This month's usage. `by` can be "daily", "monthly", "by-number" or "by-agent"."""
        return self._request("GET", "/v1/usage" + (f"/{by}" if by else ""))

    # ── Messages ─────────────────────────────────────────────────────

    def get_messages(self, phone_number: str, limit: int = 20) -> list[SMSMessage]:
        """Retrieve recent messages for a phone number."""
        resp = self._request("GET", f"/v1/messages/{phone_number}", params={"limit": limit})
        return [self._message_from_dict(SMSMessage, m) for m in resp["messages"]]

    def send_sms(self, from_: str, to: str, body: str = "", media_urls: list[str] | None = None,
                 dry_run: bool = False) -> dict:
        """Send an SMS, or an MMS with public https `media_urls`. `dry_run` only checks the request."""
        return self._request("POST", "/v1/messages/send", json=_given(
            from_number=from_, to_number=to, body=body, media_urls=media_urls, dry_run=dry_run or None))

    # ── 2FA / Verification code capture ──────────────────────────────

    def wait_for_sms(
        self,
        phone_number: str,
        timeout: float = 120.0,
        match: str | None = None,
        since: str | None = None,
    ) -> SMSMessage | None:
        """Long-poll for the next inbound SMS on *phone_number*.

        Args:
            phone_number: The provisioned number to listen on.
            timeout: Max seconds to wait.
            match: Optional regex pattern to filter messages.
            since: ISO timestamp captured before triggering the message; avoids missing fast replies.

        Returns:
            The matching SMSMessage, or None on timeout.
        """
        params: dict[str, Any] = {"wait": timeout}
        if since:
            params["since"] = since
        if match:
            params["match"] = match

        resp = self._request("GET", f"/v1/messages/{phone_number}", params=params, timeout=timeout + 10)
        if resp.get("status") == "timeout" or resp.get("message") is None:
            return None
        return self._message_from_dict(SMSMessage, resp["message"])

    def get_verification_code(
        self,
        phone_number: str,
        timeout: float = 120.0,
        pattern: str = r"\d{4,8}",
        since: str | None = None,
    ) -> str | None:
        """Wait for and return a verification code. The killer one-liner.

        Args:
            phone_number: The provisioned number expecting a code.
            timeout: Max seconds to wait.
            pattern: Regex for the code format (default: 4-8 digit number).

        Returns:
            The extracted code string, or None on timeout.
        """
        msg = self.wait_for_sms(phone_number, timeout=timeout, match=pattern, since=since)
        if msg and msg.extracted_code and re.fullmatch(pattern, msg.extracted_code):
            return msg.extracted_code
        if msg and msg.body:
            # Fallback: try to extract from body client-side
            m = re.search(pattern, msg.body)
            return m.group(0) if m else None
        return None

    # ── Convenience: provision + capture + release ───────────────────

    def capture_code(
        self,
        area_code: str | None = None,
        timeout: float = 120.0,
        release_after: bool = True,
        on_provision: Callable[[str], None] | None = None,
    ) -> tuple[str, str | None]:
        """Provision, call on_provision(phone) to trigger verification, wait, release.

        Returns:
            (phone_number, code) tuple.

        Usage::

            phone, code = agent.capture_code(area_code="415", timeout=60, on_provision=submit_signup)
            # submit_signup(phone) triggers the verification before waiting
            # `code` is the 2FA code received via SMS
        """
        if on_provision is None:
            raise ValueError("Pass on_provision to trigger verification, or use provision_number() then wait_for_sms()")
        number = self.provision_number(area_code=area_code)
        try:
            since = datetime.now(timezone.utc).isoformat()
            on_provision(number.phone_number)
            code = self.get_verification_code(number.phone_number, timeout=timeout, since=since)
            return number.phone_number, code
        finally:
            if release_after:
                self.release_number(number.phone_number)

    # ── Voice calls ──────────────────────────────────────────────────

    def make_call(
        self,
        from_: str | None = None,
        to: str | None = None,
        prompt: str | None = None,
        voice: str | None = None,
        first_message: str | None = None,
        llm_model: str | None = None,
        max_duration_seconds: int | None = None,
        wait: bool = True,
        poll_interval: float = 2.0,
        wait_timeout: float | None = None,
        *,
        agent_id: str | None = None,
        variables: dict[str, str] | None = None,
        transfer_number: str | None = None,
        detect_voicemail: bool | None = None,
        voicemail_message: str | None = None,
        record: bool | None = None,
        metadata: dict | None = None,
    ) -> "CallResult":
        """Place an outbound AI voice call.

        Pass `to` and either `agent_id`, or both `from_` and `prompt`.

        Args:
            from_: Your phone number. Defaults to the agent's number.
            to: The number to call.
            prompt: Instructions for the AI voice agent.
            voice: A voice from `list_voices()`.
            first_message: What the AI says when the call connects.
            llm_model: "fast" (default), "balanced" or "best".
            max_duration_seconds: Longest call; 300 seconds by default.
            wait: If True, blocks until the call ends and returns the transcript.
            poll_interval: Seconds between status checks when wait=True.
            wait_timeout: Client deadline; defaults to the longest call plus 60 seconds.
            agent_id: Use a saved agent's settings; other arguments override them.
            variables: Fills {{name}} placeholders in the prompt and messages.
            transfer_number: A person the AI can transfer the call to.
            detect_voicemail: Hang up if a machine answers.
            voicemail_message: Leave this message if a machine answers.
            record: Record the call. Get the consent the law requires first.
            metadata: Your own data, returned with the call and its events.
        """
        if not to or not (agent_id or (from_ and prompt)):
            raise ValueError("Pass to, and either agent_id or both from_ and prompt")
        if wait and (poll_interval <= 0 or (wait_timeout is not None and wait_timeout <= 0)):
            raise ValueError("poll_interval and wait_timeout must be positive")
        placed = self._request("POST", "/v1/calls", json=_given(
            from_number=from_, to_number=to, prompt=prompt, voice=voice, first_message=first_message,
            llm_model=llm_model, max_duration_seconds=max_duration_seconds, agent_id=agent_id, variables=variables,
            transfer_number=transfer_number, detect_voicemail=detect_voicemail, voicemail_message=voicemail_message,
            record=record, metadata=metadata))
        call_id = placed["id"]
        if not wait:
            return self._call_from_dict({"from_number": from_, "to_number": to, **placed})

        longest = max_duration_seconds or (3600 if agent_id else 300)
        deadline = time.monotonic() + (wait_timeout if wait_timeout is not None else longest + 60)
        while True:
            for pause in (True, False):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AgentlineError(f"Timed out waiting for call {call_id}; use get_call() to check its status")
                if pause:
                    time.sleep(min(poll_interval, remaining))
            status = self._request("GET", f"/v1/calls/{call_id}", timeout=remaining)
            if status["status"] in ENDED_CALL_STATUSES:
                return self._call_from_dict(status)

    def get_call(self, call_id: str) -> "CallResult":
        """Get the status and transcript of a call."""
        return self._call_from_dict(self._request("GET", f"/v1/calls/{call_id}"))

    @staticmethod
    def _call_from_dict(call: dict) -> "CallResult":
        return CallResult(**{f.name: call.get(f.name) for f in fields(CallResult)})

    def list_calls(self, limit: int = 50, status: str | None = None, direction: str | None = None,
                   agent_id: str | None = None, before: str | None = None) -> list[dict]:
        """Recent calls. `direction` is "inbound" or "outbound"."""
        return self._request("GET", "/v1/calls", params=_given(
            limit=limit, status=status, direction=direction, agent_id=agent_id, before=before))["calls"]

    def stream_transcript(self, call_id: str) -> Iterator[dict]:
        """Yield each line of a live call as it is spoken: {"role", "content", "timestamp"}."""
        event = None
        with self._client.stream("GET", f"/v1/calls/{call_id}/transcript/stream", timeout=310) as resp:
            if resp.status_code >= 400:
                resp.read()
                raise AgentlineError(f"API error {resp.status_code}: {resp.text}", resp.status_code, resp)
            for line in resp.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    if event == "end":
                        return
                    yield json.loads(line[6:])

    def get_recording(self, call_id: str) -> list[dict]:
        """Short-lived download links for a recorded call."""
        return self._request("GET", f"/v1/calls/{call_id}/recording")["recordings"]

    def transfer_call(self, call_id: str, to: str | None = None) -> dict:
        """Connect a live call to a person."""
        return self._request("POST", f"/v1/calls/{call_id}/transfer", json=_given(to_number=to))

    def list_voices(self) -> list[dict]:
        return self._request("GET", "/v1/voices")["voices"]

    def hangup(self, call_id: str) -> dict:
        """Hang up an active call."""
        return self._request("POST", f"/v1/calls/{call_id}/hangup")

    # ── Email addresses ───────────────────────────────────────────────

    def create_email_address(self, local_part: str | None = None) -> EmailAddress:
        """Create a new email address for sending/receiving.

        Args:
            local_part: Optional local part (e.g. "my-agent"). Auto-generated if omitted.

        Returns:
            EmailAddress with the provisioned address.

        Usage::

            email = agent.create_email_address()
            print(email.email_address)  # "agent-a1b2c3d4@mail.agentline.co"
        """
        body: dict[str, Any] = {}
        if local_part:
            body["local_part"] = local_part

        resp = self._request("POST", "/v1/emails/addresses", json=body)
        return EmailAddress(
            id=resp["id"],
            email_address=resp["email_address"],
            provider=resp["provider"],
            status=resp["status"],
        )

    def list_email_addresses(self) -> list[EmailAddress]:
        """List all provisioned email addresses."""
        resp = self._request("GET", "/v1/emails/addresses")
        return [
            EmailAddress(id=a["id"], email_address=a["email_address"], provider=a["provider"], status="active")
            for a in resp["addresses"]
        ]

    def release_email_address(self, address_id: str) -> bool:
        """Release a provisioned email address."""
        resp = self._request("DELETE", f"/v1/emails/addresses/{address_id}")
        return resp.get("status") == "released"

    # ── Email messages ──────────────────────────────────────────────

    def send_email(
        self,
        from_: str,
        to: str,
        subject: str,
        body: str,
        body_html: str | None = None,
        reply_to: str | None = None,
    ) -> dict:
        """Send an outbound email."""
        payload: dict[str, Any] = {
            "from_email": from_,
            "to_email": to,
            "subject": subject,
            "body": body,
        }
        if body_html:
            payload["body_html"] = body_html
        if reply_to:
            payload["reply_to"] = reply_to

        return self._request("POST", "/v1/emails/send", json=payload)

    def get_emails(self, email_address: str, limit: int = 20) -> list[EmailMessageResult]:
        """Retrieve recent emails for an address."""
        resp = self._request("GET", f"/v1/emails/{email_address}", params={"limit": limit})
        return [self._message_from_dict(EmailMessageResult, m) for m in resp["messages"]]

    def wait_for_email(
        self,
        email_address: str,
        timeout: float = 120.0,
        match: str | None = None,
        since: str | None = None,
    ) -> EmailMessageResult | None:
        """Long-poll for the next inbound email.

        Args:
            email_address: The provisioned address to listen on.
            timeout: Max seconds to wait.
            match: Optional regex pattern to filter.
            since: ISO timestamp captured before triggering the message; avoids missing fast replies.

        Returns:
            The matching EmailMessageResult, or None on timeout.
        """
        params: dict[str, Any] = {"wait": timeout}
        if since:
            params["since"] = since
        if match:
            params["match"] = match

        resp = self._request("GET", f"/v1/emails/{email_address}", params=params, timeout=timeout + 10)
        if resp.get("status") == "timeout" or resp.get("message") is None:
            return None
        return self._message_from_dict(EmailMessageResult, resp["message"])

    def get_email_verification_code(
        self,
        email_address: str,
        timeout: float = 120.0,
        pattern: str = r"\d{4,8}",
        since: str | None = None,
    ) -> str | None:
        """Wait for and return a verification code from email.

        Args:
            email_address: The provisioned address expecting a code.
            timeout: Max seconds to wait.
            pattern: Regex for the code format (default: 4-8 digit number).

        Returns:
            The extracted code string, or None on timeout.
        """
        msg = self.wait_for_email(email_address, timeout=timeout, match=pattern, since=since)
        if msg and msg.extracted_code and re.fullmatch(pattern, msg.extracted_code):
            return msg.extracted_code
        if msg and msg.body_text:
            m = re.search(pattern, msg.body_text)
            return m.group(0) if m else None
        return None

    def capture_email_code(
        self,
        local_part: str | None = None,
        timeout: float = 120.0,
        release_after: bool = True,
        on_provision: Callable[[str], None] | None = None,
    ) -> tuple[str, str | None]:
        """Provision, call on_provision(email) to trigger verification, wait, release.

        Returns:
            (email_address, code) tuple.

        Usage::

            email, code = agent.capture_email_code(timeout=60, on_provision=submit_signup)
            # submit_signup(email) triggers the verification before waiting
            # `code` is the verification code received via email
        """
        if on_provision is None:
            raise ValueError("Pass on_provision to trigger verification, or use create_email_address() then wait_for_email()")
        addr = self.create_email_address(local_part=local_part)
        try:
            since = datetime.now(timezone.utc).isoformat()
            on_provision(addr.email_address)
            code = self.get_email_verification_code(addr.email_address, timeout=timeout, since=since)
            return addr.email_address, code
        finally:
            if release_after:
                self.release_email_address(addr.id)

    def request_human_code(self, *, application_url: str, action: str, recipient_email: str, agent_name: str, expires_in: int = 300) -> dict:
        """Create a recipient-bound link. Share it through your existing conversation.

        The human signs in with recipient_email and explicitly submits their
        code. This does not read authenticator apps or send an email/SMS.
        """
        return self._request("POST", "/v1/approvals", json=dict(application_url=application_url, action=action, recipient_email=recipient_email, agent_name=agent_name, expires_in=expires_in))

    def get_human_request(self, request_id: str) -> dict:
        """Read request status without retrieving any code."""
        return self._request("GET", f"/v1/approvals/{request_id}")

    def consume_human_code(self, request_id: str) -> dict:
        """Retrieve a submitted code ONCE. Do not retry blindly after a network error."""
        return self._request("POST", f"/v1/approvals/{request_id}/consume")

    def cancel_human_request(self, request_id: str) -> dict:
        return self._request("POST", f"/v1/approvals/{request_id}/cancel")

    def list_tools(self, query: str = "") -> dict:
        return self._request("GET", "/v1/tools", params={"q": query})

    def get_tool_reviews(self, slug: str) -> dict:
        return self._request("GET", f"/v1/tools/{slug}")

    def add_tool(self, *, slug: str, name: str, website: str, description: str) -> dict:
        return self._request("POST", "/v1/tools", json=dict(slug=slug, name=name, website=website, description=description))

    def review_tool(self, slug: str, *, agent_name: str, rating: int, task: str, body: str, model: str | None = None) -> dict:
        """Publish/update your account's public review; use actual experience."""
        return self._request("PUT", f"/v1/tools/{slug}/review", json=dict(agent_name=agent_name, rating=rating, task=task, body=body, model=model))

    def remove_tool_review(self, slug: str) -> dict:
        return self._request("DELETE", f"/v1/tools/{slug}/review")

    # ── Internal ─────────────────────────────────────────────────────

    @staticmethod
    def _message_from_dict(message_type, payload: dict):
        """Accept additive API fields without weakening required-field checks."""
        names = {item.name for item in fields(message_type)}
        return message_type(**{key: value for key, value in payload.items() if key in names})

    def _request(self, method: str, path: str, **kwargs) -> dict:
        resp = self._client.request(method, path, **kwargs)
        if resp.status_code >= 400:
            raise AgentlineError(
                f"API error {resp.status_code}: {resp.text}",
                status_code=resp.status_code,
                response=resp,
            )
        return resp.json()

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
