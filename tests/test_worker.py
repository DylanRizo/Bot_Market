"""Pruebas del trabajador, sobre todo la regla que evita anuncios duplicados."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

import marketplace_scheduler_worker as worker
from conftest import enqueue_job


def config(mode: str = "autonomous", **overrides):
    base = {
        "mode": mode,
        "retry_delay_minutes": 30,
        "max_attempts": 3,
        "paused_accounts": [],
        "enabled": True,
    }
    base.update(overrides)
    return base


@pytest.fixture()
def worker_env(monkeypatch, tmp_path):
    """Aisla el trabajador: sin Chrome, sin subprocesos y con intenciones en tmp."""
    intents = tmp_path / "intents"
    intents.mkdir()
    monkeypatch.setattr(worker, "PUBLISH_INTENTS_DIR", intents)
    monkeypatch.setattr(worker, "campaign_for_item", lambda item, cfg: tmp_path / "campana.json")
    monkeypatch.setattr(worker, "preflight", lambda item, cfg: (True, "", "navegador listo"))

    def set_subprocess(returncode: int, output: str = "", crea_intencion: str | None = None,
                       timeout: bool = False, salida_error=""):
        def fake_run(command, **kwargs):
            if crea_intencion:
                (intents / f"{crea_intencion}.json").write_text("{}", encoding="utf-8")
            if timeout:
                raise subprocess.TimeoutExpired(command, 600, output=output, stderr=salida_error)
            return subprocess.CompletedProcess(command, returncode, output, "")

        monkeypatch.setattr(worker.subprocess, "run", fake_run)

    return SimpleNamespace(intents=intents, set_subprocess=set_subprocess)


# --- clasificacion de errores ------------------------------------------------

def test_timeout_es_bloqueante_solo_al_publicar():
    assert worker.classify_failure("proceso timed out", 124, publishing=False)[0] == "TIMEOUT"
    assert worker.classify_failure("proceso timed out", 124, publishing=True)[0] == "PUBLISH_OUTCOME_UNKNOWN"


def test_timeout_se_detecta_por_bandera_y_no_por_el_texto():
    """El hijo no imprime 'timed out': el aviso llega en la excepcion."""
    salida = "llenando el formulario..."
    assert worker.classify_failure(salida, 124, publishing=False)[0] == "PUBLISHER_FAILED"
    assert worker.classify_failure(salida, 124, publishing=False, timed_out=True)[0] == "TIMEOUT"
    assert worker.classify_failure(salida, 124, publishing=True, timed_out=True)[0] == "PUBLISH_OUTCOME_UNKNOWN"


def test_classify_failure_respeta_el_codigo_del_publicador():
    salida = "[marketplace-browser] [error-code:SESSION_BLOCKED] stage=open-session"
    assert worker.classify_failure(salida, 1)[0] == "SESSION_BLOCKED"


def test_listing_url_se_extrae_de_la_salida():
    salida = "ruido\n[marketplace-browser] [listing-url:https://facebook.com/item/7]\n[publish-confirmed]"
    assert worker.listing_url_from_output(salida) == "https://facebook.com/item/7"
    assert worker.listing_url_from_output("sin nada") == ""


# --- el bug de los duplicados ------------------------------------------------

def test_fallo_tras_pulsar_publish_bloquea_y_no_reintenta(store, worker_env):
    """Si quedo archivo de intencion, el anuncio pudo crearse: prohibido reintentar."""
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    worker_env.set_subprocess(1, "el navegador murio", crea_intencion=queue_id)
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "blocked"
    assert resultado["next_attempt_at"] is None, "no debe quedar ningun reintento programado"
    alertas = store.list_alerts()
    assert [alerta["code"] for alerta in alertas] == ["PUBLISH_OUTCOME_UNKNOWN"]
    assert (worker_env.intents / f"{queue_id}.json").exists(), "la intencion se conserva hasta revisarla"


def test_timeout_al_publicar_bloquea_aunque_no_haya_intencion(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    worker_env.set_subprocess(0, "quedo colgado", timeout=True)
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "blocked"
    assert resultado["next_attempt_at"] is None


def test_timeout_en_linux_con_bytes_no_tumba_al_trabajador(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    worker_env.set_subprocess(124, output=b"abriendo\xc3\xb3", timeout=True, salida_error=None)
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "blocked"
    assert resultado["next_attempt_at"] is None


def test_fallo_temporal_sin_intencion_si_se_reintenta(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00", max_attempts=3)
    worker_env.set_subprocess(1, "fallo raro del publicador")
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "retry"
    assert resultado["next_attempt_at"] is not None


def test_publicacion_correcta_guarda_la_url_y_limpia_la_intencion(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    salida = "[marketplace-browser] [listing-url:https://facebook.com/item/42]\n[publish-confirmed]"
    worker_env.set_subprocess(0, salida, crea_intencion=queue_id)
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "published"
    assert resultado["listing_url"] == "https://facebook.com/item/42"
    assert not (worker_env.intents / f"{queue_id}.json").exists()


def test_una_intencion_vieja_no_bloquea_el_intento_siguiente(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    (worker_env.intents / f"{queue_id}.json").write_text("{}", encoding="utf-8")
    worker_env.set_subprocess(0, "[listing-url:https://facebook.com/item/8]")
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    assert store.get_queue_item(queue_id)["status"] == "published"


def test_duplicado_por_huella_ya_publicada_se_omite(store, worker_env):
    primero = enqueue_job(store, scheduled_at="2020-01-01T09:00:00", dedupe_key="a")
    store.mark_published(primero)
    segundo = enqueue_job(store, scheduled_at="2020-01-01T10:00:00", dedupe_key="b")
    worker_env.set_subprocess(0, "")
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    assert store.get_queue_item(segundo)["status"] == "skipped"


# --- aprobacion --------------------------------------------------------------

def test_la_aprobacion_se_revisa_antes_de_abrir_chrome(store, worker_env, monkeypatch):
    def preflight_prohibido(item, cfg):
        raise AssertionError("no se debe abrir el navegador para un elemento sin aprobar")

    monkeypatch.setattr(worker, "preflight", preflight_prohibido)
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00", approved=False)
    item = store.claim_due()

    worker.run_item(store, item, config("semiautomatic"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "planned"
    assert resultado["detail"] == "Pendiente de aprobacion humana."


def test_modo_simulacion_no_marca_publicado(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    worker_env.set_subprocess(0, "PLAN job=0")
    item = store.claim_due()

    worker.run_item(store, item, config("simulation"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "tested"
    assert store.publication_exists(resultado["account"], resultado["fingerprint"]) is False


# --- proteccion de cuenta ----------------------------------------------------

def test_detalle_legible_usa_la_linea_de_error_del_publicador():
    salida = (
        "[marketplace-browser] [error-code:FORM_FIELD] stage=category\n"
        "[marketplace-browser] ERROR: No pude seleccionar Category=Men's clothing & shoes.\n"
        "Fallo el job 0: Camisa sin mangas"
    )
    code, detail = worker.classify_failure(salida, 1, publishing=True)
    assert code == "FORM_FIELD"
    assert detail == "No pude seleccionar Category=Men's clothing & shoes."


def test_limite_de_cuenta_pospone_sin_gastar_intento(store, worker_env, monkeypatch):
    from marketplace_safety import save_safety

    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00", max_attempts=2)
    store.record_publish_event("cuenta1", "anterior", "prueba")
    llamado = []
    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: llamado.append(a))
    save_safety(store, {"min_gap_minutes": 120})
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert not llamado, "no debe abrir Facebook"
    assert resultado["status"] == "queued"
    assert resultado["attempts"] == 0
    assert resultado["next_attempt_at"] > resultado["updated_at"]
    assert "proteccion de cuenta" in resultado["detail"]
    assert store.claim_due() is None, "no se vuelve a tomar antes de tiempo"


def test_prueba_sin_publicar_no_la_frena_la_proteccion(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    store.record_publish_event("cuenta1", "anterior", "prueba")
    worker_env.set_subprocess(0, "formulario probado")
    item = store.claim_due()

    worker.run_item(store, item, config("dry_run"))

    assert store.get_queue_item(queue_id)["status"] == "tested"


def test_espera_del_runner_se_reprograma(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00", max_attempts=1)
    salida = "[marketplace-browser] [error-code:SAFETY_HOLD] Proteccion de cuenta: limite\nProteccion de cuenta"
    worker_env.set_subprocess(1, salida)
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    resultado = store.get_queue_item(queue_id)
    assert resultado["status"] == "queued"
    assert resultado["attempts"] == 0
    assert not store.list_alerts()


def test_restriccion_de_facebook_bloquea(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00", max_attempts=3)
    worker_env.set_subprocess(1, "[marketplace-browser] [error-code:ACCOUNT_RESTRICTED] stage=open-session")
    item = store.claim_due()

    worker.run_item(store, item, config("autonomous"))

    assert store.get_queue_item(queue_id)["status"] == "blocked"


def test_publicada_limpia_el_detalle_del_fallo_anterior(store, worker_env):
    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    store.update_queue_item(queue_id, detail="Fallo el job 0: algo")
    store.mark_published(queue_id)
    assert store.get_queue_item(queue_id)["detail"] == "Publicada en Marketplace."


def test_el_trabajador_deja_su_numero_de_proceso(tmp_path):
    import os

    archivo = tmp_path / "worker.pid"
    worker.register_pid(archivo)
    assert archivo.read_text(encoding="utf-8") == str(os.getpid())


def test_cierra_solo_el_chrome_que_abrio_el_bot(monkeypatch):
    import marketplace_scheduler_worker as worker

    monkeypatch.setattr(worker, "_BOT_OPENED", {})
    abiertos = {"127.0.0.1:9223"}  # Chrome de Dylan ya abierto por la persona
    monkeypatch.setattr(worker, "chrome_status", lambda address: (address in abiertos, "Chrome"))
    monkeypatch.setattr(
        worker.marketplace_platform, "open_chrome", lambda account, port, profile: abiertos.add(f"127.0.0.1:{port}")
    )
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    limpiados = []
    monkeypatch.setattr(worker, "close_extra_tabs", lambda address: limpiados.append(address) or 0)

    assert worker.ensure_chrome("sebastian", {"debugger_address": "127.0.0.1:9222"})[0]
    assert worker.ensure_chrome("Dylan", {"debugger_address": "127.0.0.1:9223"})[0]
    # Las pestanas del Chrome que abrio la persona no se tocan.
    assert limpiados == ["127.0.0.1:9222"]
    cerrados = []
    assert worker.release_idle_chrome(lambda address: cerrados.append(address) or True) == ["sebastian"]
    assert cerrados == ["127.0.0.1:9222"]
    # Ya cerrado: la siguiente vuelta no intenta nada.
    assert worker.release_idle_chrome(lambda address: cerrados.append(address) or True) == []


def chrome_con_pestanas(monkeypatch, pestanas):
    """Chrome simulado: responde /json/list y quita las pestanas que se cierran."""
    import io

    import marketplace_scheduler_worker as worker

    def abrir(url, timeout=0):
        if "/json/close/" in url:
            quitar = url.rsplit("/", 1)[-1]
            pestanas[:] = [p for p in pestanas if p["id"] != quitar]
            return io.BytesIO(b"Target is closing")
        return io.BytesIO(json.dumps(pestanas).encode())

    monkeypatch.setattr(worker.urllib.request, "urlopen", abrir)
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    return worker


def test_deja_una_sola_pestana_de_marketplace(monkeypatch):
    base = "https://www.facebook.com/marketplace"
    pestanas = [{"id": "form", "type": "page", "url": base + "/create/item"}]
    pestanas += [{"id": f"p{n}", "type": "page", "url": base} for n in range(34)]
    pestanas.append({"id": "sw", "type": "service_worker", "url": base})
    worker = chrome_con_pestanas(monkeypatch, pestanas)
    assert worker.close_extra_tabs("127.0.0.1:9225") == 34
    assert [p["id"] for p in pestanas] == ["p0", "sw"]


def test_una_sola_pestana_no_se_cierra(monkeypatch):
    pestanas = [{"id": "x", "type": "page", "url": "https://www.facebook.com/login"}]
    worker = chrome_con_pestanas(monkeypatch, pestanas)
    assert worker.close_extra_tabs("127.0.0.1:9225") == 0
    assert len(pestanas) == 1


def test_si_no_puede_ver_las_pestanas_sigue_adelante(monkeypatch):
    import marketplace_scheduler_worker as worker

    def falla(*args, **kwargs):
        raise OSError("sin respuesta")

    monkeypatch.setattr(worker.urllib.request, "urlopen", falla)
    assert worker.close_extra_tabs("127.0.0.1:9225") == 0


def test_cerrar_chrome_que_no_responde_no_falla():
    import marketplace_scheduler_worker as worker

    assert worker.close_chrome("127.0.0.1:1") is False


def test_cerrar_chrome_se_conecta_sin_origin(monkeypatch):
    """Chrome rechaza con 403 las conexiones con encabezado Origin (asi fallo el 22 de octubre)."""
    import io
    import json as json_module

    import websocket

    import marketplace_scheduler_worker as worker

    pedidos = {}

    class Conexion:
        def send(self, texto):
            pedidos["enviado"] = json_module.loads(texto)

        def recv(self):
            return "{}"

        def close(self):
            pass

    def conectar(url, **opciones):
        pedidos["opciones"] = opciones
        return Conexion()

    monkeypatch.setattr(worker.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(
        b'{"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/x"}'))
    monkeypatch.setattr(websocket, "create_connection", conectar)
    assert worker.close_chrome("127.0.0.1:9222") is True
    assert pedidos["opciones"]["suppress_origin"] is True
    assert pedidos["enviado"]["method"] == "Browser.close"


def test_si_chrome_no_abre_la_publicacion_se_pospone_no_se_bloquea(store, monkeypatch):
    import marketplace_scheduler_worker as worker
    from conftest import enqueue_job

    queue_id = enqueue_job(store, scheduled_at="2020-01-01T09:00:00")
    monkeypatch.setattr(worker, "check_can_publish", lambda store, account: (True, "", "", ""))
    monkeypatch.setattr(worker, "preflight", lambda item, cfg: (False, "BROWSER_NOT_READY", "Chrome no responde"))
    worker.run_item(store, store.claim_due(), {"mode": "autonomous", "retry_delay_minutes": 30})
    item = store.get_queue_item(queue_id)
    assert item["status"] == "queued" and item["next_attempt_at"] > "2020"
    assert [alert["code"] for alert in store.list_alerts()] == ["BROWSER_NOT_READY"]


def test_una_vuelta_trabada_deja_la_pila_en_el_registro_y_cierra(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    script = tmp_path / "trabado.py"
    script.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
        "import marketplace_scheduler_worker as w\n"
        "w.arm_hang_guard(1)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "Timeout" in result.stderr and "trabado.py" in result.stderr
