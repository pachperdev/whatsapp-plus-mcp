"""El SDK 2.x ejecuta las tools en paralelo: las que actuan sobre WhatsApp van en orden."""
import random
import time

import anyio
import pytest

import whatsapp_mcp.bridge as bridge_mod
from whatsapp_mcp.tools import mcp


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_las_acciones_pedidas_a_la_vez_conservan_el_orden(monkeypatch):
    done = []

    def slow(label):
        time.sleep(random.uniform(0, 0.02))
        done.append(label)
        return True, "ok"

    monkeypatch.setattr(bridge_mod, "send_message", lambda *a, **k: slow(a[1]))
    monkeypatch.setattr(bridge_mod, "edit_message", lambda *a, **k: slow("edit"))
    async with anyio.create_task_group() as tg:
        for i in range(10):
            args = {"recipient": "1@s.whatsapp.net", "message": str(i)}
            tg.start_soon(mcp.call_tool, "send_message", args)
        args = {"chat_jid": "1@s.whatsapp.net", "message_id": "M", "new_text": "x"}
        tg.start_soon(mcp.call_tool, "edit_message", args)
    assert done == [str(i) for i in range(10)] + ["edit"]


@pytest.mark.anyio
async def test_una_lectura_no_espera_a_una_accion_lenta(monkeypatch):
    done = []

    def slow_send(*a, **k):
        time.sleep(0.5)
        done.append("send")
        return True, "ok"

    monkeypatch.setattr(bridge_mod, "send_message", slow_send)
    monkeypatch.setattr(bridge_mod, "get_status", lambda: done.append("status") or {})
    async with anyio.create_task_group() as tg:
        args = {"recipient": "1@s.whatsapp.net", "message": "x"}
        tg.start_soon(mcp.call_tool, "send_message", args)
        tg.start_soon(mcp.call_tool, "get_status", {})
    assert done == ["status", "send"]
