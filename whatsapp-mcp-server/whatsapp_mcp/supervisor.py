"""Supervisor del bridge: ciclo de vida del proceso y login autogestionado (plug-and-play).

El server MCP es el unico proceso que el cliente (Claude Desktop/Code) arranca. Estas
funciones le permiten adoptar un bridge sano existente (nunca duplicar conexiones),
lanzar uno si no hay, y reciclarlo cuando la sesion quedo zombie. El bind loopback del
bridge actua de mutex natural: dos bridges sobre el mismo puerto son imposibles.
"""
import base64
import hashlib
import os
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from contextlib import closing, contextmanager
from typing import Any, ContextManager, Dict, Iterator, Tuple

import requests

from whatsapp_mcp import bridge
from whatsapp_mcp.config import (
    BRIDGE_BIN_PATH,
    BRIDGE_LOG_PATH,
    BRIDGE_SRC_DIR,
    BRIDGE_VERSION,
    RELEASE_REPO,
    STORE_DIR,
    WHATSAPP_DB_PATH,
    logger,
)


def _run_go_build(src_dir: str, out_path: str) -> Tuple[bool, str]:
    """Compila el bridge Go desde src_dir hacia out_path. Separado para poder testearlo."""
    ldflags = f"-X main.version={BRIDGE_VERSION or 'dev'}"
    try:
        proc = subprocess.run(
            ["go", "build", "-ldflags", ldflags, "-o", out_path, "."],
            cwd=src_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"go build fallo: {e}"
    if proc.returncode != 0:
        return False, f"go build fallo: {proc.stderr.strip()[:500]}"
    return True, ""


def _platform_asset_name() -> str:
    """Nombre del asset de GitHub Releases para esta plataforma (convención GoReleaser)."""
    system = platform.system().lower()  # darwin | linux | windows
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine, machine
    )
    suffix = ".exe" if system == "windows" else ""
    return f"whatsapp-bridge-{system}-{arch}{suffix}"


def _sha256_matches(data: bytes, asset_name: str, checksums_txt: str) -> bool:
    """Verifica data contra la línea de asset_name en un checksums.txt (formato sha256sum)."""
    digest = hashlib.sha256(data).hexdigest()
    for line in checksums_txt.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == asset_name:
            return parts[0] == digest
    return False


def _gh_token() -> str:
    """Token para la API de GitHub (repo privado): env GITHUB_TOKEN/GH_TOKEN o `gh auth token`."""
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=10
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _download_release_binary(bin_path: str, tag: str = "") -> Tuple[bool, str]:
    """Descarga el binario precompilado de un GitHub Release y verifica su SHA256.

    tag elige el release; vacio = el ultimo.

    Instalación atómica (tmp + os.replace) para que un fallo a mitad de descarga jamás
    deje un binario corrupto en bin_path. Cualquier fallo devuelve (False, motivo) y el
    caller cae al siguiente nivel de la cascada (go build local).
    """
    asset_name = _platform_asset_name()
    release = f"tags/{tag}" if tag else "latest"
    headers = {"Accept": "application/vnd.github+json"}
    token = _gh_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        rel = requests.get(
            f"https://api.github.com/repos/{RELEASE_REPO}/releases/{release}",
            headers=headers,
            timeout=(5, 30),
        )
        if rel.status_code != 200:
            return False, f"release: HTTP {rel.status_code}"
        assets = {a["name"]: a for a in rel.json().get("assets", [])}
        if asset_name not in assets or "checksums.txt" not in assets:
            return False, f"release sin asset {asset_name} o checksums.txt"

        # Los assets de repos privados solo se descargan via su API url con Accept octet-stream.
        dl_headers = dict(headers)
        dl_headers["Accept"] = "application/octet-stream"
        checksums = requests.get(
            assets["checksums.txt"]["url"], headers=dl_headers, timeout=(5, 30)
        )
        binary = requests.get(assets[asset_name]["url"], headers=dl_headers, timeout=(5, 120))
        if checksums.status_code != 200 or binary.status_code != 200:
            return False, f"descarga: HTTP {checksums.status_code}/{binary.status_code}"
    except requests.RequestException as e:
        return False, f"release: {e}"

    if not _sha256_matches(binary.content, asset_name, checksums.text):
        return False, f"checksum SHA256 no coincide para {asset_name} (descarga descartada)"

    os.makedirs(os.path.dirname(bin_path) or ".", exist_ok=True)
    tmp_path = bin_path + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(binary.content)
    os.chmod(tmp_path, 0o755)
    os.replace(tmp_path, bin_path)
    if BRIDGE_VERSION and not tag:
        # El ultimo release puede no ser el del plugin: anotar cual es de verdad.
        _write_installed_version(bin_path, rel.json().get("tag_name", ""))
    return True, f"binario {asset_name} descargado y verificado (SHA256 OK)"


def _version_tuple(version: str) -> Tuple[int, ...]:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version)
    return tuple(int(n) for n in m.groups()) if m else ()


def _is_outdated(version: str) -> bool:
    """True si version es anterior a la que exige el plugin.

    "" es un bridge previo a que se publicara la version. Una version no numerica ("dev")
    o mas nueva no se toca: otra ventana puede tener un plugin mas reciente.
    """
    required = _version_tuple(BRIDGE_VERSION)
    if not required:
        return False
    return not version or bool(_version_tuple(version)) and _version_tuple(version) < required


def _installed_version(bin_path: str) -> str:
    """Version anotada al instalar bin_path (ejecutarlo para preguntarle lo arrancaria)."""
    try:
        with open(bin_path + ".version", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _write_installed_version(bin_path: str, version: str) -> None:
    with open(bin_path + ".version", "w", encoding="utf-8") as f:
        f.write(version)


# Espera por otra ventana que este instalando. Sin bridge no hay alternativa: se cubre el peor
# caso (descarga + `go build`). Para actualizar se espera menos: mientras, sirve el que hay.
_INSTALL_WAIT_S = 600.0
_UPDATE_WAIT_S = 60.0


@contextmanager
def _exclusive_lock(path: str, timeout_s: float) -> Iterator[None]:
    """Un solo titular a la vez, entre hilos y entre procesos.

    Cada ventana de Claude corre su propio server MCP y todas comparten el bridge. Como en
    el bridge, es una transaccion EXCLUSIVE: el sistema la suelta si el proceso muere.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout_s, isolation_level=None)
    with closing(conn):
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as e:
            raise TimeoutError(f"otra ventana lo esta haciendo ({e})") from e
        yield


def _install_lock(timeout_s: float) -> ContextManager[None]:
    """Protege el binario instalado."""
    return _exclusive_lock(BRIDGE_BIN_PATH + ".lock", timeout_s)


def _launch_lock(timeout_s: float) -> ContextManager[None]:
    """Protege "no hay bridge, lanzo uno y espero a que responda". Se toma ANTES que
    _install_lock, nunca al reves: lanzar puede requerir instalar. Vive en el store, que
    siempre es escribible; la carpeta del binario puede no serlo."""
    return _exclusive_lock(os.path.join(STORE_DIR, "launch.lock"), timeout_s)


def _fetch_plugin_bridge(out_path: str) -> Tuple[bool, str]:
    """Deja en out_path el bridge de la version del plugin: su release o la fuente incluida."""
    ok, dl_msg = _download_release_binary(out_path, f"v{BRIDGE_VERSION}")
    if ok:
        return True, dl_msg
    if not shutil.which("go"):
        return False, f"bridge {BRIDGE_VERSION} no disponible ({dl_msg}) y no hay Go para compilarlo"
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    ok, err = _run_go_build(BRIDGE_SRC_DIR, out_path)
    return ok, f"bridge {BRIDGE_VERSION} compilado" if ok else err


def ensure_bridge_binary(bin_path: str) -> Tuple[bool, str]:
    """Garantiza el binario del bridge resolviendo en cascada (plug-and-play).

    1. Ya existe en bin_path -> usarlo.
    2. En modo plugin, la version exacta del plugin (release o fuente incluida).
    3. Descargar el binario precompilado del último GitHub Release (verificado SHA256).
    4. En modo repo, compilar con Go desde BRIDGE_SRC_DIR (en modo plugin ya se intento en 2).
    5. Error accionable con los motivos de ambos intentos.

    bin_path vive fuera del directorio del plugin (~/.whatsapp-mcp/bin en modo plugin)
    para sobrevivir updates.
    """
    if os.path.isfile(bin_path):
        return True, ""
    if not BRIDGE_VERSION:
        return _install_bridge_binary(bin_path)
    try:
        with _install_lock(_INSTALL_WAIT_S):
            # Otra ventana pudo instalarlo mientras se esperaba.
            return (True, "") if os.path.isfile(bin_path) else _install_bridge_binary(bin_path)
    except (OSError, sqlite3.Error) as e:
        return False, f"no se pudo instalar el bridge: {e}"


def _install_bridge_binary(bin_path: str) -> Tuple[bool, str]:
    if BRIDGE_VERSION:
        ok, msg = _fetch_plugin_bridge(bin_path)
        if ok:
            _write_installed_version(bin_path, BRIDGE_VERSION)
            return True, msg
        logger.warning(msg)

    dl_ok, dl_msg = _download_release_binary(bin_path)
    if dl_ok:
        logger.info(dl_msg)
        return True, dl_msg
    if BRIDGE_VERSION:
        dl_msg = f"{msg}; ultimo release: {dl_msg}"
        if shutil.which("go"):
            return False, dl_msg

    if not shutil.which("go"):
        return False, (
            f"no existe el binario del bridge ({bin_path}); la descarga del release fallo "
            f"({dl_msg}) y no hay toolchain Go para compilarlo. Instala Go "
            "(https://go.dev/dl/ o `brew install go`) y reintenta, o compila manualmente "
            "y apunta WHATSAPP_BRIDGE_BIN al binario."
        )
    logger.info(
        f"release no disponible ({dl_msg}); compilando el bridge "
        f"({BRIDGE_SRC_DIR} -> {bin_path})..."
    )
    os.makedirs(os.path.dirname(bin_path) or ".", exist_ok=True)
    ok, err = _run_go_build(BRIDGE_SRC_DIR, bin_path)
    if not ok:
        return False, err
    return True, "bridge compilado"


def spawn_bridge() -> Tuple[bool, str]:
    """Lanza el binario del bridge como daemon independiente del server MCP.

    start_new_session=True lo desacopla: si el cliente MCP reinicia el server, el bridge
    (y la sesion WhatsApp) sobreviven y la proxima instancia lo adopta via health check.
    stdout/stderr van al log del store porque ya no hay terminal.
    """
    ok, msg = ensure_bridge_binary(BRIDGE_BIN_PATH)
    if not ok:
        return False, msg
    env = dict(os.environ)
    env.setdefault("WHATSAPP_STORE_DIR", STORE_DIR)
    try:
        # El store y el log deben existir antes del primer arranque (modo plugin arranca
        # sin ~/.whatsapp-mcp; el token y las DBs se crean dentro).
        os.makedirs(STORE_DIR, exist_ok=True)
        with open(BRIDGE_LOG_PATH, "ab") as logf:
            subprocess.Popen(
                [BRIDGE_BIN_PATH],
                stdout=logf,
                stderr=logf,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
                cwd=os.path.dirname(BRIDGE_BIN_PATH) or None,
            )
        return True, "bridge spawned"
    except OSError as e:
        return False, f"failed to spawn bridge: {e}"


# Drenaje maximo de requests en vuelo de los bridges hasta v1.1.0.
_LEGACY_DRAIN_S = 5.0


def _wait_bridge_down(timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not bridge.get_status().get("success"):
            return True
        time.sleep(0.2)
    return False


def _wait_bridge_up(timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if bridge.get_status().get("success"):
            return True
        time.sleep(0.2)
    return False


def _kill_stuck_bridge(bin_path: str) -> bool:
    """Termina el bridge que ejecuta exactamente bin_path. True si lo hizo.

    Los bridges hasta v1.1.0 ignoran /api/shutdown durante el login QR. Solo para procesos
    SIN sesion vinculada: no hay envios ni historial a medias que cortar. Si hay varios con
    ese binario no se sabe cual es el atascado (otro puede tener sesion) y no se toca
    ninguno. Sin soporte en Windows. En esos casos queda el aviso para cerrarlo a mano.
    """
    if platform.system() == "Windows":
        return False
    try:
        listing = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10
        ).stdout
        rows = (line.strip().partition(" ") for line in listing.splitlines())
        pids = [int(pid) for pid, _, command in rows if command.strip() == bin_path]
        if len(pids) != 1:
            return False
        os.kill(pids[0], signal.SIGKILL)
        return True
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(f"no se pudo terminar el bridge: {e}")
        return False


def update_bridge(shutdown_wait_s: float = 8.0) -> Tuple[bool, str]:
    """Reemplaza un bridge ya instalado o en marcha si es anterior al que exige el plugin.

    Consigue el binario nuevo ANTES de tocar el actual: sin red, todo sigue como estaba.
    Solo relanza el bridge si estaba en marcha; la sesion de WhatsApp vive en el store y
    se conserva. Devuelve (False, motivo) si habia que actualizar y no se pudo.
    """
    if not BRIDGE_VERSION:
        return True, ""
    try:
        with _install_lock(_UPDATE_WAIT_S):
            return _update_bridge_locked(shutdown_wait_s)
    except (OSError, sqlite3.Error) as e:
        return False, f"no se pudo reemplazar el bridge: {e}"


def _replace_binary(staged: str, bin_path: str, wait_s: float) -> None:
    """os.replace con reintentos: en Windows un proceso que aun esta saliendo retiene su .exe."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            os.replace(staged, bin_path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _update_bridge_locked(shutdown_wait_s: float) -> Tuple[bool, str]:
    # Todo se consulta con el bloqueo tomado: otra ventana pudo actualizar mientras tanto.
    st = bridge.get_status()
    installed = os.path.isfile(BRIDGE_BIN_PATH)
    binary_old = installed and _is_outdated(_installed_version(BRIDGE_BIN_PATH))
    # Existe si un intento anterior apago el bridge y no llego a relanzarlo (p. ej. se
    # cerro la ventana en medio): hay que completarlo aunque ya no este en marcha.
    restart_marker = BRIDGE_BIN_PATH + ".restart"
    # El proceso en marcha manda: si es "dev" o igual/mas nuevo, el binario no se toca
    # aunque le falte la marca de version.
    if st.get("success"):
        if not _is_outdated(st.get("version", "")):
            return True, ""
    elif not binary_old and not os.path.exists(restart_marker):
        return True, ""

    needs_binary = binary_old or not installed
    staged = BRIDGE_BIN_PATH + ".new"
    try:
        if needs_binary:
            ok, msg = _fetch_plugin_bridge(staged)
            if not ok:
                return False, msg
            st = bridge.get_status()  # la descarga pudo tardar: alguien pudo arrancarlo
        running = bool(st.get("success"))
        # Parar antes de reemplazar: Windows no permite pisar un ejecutable en uso.
        if running:
            with open(restart_marker, "w", encoding="utf-8"):
                pass
            stopped, msg = _stop_old_bridge(st, shutdown_wait_s)
            if not stopped:
                os.remove(restart_marker)
                return False, msg
        relaunch = running or os.path.exists(restart_marker)
        failure = ""
        if needs_binary:
            try:
                _replace_binary(staged, BRIDGE_BIN_PATH, shutdown_wait_s)
                _write_installed_version(BRIDGE_BIN_PATH, BRIDGE_VERSION)
            except OSError as e:
                # Ya se apago: volver a lanzar el que haya antes que dejarlo caido.
                failure = f"no se pudo reemplazar el bridge: {e}"
    finally:
        if os.path.exists(staged):
            os.remove(staged)
    if not failure:
        logger.info(f"bridge actualizado a {BRIDGE_VERSION}")
    if not relaunch or not os.path.isfile(BRIDGE_BIN_PATH):
        return not failure, failure or "bridge actualizado"
    launched, msg = spawn_bridge()
    if not launched:
        return False, "; ".join(filter(None, [failure, msg]))
    os.remove(restart_marker)
    # Con el bloqueo aun tomado: quien espera no debe creer que no hay bridge y lanzar otro.
    _wait_bridge_up(10.0)
    return not failure, failure or msg


def _stop_old_bridge(st: Dict[str, Any], shutdown_wait_s: float) -> Tuple[bool, str]:
    bridge.shutdown_bridge()
    down = _wait_bridge_down(shutdown_wait_s)
    # Solo con un "false" explicito: ante la duda no se corta una sesion.
    if not down and bridge.get_status().get("logged_in") is False:
        down = _kill_stuck_bridge(BRIDGE_BIN_PATH) and _wait_bridge_down(5.0)
    if not down:
        return False, (
            "hay un bridge anterior en marcha que no responde al apagado; "
            "cierra el proceso whatsapp-bridge y reintenta"
        )
    if not st.get("version") and st.get("logged_in"):
        # Hasta v1.1.0 no hay bloqueo del store y el puerto se libera antes de
        # desconectar: esperar su drenaje para no solapar dos conexiones.
        time.sleep(_LEGACY_DRAIN_S)
    return True, ""


def _has_linked_account() -> bool:
    """True si el store guarda una cuenta vinculada."""
    if not os.path.isfile(WHATSAPP_DB_PATH):
        return False  # sqlite3.connect crearia el archivo
    try:
        # Sin mode=ro: tras un cierre abrupto hay que poder recuperar el journal pendiente.
        with closing(sqlite3.connect(WHATSAPP_DB_PATH, timeout=5)) as conn:
            return conn.execute("SELECT 1 FROM whatsmeow_device LIMIT 1").fetchone() is not None
    except sqlite3.Error as e:
        logger.warning(f"no se pudo leer la sesion de WhatsApp: {e}")
        return False


def start_bridge_in_background() -> threading.Thread:
    """Deja el bridge al dia y en marcha sin demorar el arranque del server MCP.

    Cerrar el cliente puede cerrar tambien el bridge: sin esto no se recibirian mensajes
    hasta el siguiente login. Sin cuenta vinculada no se lanza, porque abriria un QR.
    """

    def run() -> None:
        if _has_linked_account():
            with _login_lock:  # un login simultaneo lanzaria un segundo bridge
                result = ensure_bridge(only_if_linked=True)
            ok, msg = result["ok"], result.get("message", "")
        elif BRIDGE_VERSION:
            ok, msg = update_bridge()
        else:
            return
        if not ok:
            logger.warning(f"el bridge no quedo listo al iniciar: {msg}")

    thread = threading.Thread(target=run, name="bridge-start", daemon=True)
    thread.start()
    return thread


# Tras un fallo, no repetir la descarga y la espera en cada llamada mientras haya bridge.
_UPDATE_RETRY_S = 600.0
_update_retry_at = 0.0


def ensure_bridge(timeout_s: float = 20.0, only_if_linked: bool = False) -> Dict[str, Any]:
    """Garantiza un bridge respondiendo en el puerto configurado.

    Health check primero: si /api/status responde, se ADOPTA ese bridge (la validacion
    previa que evita conexiones duplicadas). Si no responde, lanza el binario y espera
    a que la API sirva. Devuelve {"ok", "spawned", "status", "message"}.
    Antes reemplaza un bridge anterior al plugin; si no puede, sigue con el que haya.
    Con `only_if_linked` (arranque del server) no lanza nada sin cuenta vinculada ni hace
    cola si otra ventana ya lo esta lanzando.
    """
    global _update_retry_at
    st = bridge.get_status()
    if BRIDGE_VERSION and not (st.get("success") and time.monotonic() < _update_retry_at):
        updated, update_msg = update_bridge()
        if not updated:
            logger.warning(f"bridge sin actualizar: {update_msg}")
            _update_retry_at = time.monotonic() + _UPDATE_RETRY_S
        st = bridge.get_status()
    if st.get("success"):
        return {"ok": True, "spawned": False, "status": st}
    try:
        with _launch_lock(0 if only_if_linked else _INSTALL_WAIT_S):
            return _launch_bridge(timeout_s, only_if_linked)
    except TimeoutError as e:
        # Al iniciar basta con que otra ventana lo lance: esperar turno volveria a levantar
        # un bridge que el usuario apago entretanto.
        return {"ok": only_if_linked, "spawned": False, "status": {}, "message": str(e)}
    except (OSError, sqlite3.Error) as e:
        return {"ok": False, "spawned": False, "status": {}, "message": f"no se pudo lanzar el bridge: {e}"}


def _launch_bridge(timeout_s: float, only_if_linked: bool) -> Dict[str, Any]:
    # Otra ventana pudo lanzarlo, o el usuario cerrar sesion, mientras se esperaba el turno.
    st = bridge.get_status()
    if st.get("success"):
        return {"ok": True, "spawned": False, "status": st}
    if only_if_linked and not _has_linked_account():
        return {"ok": True, "spawned": False, "status": {}}
    ok, msg = spawn_bridge()
    if not ok:
        return {"ok": False, "spawned": False, "status": {}, "message": msg}
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.5)
        st = bridge.get_status()
        if st.get("success"):
            return {"ok": True, "spawned": True, "status": st}
    return {
        "ok": False,
        "spawned": True,
        "status": {},
        "message": f"bridge spawned pero /api/status no respondio en {timeout_s:.0f}s (ver bridge.log del store)",
    }


# Las tools corren en paralelo: dos logins a la vez se reciclarian el bridge mutuamente.
_login_lock = threading.Lock()


def acquire_login_qr(
    max_recycles: int = 2, qr_wait_s: float = 15.0, recycle_wait_s: float = 2.0
) -> Dict[str, Any]:
    """Consigue un QR de login vigente, validando/reciclando la sesion segun haga falta.

    Maquina de estados sobre /api/status y /api/qr:
      - logged_in && connected  -> sesion valida existente: NO se genera QR.
      - logged_in && needs_qr   -> sesion zombie (device invalidado remotamente): este
        proceso nunca emitira QR; se recicla (shutdown ordenado + respawn). whatsmeow
        borra la sesion rota en ese ciclo y el respawn siguiente entra en modo QR.
      - !logged_in              -> modo QR: esperar el primer codigo y devolverlo; si el
        canal se agoto ("timeout"), reciclar para obtener un canal fresco.

    `recycle_wait_s` es la pausa tras cada shutdown de reciclaje (default 2.0s en
    produccion, para dar tiempo a que el proceso viejo libere el puerto antes del
    respawn). Se expone como parametro para que los tests lo pongan en 0 y no paguen
    la espera real (~2s por reciclaje); el default preserva el comportamiento de prod.
    """
    with _login_lock:
        return _acquire_login_qr(max_recycles, qr_wait_s, recycle_wait_s)


def _acquire_login_qr(max_recycles: int, qr_wait_s: float, recycle_wait_s: float) -> Dict[str, Any]:
    ensured = ensure_bridge()
    if not ensured["ok"]:
        return {"ok": False, "message": ensured.get("message", "bridge unavailable")}

    for _ in range(max_recycles + 1):
        # Fase 1: dejar que el estado se asiente (un bridge con sesion valida tarda unos
        # segundos en conectar; uno zombie tarda lo mismo en descubrir el 401 remoto).
        st: Dict[str, Any] = ensured["status"]
        deadline = time.monotonic() + qr_wait_s
        recycle = False
        while time.monotonic() < deadline:
            if st.get("success"):
                if st.get("logged_in") and st.get("connected"):
                    return {"ok": True, "logged_in": True, "status": st}
                if st.get("logged_in") and st.get("needs_qr"):
                    recycle = True  # zombie: hay device guardado pero fue invalidado
                    break
                if not st.get("logged_in"):
                    break  # modo QR: pasar a esperar el codigo
            time.sleep(0.5)  # poll agil: cada 500ms ahorra ~2s en la salida del QR
            st = bridge.get_status()
        else:
            if st.get("success") and st.get("logged_in") and not st.get("last_connect_failure"):
                # Sin rechazo de WhatsApp es la red: el bridge reintenta solo y no hay QR.
                return {
                    "ok": False,
                    "message": "la cuenta sigue vinculada, pero el bridge no logra conectar con "
                    "WhatsApp; revisa la conexion a internet (el bridge reintenta solo)",
                }

        # Fase 2: en modo QR, esperar a que el canal emita el codigo vigente.
        if not recycle:
            deadline = time.monotonic() + qr_wait_s
            while time.monotonic() < deadline:
                qr = bridge.get_qr()
                if qr.get("qr_status") == "logged_in":
                    return {"ok": True, "logged_in": True, "status": bridge.get_status()}
                if qr.get("qr_status") == "active":
                    return {"ok": True, "logged_in": False, "qr": qr}
                if qr.get("qr_status") == "timeout":
                    break  # canal agotado: reciclar para un canal fresco
                time.sleep(0.5)

        bridge.shutdown_bridge()
        time.sleep(recycle_wait_s)
        ensured = ensure_bridge()
        if not ensured["ok"]:
            return {"ok": False, "message": ensured.get("message", "bridge unavailable")}

    return {
        "ok": False,
        "message": "no se pudo obtener un QR de login tras reciclar el bridge; ver bridge.log del store",
    }


# --- Watcher de rotación del QR (refresco proactivo de la Vista Previa) ---
#
# Los códigos QR de login rotan cada ~30-60 s. Este watcher (thread daemon del server
# MCP) consulta /api/qr y, en cada rotación, entrega el PNG nuevo al callback para que
# la imagen del visor local se regenere sola — el usuario siempre ve un código vigente
# sin pedirle nada al asistente. Termina al detectar login, canal muerto o timeout.

_qr_watcher_lock = threading.Lock()
_qr_watcher_running = False


def start_qr_preview_watcher(
    refresh_fn, initial_code: str = "", poll_interval_s: float = 2.5, max_seconds: float = 240.0
) -> bool:
    """Arranca (si no hay otro) un watcher que llama refresh_fn(png_bytes) en cada rotación.

    refresh_fn recibe los bytes PNG del código NUEVO. Devuelve False si ya hay un watcher
    activo (nunca hay dos). El thread es daemon: muere con el server MCP.
    """
    global _qr_watcher_running
    with _qr_watcher_lock:
        if _qr_watcher_running:
            return False
        _qr_watcher_running = True

    def _loop() -> None:
        global _qr_watcher_running
        last_code = initial_code
        deadline = time.monotonic() + max_seconds
        # Entre la expiración del código N y la emisión del N+1, /api/qr reporta
        # "timeout" un instante: NO es terminal (ese bug congelaba el preview). Solo
        # rendirse si el estado no-activo persiste (canal muerto) o al confirmar login.
        strikes = 0
        max_strikes = 12  # ~30 s con el poll default
        try:
            while time.monotonic() < deadline:
                time.sleep(poll_interval_s)
                q = bridge.get_qr()
                status = q.get("qr_status")
                if status in ("logged_in", "success"):
                    return  # escaneado: misión cumplida
                if status != "active":
                    strikes += 1
                    if strikes >= max_strikes:
                        return  # canal muerto persistente; un nuevo login_with_qr rearma todo
                    continue
                strikes = 0
                code = q.get("code", "")
                png_b64 = q.get("png_base64", "")
                if code and code != last_code and png_b64:
                    last_code = code
                    try:
                        refresh_fn(base64.b64decode(png_b64))
                    except Exception as e:  # el preview es best-effort; no matar el loop
                        logger.warning(f"qr preview refresh fallo: {e}")
        finally:
            with _qr_watcher_lock:
                _qr_watcher_running = False

    threading.Thread(target=_loop, daemon=True, name="qr-preview-watcher").start()
    return True
