import pytest

import whatsapp_mcp.supervisor as supervisor_mod


@pytest.fixture(autouse=True)
def _rutas_del_bridge_aisladas(tmp_path, monkeypatch):
    """Los bloqueos del supervisor viven junto al binario: que ningun test use el real."""
    monkeypatch.setattr(
        supervisor_mod, "BRIDGE_BIN_PATH", str(tmp_path / "bridge-aislado" / "whatsapp-bridge")
    )
