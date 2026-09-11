"""ON CONFLICT on a partial unique index must repeat the index predicate.

`contacts_channel_key_idx` is `unique (business_id, channel_key) where
channel_key is not null`. An `on conflict (business_id, channel_key)` without
that predicate is not an upsert, it is an error — and it was the error every
website visitor who spoke before leaving a phone number would have hit. Found
when the agent tried to cancel a booking and the tool blew up instead.
"""

from __future__ import annotations

import inspect
import re

from app.repos import ContactRepo


def test_channel_key_upsert_names_the_partial_predicate() -> None:
    source = inspect.getsource(ContactRepo.ensure)
    clauses = re.findall(r"on conflict \(business_id, channel_key\)([^\n]*)", source)
    assert clauses, "the channel_key upsert is gone?"
    for tail in clauses:
        assert "where channel_key is not null" in tail
