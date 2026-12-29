"""Supervisor plug-and-play: auto-build del bridge cuando falta el binario.

En modo plugin el binario no viene en el repo; el supervisor debe compilarlo con Go
la primera vez (a BRIDGE_BIN_PATH) y dar un error accionable si no hay toolchain.
"""
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

import pytest

import whatsapp_mcp.bridge as bridge_mod
import whatsapp_mcp.supervisor as supervisor_mod


def test_binario_existente_no_compila(tmp_path, monkeypatch):
    binario = tmp_path / "whatsapp-bridge"
    binario.write_bytes(b"#!bin")
    llamado = []
    monkeypatch.setattr(supervisor_mod, "_run_go_build", lambda *a: llamado.append(a) or (True, ""))
    ok, msg = supervisor_mod.ensure_bridge_binary(str(binario))
    assert ok and not llamado, f"no debia compilar: {msg}"


def test_sin_binario_y_sin_go_da_error_accionable(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor_mod, "_download_release_binary", lambda p: (False, "sin release"))
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _: None)
    ok, msg = supervisor_mod.ensure_bridge_binary(str(tmp_path / "nope"))
    assert not ok
    assert "go" in msg.lower() and "go.dev" in msg, msg


def test_sin_binario_con_go_compila(tmp_path, monkeypatch):
    destino = tmp_path / "bin" / "whatsapp-bridge"
    monkeypatch.setattr(supervisor_mod, "_download_release_binary", lambda p: (False, "sin release"))
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _: "/usr/local/bin/go")
    builds = []

    def fake_build(src_dir, out_path):
        builds.append((src_dir, out_path))
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        open(out_path, "wb").write(b"bin")
        return True, ""

    monkeypatch.setattr(supervisor_mod, "_run_go_build", fake_build)
    ok, msg = supervisor_mod.ensure_bridge_binary(str(destino))
    assert ok, msg
    assert builds and builds[0][1] == str(destino)
    assert os.path.isfile(destino)


# --- Cascada de binarios precompilados (GitHub Releases) ---

def test_nombre_de_asset_por_plataforma(monkeypatch):
    casos = [
        (("Darwin", "arm64"), "whatsapp-bridge-darwin-arm64"),
        (("Darwin", "x86_64"), "whatsapp-bridge-darwin-amd64"),
        (("Linux", "x86_64"), "whatsapp-bridge-linux-amd64"),
        (("Linux", "aarch64"), "whatsapp-bridge-linux-arm64"),
        (("Windows", "AMD64"), "whatsapp-bridge-windows-amd64.exe"),
    ]
    for (sistema, maquina), esperado in casos:
        monkeypatch.setattr(supervisor_mod.platform, "system", lambda s=sistema: s)
        monkeypatch.setattr(supervisor_mod.platform, "machine", lambda m=maquina: m)
        assert supervisor_mod._platform_asset_name() == esperado, (sistema, maquina)


def test_verificacion_checksum():
    datos = b"binario-de-prueba"
    import hashlib
    h = hashlib.sha256(datos).hexdigest()
    checksums = f"{h}  whatsapp-bridge-darwin-arm64\notrohash  otro-archivo\n"
    assert supervisor_mod._sha256_matches(datos, "whatsapp-bridge-darwin-arm64", checksums)
    assert not supervisor_mod._sha256_matches(b"alterado", "whatsapp-bridge-darwin-arm64", checksums)
    assert not supervisor_mod._sha256_matches(datos, "asset-inexistente", checksums)


def test_cascada_descarga_ok_no_compila(tmp_path, monkeypatch):
    destino = tmp_path / "bin" / "whatsapp-bridge"

    def fake_download(out_path):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        open(out_path, "wb").write(b"bin-descargado")
        return True, "descargado"

    monkeypatch.setattr(supervisor_mod, "_download_release_binary", fake_download)
    compilaciones = []
    monkeypatch.setattr(supervisor_mod, "_run_go_build", lambda *a: compilaciones.append(a) or (True, ""))
    ok, msg = supervisor_mod.ensure_bridge_binary(str(destino))
    assert ok and not compilaciones, msg
    assert os.path.isfile(destino)


def test_cascada_descarga_falla_cae_a_go_build(tmp_path, monkeypatch):
    destino = tmp_path / "whatsapp-bridge"
    monkeypatch.setattr(supervisor_mod, "_download_release_binary", lambda p: (False, "sin release"))
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _: "/usr/local/bin/go")

    def fake_build(src_dir, out_path):
        open(out_path, "wb").write(b"bin-compilado")
        return True, ""

    monkeypatch.setattr(supervisor_mod, "_run_go_build", fake_build)
    ok, msg = supervisor_mod.ensure_bridge_binary(str(destino))
    assert ok, msg
    assert open(destino, "rb").read() == b"bin-compilado"


def test_cascada_sin_release_ni_go_error_combinado(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor_mod, "_download_release_binary", lambda p: (False, "release: 404"))
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _: None)
    ok, msg = supervisor_mod.ensure_bridge_binary(str(tmp_path / "nope"))
    assert not ok
    assert "release: 404" in msg and "go.dev" in msg, msg


# --- Watcher de rotación del QR (refresco proactivo de la Vista Previa) ---

def test_watcher_refresca_en_cada_rotacion_y_termina_al_login(monkeypatch):
    secuencia = [
        {"qr_status": "active", "code": "c1", "png_base64": "cDE="},
        {"qr_status": "active", "code": "c1", "png_base64": "cDE="},  # sin cambio
        {"qr_status": "active", "code": "c2", "png_base64": "cDI="},  # rotó
        {"qr_status": "logged_in"},                                     # escaneado
    ]
    it = iter(secuencia)
    monkeypatch.setattr(bridge_mod, "get_qr", lambda: next(it, {"qr_status": "logged_in"}))
    refrescos = []
    arranco = supervisor_mod.start_qr_preview_watcher(
        lambda png: refrescos.append(png), initial_code="c1", poll_interval_s=0.01
    )
    assert arranco
    import time as _t
    for _ in range(200):
        if not supervisor_mod._qr_watcher_running:
            break
        _t.sleep(0.01)
    assert not supervisor_mod._qr_watcher_running, "el watcher no terminó"
    assert refrescos == [b"p2"], f"debio refrescar solo con la rotacion: {refrescos}"


def test_watcher_unico_a_la_vez(monkeypatch):
    monkeypatch.setattr(bridge_mod, "get_qr", lambda: {"qr_status": "active", "code": "x", "png_base64": "eA=="})
    a = supervisor_mod.start_qr_preview_watcher(lambda p: None, initial_code="x", poll_interval_s=0.05, max_seconds=0.3)
    b = supervisor_mod.start_qr_preview_watcher(lambda p: None, initial_code="x", poll_interval_s=0.05, max_seconds=0.3)
    assert a and not b, "no debe haber dos watchers simultaneos"
    import time as _t
    for _ in range(100):
        if not supervisor_mod._qr_watcher_running:
            break
        _t.sleep(0.01)


def test_watcher_sobrevive_timeout_transitorio_entre_rotaciones(monkeypatch):
    # Entre la expiracion del codigo N y la emision del N+1 el bridge reporta "timeout"
    # un instante; el watcher NO debe morir ahi (solo el timeout persistente es terminal).
    secuencia = [
        {"qr_status": "active", "code": "c1", "png_base64": "cDE="},
        {"qr_status": "timeout"},                                      # gap transitorio
        {"qr_status": "active", "code": "c2", "png_base64": "cDI="},  # roto
        {"qr_status": "logged_in"},
    ]
    it = iter(secuencia)
    monkeypatch.setattr(bridge_mod, "get_qr", lambda: next(it, {"qr_status": "logged_in"}))
    refrescos = []
    assert supervisor_mod.start_qr_preview_watcher(
        lambda png: refrescos.append(png), initial_code="c1", poll_interval_s=0.01
    )
    import time as _t
    for _ in range(300):
        if not supervisor_mod._qr_watcher_running:
            break
        _t.sleep(0.01)
    assert refrescos == [b"p2"], f"debio refrescar c2 tras el gap: {refrescos}"


def test_watcher_termina_con_timeout_persistente(monkeypatch):
    monkeypatch.setattr(bridge_mod, "get_qr", lambda: {"qr_status": "timeout"})
    assert supervisor_mod.start_qr_preview_watcher(
        lambda png: None, initial_code="x", poll_interval_s=0.01, max_seconds=30
    )
    import time as _t
    for _ in range(300):
        if not supervisor_mod._qr_watcher_running:
            break
        _t.sleep(0.01)
    assert not supervisor_mod._qr_watcher_running, "debio rendirse con timeout persistente"


# --- Actualizacion del bridge en modo plugin ---


class FakeBridge:
    """Bridge simulado: responde /api/status con su version y se apaga si obedece."""

    def __init__(self, monkeypatch, tmp_path, required="1.2.0", running=None, installed=None,
                 obeys=True, fetch_ok=True, logged_in=True):
        self.running, self.obeys, self.calls = running, obeys, []
        self.bin = tmp_path / "whatsapp-bridge"
        if installed is not None:
            self.bin.write_text("viejo")
            marker = tmp_path / "whatsapp-bridge.version"
            marker.unlink(missing_ok=True)
            if installed:
                marker.write_text(installed)

        def status():
            if self.running is None:
                return {"success": False, "message": "Request error"}
            return {"success": True, "logged_in": logged_in, **({"version": self.running} if self.running else {})}

        def shutdown():
            self.calls.append("shutdown")
            if self.obeys:
                self.running = None
            return {"success": True}

        def spawn():
            self.calls.append("spawn")
            self.running = required
            return True, "bridge spawned"

        def fetch(out_path):
            self.calls.append("fetch")
            if not fetch_ok:
                return False, "sin red"
            with open(out_path, "w") as f:
                f.write("nuevo")
            return True, "ok"

        def kill(bin_path):
            self.calls.append("kill")
            self.running = None
            return True

        monkeypatch.setattr(supervisor_mod, "_LEGACY_DRAIN_S", 0)
        monkeypatch.setattr(supervisor_mod, "_kill_stuck_bridge", kill)
        monkeypatch.setattr(bridge_mod, "get_status", status)
        monkeypatch.setattr(bridge_mod, "shutdown_bridge", shutdown)
        monkeypatch.setattr(supervisor_mod, "spawn_bridge", spawn)
        monkeypatch.setattr(supervisor_mod, "_fetch_plugin_bridge", fetch)
        monkeypatch.setattr(supervisor_mod, "BRIDGE_BIN_PATH", str(self.bin))
        monkeypatch.setattr(supervisor_mod, "BRIDGE_VERSION", required)


def test_update_reemplaza_y_relanza_un_bridge_sin_version(tmp_path, monkeypatch):
    # Los bridges publicados antes de este cambio no informan version ni tienen marca.
    fake = FakeBridge(monkeypatch, tmp_path, running="", installed="")
    assert supervisor_mod.update_bridge() == (True, "bridge spawned")
    assert fake.calls == ["fetch", "shutdown", "spawn"]
    assert fake.bin.read_text() == "nuevo"
    assert (tmp_path / "whatsapp-bridge.version").read_text() == "1.2.0"
    # Ya al dia: una segunda pasada no hace nada.
    assert supervisor_mod.update_bridge() == (True, "")
    assert fake.calls == ["fetch", "shutdown", "spawn"]


def test_update_parado_reemplaza_sin_arrancarlo(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, installed="1.1.0")
    assert supervisor_mod.update_bridge()[0]
    assert fake.calls == ["fetch"]
    assert fake.bin.read_text() == "nuevo"


def test_update_sin_red_conserva_el_bridge_en_marcha(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", installed="1.1.0", fetch_ok=False)
    assert supervisor_mod.update_bridge() == (False, "sin red")
    assert fake.calls == ["fetch"]
    assert fake.bin.read_text() == "viejo"


def test_update_bridge_que_no_se_apaga_no_se_duplica(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", installed="1.1.0", obeys=False)
    ok, msg = supervisor_mod.update_bridge(shutdown_wait_s=0.01)
    assert not ok and "whatsapp-bridge" in msg
    assert "spawn" not in fake.calls and "kill" not in fake.calls
    assert fake.bin.read_text() == "viejo"
    assert [p.name for p in tmp_path.glob("*.new*")] == []


def test_update_termina_un_bridge_atascado_solo_si_no_hay_sesion(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="", installed="", obeys=False,
                      logged_in=False)
    assert supervisor_mod.update_bridge(shutdown_wait_s=0.01) == (True, "bridge spawned")
    assert fake.calls == ["fetch", "shutdown", "kill", "spawn"]


@pytest.mark.skipif(os.name == "nt", reason="requiere ps")
def test_kill_stuck_bridge_solo_termina_ese_binario(tmp_path):
    ours, other = str(tmp_path / "whatsapp-bridge"), str(tmp_path / "whatsapp-bridge-otro")
    # `cat` espera en stdin; argv[0] es lo que ve `ps`, igual que con el bridge real.
    cat = shutil.which("cat")
    procs = [subprocess.Popen([p], executable=cat, stdin=subprocess.PIPE) for p in (ours, other)]
    try:
        assert not supervisor_mod._kill_stuck_bridge(str(tmp_path / "whatsapp"))
        # Con dos procesos del mismo binario no se sabe cual es el atascado.
        procs.append(subprocess.Popen([ours], executable=cat, stdin=subprocess.PIPE))
        assert not supervisor_mod._kill_stuck_bridge(ours)
        assert procs[0].poll() is None
        procs[2].kill()
        procs[2].wait()
        assert supervisor_mod._kill_stuck_bridge(ours)
        assert procs[0].wait(timeout=5) == -signal.SIGKILL
        assert procs[1].poll() is None
    finally:
        for proc in procs:
            proc.kill()
            proc.communicate()


def test_update_no_toca_versiones_iguales_nuevas_ni_dev(tmp_path, monkeypatch):
    for version in ("1.2.0", "1.10.0", "2.0.0", "dev"):
        # Sin marca ("") manda la version que informa el proceso en marcha.
        for marker in (version, ""):
            fake = FakeBridge(monkeypatch, tmp_path, running=version, installed=marker)
            assert supervisor_mod.update_bridge() == (True, "")
            assert fake.calls == []


def test_update_desactivado_si_el_usuario_administra_el_binario(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, required="", running="", installed="")
    assert supervisor_mod.update_bridge() == (True, "")
    assert fake.calls == []


def test_instalacion_nueva_pide_la_version_del_plugin(tmp_path, monkeypatch):
    target = tmp_path / "bin" / "whatsapp-bridge"
    tags = []

    def fake_download(out_path, tag=""):
        tags.append(tag)
        if tag:
            return False, "release: HTTP 404"
        target.parent.mkdir(exist_ok=True)
        target.write_text("ultimo")
        return True, "ok"

    monkeypatch.setattr(supervisor_mod, "BRIDGE_VERSION", "1.2.0")
    monkeypatch.setattr(supervisor_mod, "_download_release_binary", fake_download)
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _: None)
    assert supervisor_mod.ensure_bridge_binary(str(target))[0]
    assert tags == ["v1.2.0", ""]
    # No es la version pedida: sin marca, se reintenta en el proximo arranque.
    assert supervisor_mod._installed_version(str(target)) == ""


def test_update_sin_binario_ni_red_no_apaga_el_bridge_en_marcha(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", fetch_ok=False)
    assert supervisor_mod.update_bridge() == (False, "sin red")
    assert fake.calls == ["fetch"]


def test_update_simultaneo_actualiza_una_sola_vez(tmp_path, monkeypatch):
    # Cada ventana de Claude tiene su server MCP: la segunda debe ver lo que hizo la primera.
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", installed="1.1.0")
    fetch = supervisor_mod._fetch_plugin_bridge

    def slow_fetch(out_path):
        time.sleep(0.3)
        return fetch(out_path)

    monkeypatch.setattr(supervisor_mod, "_fetch_plugin_bridge", slow_fetch)
    threads = [threading.Thread(target=supervisor_mod.update_bridge) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert fake.calls == ["fetch", "shutdown", "spawn"]


def test_install_lock_excluye_a_otro_proceso(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor_mod, "BRIDGE_BIN_PATH", str(tmp_path / "whatsapp-bridge"))
    code = (
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
        "c.execute('BEGIN EXCLUSIVE')"
    )
    cmd = [sys.executable, "-c", code, str(tmp_path / "whatsapp-bridge.lock")]
    with supervisor_mod._install_lock(1):
        assert subprocess.run(cmd, capture_output=True).returncode != 0
    assert subprocess.run(cmd, capture_output=True).returncode == 0


def test_ultimo_release_anota_su_version_real(tmp_path, monkeypatch):
    class Resp:
        status_code, content, text = 200, b"bin", ""

        def json(self):
            asset = supervisor_mod._platform_asset_name()
            return {"tag_name": "v1.3.0", "assets": [{"name": n, "url": n}
                                                     for n in (asset, "checksums.txt")]}

    monkeypatch.setattr(supervisor_mod, "BRIDGE_VERSION", "1.2.0")
    monkeypatch.setattr(supervisor_mod, "_gh_token", lambda: "")
    monkeypatch.setattr(supervisor_mod.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(supervisor_mod, "_sha256_matches", lambda *a: True)
    target = str(tmp_path / "whatsapp-bridge")
    assert supervisor_mod._download_release_binary(target)[0]
    assert supervisor_mod._installed_version(target) == "v1.3.0"
    assert not supervisor_mod._is_outdated("v1.3.0")


def test_update_si_falla_el_reemplazo_relanza_el_bridge(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", installed="1.1.0")

    def locked(src, dst):
        raise PermissionError("archivo en uso")

    monkeypatch.setattr(supervisor_mod.os, "replace", locked)
    ok, msg = supervisor_mod.update_bridge(shutdown_wait_s=0.01)
    assert not ok and "archivo en uso" in msg
    assert fake.calls == ["fetch", "shutdown", "spawn"]
    assert fake.bin.read_text() == "viejo"
    assert supervisor_mod._installed_version(str(fake.bin)) == "1.1.0"
    assert list(tmp_path.glob("*.new*")) == []


def test_update_espera_a_que_se_suelte_el_ejecutable(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", installed="1.1.0")
    real, attempts = os.replace, []

    def busy_once(src, dst):
        attempts.append(dst)
        if len(attempts) == 1:
            raise PermissionError("archivo en uso")
        real(src, dst)

    monkeypatch.setattr(supervisor_mod.os, "replace", busy_once)
    assert supervisor_mod.update_bridge() == (True, "bridge spawned")
    assert fake.bin.read_text() == "nuevo"


def test_update_completa_un_relanzamiento_interrumpido(tmp_path, monkeypatch):
    # La ventana se cerro tras apagar el bridge y antes de relanzarlo.
    fake = FakeBridge(monkeypatch, tmp_path, installed="1.2.0")
    marker = tmp_path / "whatsapp-bridge.restart"
    marker.touch()
    assert supervisor_mod.update_bridge() == (True, "bridge spawned")
    assert fake.calls == ["spawn"]
    assert not marker.exists()


def test_update_recicla_un_bridge_arrancado_durante_la_descarga(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, installed="1.1.0")
    fetch = supervisor_mod._fetch_plugin_bridge

    def fetch_while_started(out_path):
        fake.running = "1.1.0"
        return fetch(out_path)

    monkeypatch.setattr(supervisor_mod, "_fetch_plugin_bridge", fetch_while_started)
    assert supervisor_mod.update_bridge()[0]
    assert fake.calls == ["fetch", "shutdown", "spawn"]


def test_ensure_bridge_no_repite_una_actualizacion_fallida(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, running="1.1.0", installed="1.1.0", fetch_ok=False)
    monkeypatch.setattr(supervisor_mod, "_update_retry_at", 0.0)
    for _ in range(3):
        result = supervisor_mod.ensure_bridge()
        assert result["ok"] and not result["spawned"]
    assert fake.calls == ["fetch"]
    # Si el bridge ya no esta en marcha hay que volver a intentarlo antes de lanzarlo.
    fake.running = None
    supervisor_mod.ensure_bridge()
    assert fake.calls == ["fetch", "fetch", "spawn"]


def _session_db(path, devices):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE whatsmeow_device (jid TEXT)")
        conn.executemany("INSERT INTO whatsmeow_device VALUES (?)", [("x@s.whatsapp.net",)] * devices)


@pytest.mark.parametrize("version", ["", "1.2.0"])
@pytest.mark.parametrize(
    "devices, starts",
    [(1, True), (0, False), (None, False)],
    ids=["vinculada", "sin_vincular", "sin_store"],
)
def test_al_iniciar_solo_arranca_el_bridge_con_una_cuenta_vinculada(
    tmp_path, monkeypatch, version, devices, starts
):
    """Sin cuenta, arrancarlo abriria un emparejamiento por QR que nadie pidio."""
    db = tmp_path / "whatsapp.db"
    if devices is not None:
        _session_db(db, devices)
    calls = []
    monkeypatch.setattr(supervisor_mod, "WHATSAPP_DB_PATH", str(db))
    monkeypatch.setattr(supervisor_mod, "BRIDGE_VERSION", version)
    monkeypatch.setattr(
        supervisor_mod, "ensure_bridge",
        lambda only_if_linked: calls.append("ensure") or {"ok": True},
    )
    monkeypatch.setattr(supervisor_mod, "update_bridge", lambda: calls.append("update") or (True, ""))
    supervisor_mod.start_bridge_in_background().join(5)
    # ensure_bridge ya actualiza; sin cuenta, el plugin conserva solo la actualizacion.
    assert calls == (["ensure"] if starts else ["update"] if version else [])
    assert db.exists() is (devices is not None), "consultar la sesion no debe crear el store"


def test_varias_ventanas_lanzan_un_solo_bridge(tmp_path, monkeypatch):
    """Uno de mas quedaria a la espera del store y ocuparia el lugar del que se apague."""
    fake = FakeBridge(monkeypatch, tmp_path)

    def slow_spawn():
        fake.calls.append("spawn")
        threading.Timer(0.3, lambda: setattr(fake, "running", "1.2.0")).start()
        return True, "bridge spawned"

    monkeypatch.setattr(supervisor_mod, "spawn_bridge", slow_spawn)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(supervisor_mod.ensure_bridge()))
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert fake.calls == ["spawn"]
    assert [r["ok"] for r in results] == [True] * 3


def test_al_iniciar_no_hace_cola_si_otra_ventana_lo_esta_lanzando(tmp_path, monkeypatch):
    """Quien espera su turno volveria a levantar un bridge que el usuario ya apago."""
    fake = FakeBridge(monkeypatch, tmp_path, installed="1.2.0")
    db = tmp_path / "whatsapp.db"
    _session_db(db, 1)
    monkeypatch.setattr(supervisor_mod, "WHATSAPP_DB_PATH", str(db))
    with supervisor_mod._launch_lock(1):
        thread = supervisor_mod.start_bridge_in_background()
        thread.join(3)
        assert not thread.is_alive()
    assert fake.calls == []


def test_no_arranca_si_la_cuenta_se_desvinculo_durante_la_actualizacion(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path, installed="1.2.0")
    db = tmp_path / "whatsapp.db"
    _session_db(db, 0)
    monkeypatch.setattr(supervisor_mod, "WHATSAPP_DB_PATH", str(db))
    assert supervisor_mod.ensure_bridge(only_if_linked=True)["ok"]
    assert fake.calls == []


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="necesita permisos POSIX sin root")
def test_lanza_con_el_binario_en_una_carpeta_de_solo_lectura(tmp_path, monkeypatch):
    fake = FakeBridge(monkeypatch, tmp_path)
    folder = tmp_path / "solo-lectura"
    folder.mkdir()
    binary = folder / "whatsapp-bridge"
    binary.write_text("bin")
    monkeypatch.setattr(supervisor_mod, "BRIDGE_VERSION", "")
    monkeypatch.setattr(supervisor_mod, "BRIDGE_BIN_PATH", str(binary))
    folder.chmod(0o555)
    try:
        assert supervisor_mod.ensure_bridge()["ok"]
    finally:
        folder.chmod(0o755)
    assert fake.calls == ["spawn"]


def test_store_dir_mueve_tambien_las_rutas_de_lectura(tmp_path):
    """El bridge escribe donde dice WHATSAPP_STORE_DIR: el server debe leer ahi."""
    code = (
        "from whatsapp_mcp import config as c; "
        "print(c.STORE_DIR, c.MESSAGES_DB_PATH, c.WHATSAPP_DB_PATH, c.BRIDGE_TOKEN_PATH, sep='\\n')"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("WHATSAPP_")}
    out = subprocess.run(
        [sys.executable, "-c", code], env={**env, "WHATSAPP_STORE_DIR": str(tmp_path)},
        capture_output=True, text=True, check=True, cwd=os.path.dirname(__file__),
    ).stdout.split("\n")
    names = ["messages.db", "whatsapp.db", ".bridge_token"]
    assert out[:4] == [str(tmp_path), *(str(tmp_path / n) for n in names)]
