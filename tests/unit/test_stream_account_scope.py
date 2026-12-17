import asyncio

import pytest

from app.modules.proxy.account_targeting import bind_request_account_scope, current_request_scoped_account_ids
from app.modules.proxy.api import _stream_with_request_scope


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_stream_scope_survives_task_handoff(disconnect):
    target = frozenset({"requested"})
    caller = frozenset({"caller"})
    closed = []

    async def upstream():
        try:
            assert current_request_scoped_account_ids() == target
            yield "first"
            assert current_request_scoped_account_ids() == target
            raise ConnectionResetError("upstream disconnected")
        finally:
            closed.append(current_request_scoped_account_ids())

    stream = _stream_with_request_scope(upstream(), target)
    with bind_request_account_scope(caller):
        assert await anext(stream) == "first"
        assert current_request_scoped_account_ids() == caller
        if disconnect:
            await asyncio.create_task(stream.aclose())
        else:
            with pytest.raises(ConnectionResetError):
                await asyncio.create_task(anext(stream))
        assert current_request_scoped_account_ids() == caller
    assert closed == [target]
