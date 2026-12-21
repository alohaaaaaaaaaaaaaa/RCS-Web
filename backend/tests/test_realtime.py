"""SSE 短时票据测试：签发/校验/篡改/过期。"""

from __future__ import annotations

import uuid

import pytest

from app.core.realtime import TicketError, issue_realtime_ticket, verify_realtime_ticket


def test_issue_and_verify() -> None:
    uid = uuid.uuid4()
    sid = uuid.uuid4()
    ticket = issue_realtime_ticket(uid, sid)
    claims = verify_realtime_ticket(ticket)
    assert (claims.user_id, claims.session_id) == (uid, sid)
    with pytest.raises(TicketError, match="已使用"):
        verify_realtime_ticket(ticket)


def test_tampered_signature() -> None:
    uid = uuid.uuid4()
    sid = uuid.uuid4()
    ticket = issue_realtime_ticket(uid, sid)
    tampered = ticket[:-2] + ("AA" if ticket[-2:] != "AA" else "BB")
    with pytest.raises(TicketError):
        verify_realtime_ticket(tampered)


def test_expired() -> None:
    uid = uuid.uuid4()
    ticket = issue_realtime_ticket(uid, uuid.uuid4(), ttl_s=-1)  # 立即过期
    with pytest.raises(TicketError, match="过期"):
        verify_realtime_ticket(ticket)


def test_garbage() -> None:
    with pytest.raises(TicketError):
        verify_realtime_ticket("!!not-a-ticket!!")
