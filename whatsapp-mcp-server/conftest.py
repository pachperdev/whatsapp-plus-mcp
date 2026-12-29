import pytest

import whatsapp_mcp.supervisor as supervisor_mod


@pytest.fixture(autouse=True)
def _rutas_del_bridge_aisladas(tmp_path, monkeypatch):
    """Los bloqueos del supervisor viven junto al binario y en el store: nunca los reales."""
    monkeypatch.setattr(supervisor_mod, "STORE_DIR", str(tmp_path / "store-aislado"))
    monkeypatch.setattr(
        supervisor_mod, "BRIDGE_BIN_PATH", str(tmp_path / "bridge-aislado" / "whatsapp-bridge")
    )
