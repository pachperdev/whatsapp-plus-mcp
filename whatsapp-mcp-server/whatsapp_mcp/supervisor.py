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
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Tuple

import requests

from whatsapp_mcp import bridge
from whatsapp_mcp.config import (
    BRIDGE_BIN_PATH,
    BRIDGE_LOG_PATH,
    BRIDGE_SRC_DIR,
    RELEASE_REPO,
    STORE_DIR,
    logger,
)


def _run_go_build(src_dir: str, out_path: str) -> Tuple[bool, str]:
    """Compila el bridge Go desde src_dir hacia out_path. Separado para poder testearlo."""
    try:
        proc = subprocess.run(
            ["go", "build", "-o", out_path, "."],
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


def _download_release_binary(bin_path: str) -> Tuple[bool, str]:
    """Descarga el binario precompilado del último GitHub Release y verifica su SHA256.

    Instalación atómica (tmp + os.replace) para que un fallo a mitad de descarga jamás
    deje un binario corrupto en bin_path. Cualquier fallo devuelve (False, motivo) y el
    caller cae al siguiente nivel de la cascada (go build local).
    """
    asset_name = _platform_asset_name()
    headers = {"Accept": "application/vnd.github+json"}
    token = _gh_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        rel = requests.get(
            f"https://api.github.com/repos/{RELEASE_REPO}/releases/latest",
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
    return True, f"binario {asset_name} descargado y verificado (SHA256 OK)"


def ensure_bridge_binary(bin_path: str) -> Tuple[bool, str]:
    """Garantiza el binario del bridge resolviendo en cascada (plug-and-play).

    1. Ya existe en bin_path -> usarlo.
    2. Descargar el binario precompilado del último GitHub Release (verificado SHA256).
    3. Fallback: compilar con Go desde BRIDGE_SRC_DIR (el código incluido en el plugin).
    4. Error accionable con los motivos de ambos intentos.

    bin_path vive fuera del directorio del plugin (~/.whatsapp-mcp/bin en modo plugin)
    para sobrevivir updates.
    """
    if os.path.isfile(bin_path):
        return True, ""

    dl_ok, dl_msg = _download_release_binary(bin_path)
    if dl_ok:
        logger.info(dl_msg)
        return True, dl_msg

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


def ensure_bridge(timeout_s: float = 20.0) -> Dict[str, Any]:
    """Garantiza un bridge respondiendo en el puerto configurado.

    Health check primero: si /api/status responde, se ADOPTA ese bridge (la validacion
    previa que evita conexiones duplicadas). Si no responde, lanza el binario y espera
    a que la API sirva. Devuelve {"ok", "spawned", "status", "message"}.
    """
    st = bridge.get_status()
    if st.get("success"):
        return {"ok": True, "spawned": False, "status": st}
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
