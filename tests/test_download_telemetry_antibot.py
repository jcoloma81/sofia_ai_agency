from fastapi.testclient import TestClient

from main import app
from app.models.actualizador import ActualizadorDownloadLog

client = TestClient(app)

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


def _limpiar_tabla_descargas(db):
    db.query(ActualizadorDownloadLog).delete()
    db.commit()


def test_robots_txt_blocks_download_routes():
    res = client.get("/robots.txt")
    assert res.status_code == 200
    assert "Disallow: /descargar-actualizador" in res.text
    assert "Disallow: /api/" in res.text


def test_direct_get_redirects_without_inflating_metrics(db):
    _limpiar_tabla_descargas(db)

    # Bot con User-Agent falso de Chrome rastreando las 3 URLs directamente
    for path, expected_zip in [
        ("/descargar-actualizador", "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0.zip"),
        ("/descargar-actualizador-latam", "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LATAM_USD.zip"),
        ("/descargar-actualizador-europa", "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_EUROPA_EUR.zip"),
    ]:
        res = client.get(
            path,
            headers={"User-Agent": CHROME_UA, "X-Forwarded-For": "104.37.185.36"},
            follow_redirects=False,
        )
        assert res.status_code == 302
        assert expected_zip in res.headers["location"]

    metricas = client.get("/api/licencias/metricas?pin=9981")
    assert metricas.status_code == 200
    assert metricas.json()["total_descargas"] == 0


def test_human_click_post_registers_and_deduplicates(db):
    _limpiar_tabla_descargas(db)

    # 1. Rechaza intento sin header de clic humano
    r_bad = client.post(
        "/api/licencias/registrar-descarga",
        headers={
            "User-Agent": CHROME_UA,
            "Origin": "https://sof-ia.site",
            "X-Forwarded-For": "190.188.36.4",
        },
        json={"region": "argentina", "so": "windows", "screen": "1366x768", "webdriver": False},
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["registrada"] is False

    # 2. Rechaza headless/webdriver o IP conocida de datacenter
    r_dc = client.post(
        "/api/licencias/registrar-descarga",
        headers={
            "User-Agent": CHROME_UA,
            "Origin": "https://sof-ia.site",
            "X-Sap-Human-Click": "1",
            "X-Forwarded-For": "5.102.169.102",
        },
        json={"region": "argentina", "so": "windows", "screen": "1920x1080", "webdriver": False},
    )
    assert r_dc.status_code == 200
    assert r_dc.json()["registrada"] is False

    # 3. Acepta clic humano real desde navegador
    payload_humano = {
        "region": "argentina",
        "so": "windows",
        "origen": "landing_modal_directo",
        "tz": "America/Argentina/Buenos_Aires",
        "lang": "es-AR",
        "screen": "1366x768",
        "webdriver": False,
    }
    headers_humanos = {
        "User-Agent": CHROME_UA,
        "Origin": "https://sof-ia.site",
        "X-Sap-Human-Click": "1",
        "X-Forwarded-For": "190.188.36.4",
    }
    r_ok = client.post("/api/licencias/registrar-descarga", headers=headers_humanos, json=payload_humano)
    assert r_ok.status_code == 200
    assert r_ok.json()["registrada"] is True
    assert "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0.zip" in r_ok.json()["download_url"]

    # 4. Deduplica un segundo clic inmediato desde la misma IP/región
    r_dup = client.post("/api/licencias/registrar-descarga", headers=headers_humanos, json=payload_humano)
    assert r_dup.status_code == 200
    assert r_dup.json()["registrada"] is False
    assert r_dup.json()["dedup"] is True

    # 5. Verifica métricas en tiempo real
    metricas = client.get("/api/licencias/metricas?pin=9981").json()
    assert metricas["total_descargas"] == 1
    assert "190.188.36.4 [ARGENTINA_WIN • es-AR • Buenos Aires]" in metricas["descargas_recientes"][0]["ip"]


def test_limpiar_bots_preserves_verified_human_downloads(db):
    _limpiar_tabla_descargas(db)

    # Insertar 2 bots históricos (legacy sin verificación) y 1 humano verificado
    db.add(ActualizadorDownloadLog(ip="104.37.185.36 [ARGENTINA_WIN]", user_agent=CHROME_UA, is_bot=False))
    db.add(ActualizadorDownloadLog(ip="5.102.169.102 [ARGENTINA_WIN]", user_agent=CHROME_UA, is_bot=False))
    db.add(
        ActualizadorDownloadLog(
            ip="190.188.36.4 [ARGENTINA_WIN • es-AR • Buenos Aires]",
            user_agent=CHROME_UA,
            is_bot=False,
        )
    )
    db.commit()

    # PIN inválido bloqueado
    res_unauth = client.post("/api/licencias/limpiar-bots", json={"pin": "0000"})
    assert res_unauth.status_code == 401

    # PIN válido limpia los 2 bots y conserva la 1 descarga humana real
    res_clean = client.post("/api/licencias/limpiar-bots", json={"pin": "9981", "incluir_sin_verificar": True})
    assert res_clean.status_code == 200
    data = res_clean.json()
    assert data["limpiados"] == 2
    assert data["restantes_reales"] == 1

    metricas = client.get("/api/licencias/metricas?pin=9981").json()
    assert metricas["total_descargas"] == 1
