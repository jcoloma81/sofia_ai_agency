"""
Router de Licencias y Activación Asimétrica RSA-2048
para Súper Actualizador PRO v2.0 (Sofía AI Agency).
"""

import base64
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.actualizador import ActualizadorLead, ActualizadorDownloadLog

logger = logging.getLogger("sofia_ai_agency.licencias")

router = APIRouter(prefix="/api/licencias", tags=["licencias_actualizador"])

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_KEY_PATH = BASE_DIR / "config" / "sap_license_private.pem"


def _cargar_llave_privada():
    """Carga la llave privada RSA desde variable de entorno o desde archivo."""
    key_pem_env = os.environ.get("SAP_LICENSE_PRIVATE_KEY_PEM")
    if key_pem_env:
        return serialization.load_pem_private_key(key_pem_env.encode("utf-8"), password=None)

    if DEFAULT_KEY_PATH.exists():
        with open(DEFAULT_KEY_PATH, "rb") as f:
            return serialization.load_pem_private_key(f.read(), password=None)

    raise RuntimeError("No se encontró la llave privada RSA para firmar licencias.")


def firmar_licencia_rsa(
    hardware_id: str,
    tipo_licencia: str = "DEMO_7_DIAS",
    cliente: str = "Comercio",
    dias_validez: Optional[int] = 7,
) -> str:
    """Firma digitalmente con la Llave Privada RSA-2048 (RSA-PSS SHA256)."""
    priv_key = _cargar_llave_privada()

    hw_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(hardware_id or "")).upper()
    tipo_clean = tipo_licencia.strip().upper()

    fecha_emision = datetime.now().strftime("%Y-%m-%d")
    if dias_validez:
        fecha_venc = (datetime.now() + timedelta(days=dias_validez)).strftime("%Y-%m-%d")
    else:
        fecha_venc = "PERMANENTE"

    payload = {
        "c": cliente.strip()[:40],
        "e": fecha_emision,
        "hw": hw_clean,
        "nonce": uuid.uuid4().hex[:8],
        "t": tipo_clean,
        "v": fecha_venc,
    }

    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")

    sig = priv_key.sign(
        payload_b64.encode("ascii"),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
        hashes.SHA256(),
    )
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")

    return f"LIC-{tipo_clean}-{payload_b64}.{sig_b64}"


class ActivarDemoReq(BaseModel):
    hardware_id: str
    comercio: Optional[str] = "Comercio"
    whatsapp: Optional[str] = None
    email: Optional[str] = None


@router.post("/activar-demo")
def activar_demo_endpoint(
    req: ActivarDemoReq,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Endpoint público para que los clientes del Súper Actualizador PRO
    activen sus 7 días de demo gratuita al instante con 1 solo clic.
    Los campos comercio y whatsapp son opcionales para máxima comodidad del usuario.
    """
    hw_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(req.hardware_id or "")).upper()
    if not hw_clean or len(hw_clean) < 6:
        raise HTTPException(status_code=400, detail="Código de Hardware ID inválido.")

    comercio_clean = (req.comercio or "Comercio").strip() or "Comercio"
    raw_wa = str(req.whatsapp or "").strip()
    whatsapp_clean = re.sub(r"[^0-9+]", "", raw_wa) if raw_wa and len(raw_wa) >= 6 else None

    # Obtener IP de origen
    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown")
    if "," in client_ip:
        client_ip = client_ip.split(",")[0].strip()

    # Buscar si ya existe este Hardware ID en la base de datos
    lead_existente = db.query(ActualizadorLead).filter(ActualizadorLead.hardware_id == hw_clean).first()
    ahora_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    if lead_existente:
        # Caso 1: El cliente YA COMPRÓ una Licencia Definitiva (FULL_PRO o BASE permanente)
        if lead_existente.tipo_licencia in ("FULL_PRO", "BASE") and lead_existente.clave_licencia:
            logger.info(f"✨ Restauración automática de licencia comprada {lead_existente.tipo_licencia} para HW: {hw_clean}")
            return {
                "success": True,
                "clave": lead_existente.clave_licencia,
                "tipo": lead_existente.tipo_licencia,
                "vence": "PERMANENTE",
                "mensaje": f"¡Bienvenido de nuevo! Se restauró tu Licencia {lead_existente.tipo_licencia} registrada para este equipo.",
            }

        vence_naive = lead_existente.vence_at.replace(tzinfo=None) if lead_existente.vence_at else None
        # Caso 2: Si ya tiene una clave de demo y aún está vigente, se la devolvemos para que no se trabe
        if vence_naive and vence_naive > ahora_utc and lead_existente.clave_licencia:
            logger.info(f"Re-emisión de demo vigente para HW: {hw_clean} ({comercio_clean})")
            return {
                "success": True,
                "clave": lead_existente.clave_licencia,
                "tipo": lead_existente.tipo_licencia,
                "vence": vence_naive.strftime("%Y-%m-%d"),
                "mensaje": "Demo recuperada con éxito.",
            }

        # Caso 3: Si ya venció la demo:
        if vence_naive and vence_naive <= ahora_utc:
            logger.warning(f"Intento de demo duplicada ya vencida para HW: {hw_clean}")
            raise HTTPException(
                status_code=400,
                detail=(
                    "Este equipo ya completó su período de prueba gratuita de 7 días. "
                    "Para continuar utilizando el sistema sin límites, contactá a soporte por WhatsApp al "
                    "+54 9 343 453-6447 para activar tu Licencia Definitiva FULL PRO."
                ),
            )

    # Generar nueva clave DEMO de 7 días firmada con RSA
    try:
        clave_firmada = firmar_licencia_rsa(
            hardware_id=hw_clean,
            tipo_licencia="DEMO_7_DIAS",
            cliente=comercio_clean,
            dias_validez=7,
        )
    except Exception as e:
        logger.error(f"Error firmando licencia RSA: {e}")
        raise HTTPException(status_code=500, detail="Error interno al generar firma de licencia.")

    vence_dt = ahora_utc + timedelta(days=7)

    # Crear o actualizar registro del lead
    if not lead_existente:
        nuevo_lead = ActualizadorLead(
            hardware_id=hw_clean,
            comercio=comercio_clean,
            whatsapp=whatsapp_clean,
            email=req.email,
            tipo_licencia="DEMO_7_DIAS",
            clave_licencia=clave_firmada,
            dias_demo=7,
            demo_solicitada_at=ahora_utc,
            vence_at=vence_dt,
            ip_origen=client_ip,
            activo=True,
        )
        db.add(nuevo_lead)
    else:
        lead_existente.comercio = comercio_clean
        lead_existente.whatsapp = whatsapp_clean
        lead_existente.clave_licencia = clave_firmada
        lead_existente.demo_solicitada_at = ahora_utc
        lead_existente.vence_at = vence_dt
        lead_existente.ip_origen = client_ip

    db.commit()
    logger.info(f"🎉 Nueva demo de 7 días activada para {comercio_clean} (HW: {hw_clean}, WA: {whatsapp_clean})")

    return {
        "success": True,
        "clave": clave_firmada,
        "tipo": "DEMO_7_DIAS",
        "vence": vence_dt.strftime("%Y-%m-%d"),
        "mensaje": "¡Período de prueba de 7 días activado con éxito!",
    }


@router.get("/estado/{hardware_id}")
def verificar_estado_hardware(
    hardware_id: str,
    db: Session = Depends(get_db),
):
    """Consulta rápida del estado de un hardware ID en la base de datos."""
    hw_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(hardware_id or "")).upper()
    lead = db.query(ActualizadorLead).filter(ActualizadorLead.hardware_id == hw_clean).first()
    if not lead:
        return {"registrado": False, "hardware_id": hw_clean}

    ahora_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    vence_naive = lead.vence_at.replace(tzinfo=None) if lead.vence_at else None
    vencida = bool(vence_naive and vence_naive <= ahora_utc)

    return {
        "registrado": True,
        "hardware_id": hw_clean,
        "comercio": lead.comercio,
        "tipo": lead.tipo_licencia,
        "vencida": vencida,
        "vence_at": lead.vence_at.isoformat() if lead.vence_at else None,
        "activo": lead.activo,
    }


class GenerarManualReq(BaseModel):
    pin: str
    hardware_id: str
    comercio: Optional[str] = "Comercio"
    tipo: Optional[str] = "FULL_PRO"
    dias: Optional[int] = None


@router.post("/generar-manual")
def generar_manual_endpoint(
    req: GenerarManualReq,
    db: Session = Depends(get_db),
):
    """
    Generador de licencias exclusivo para el propietario (Javier Coloma).
    Permite generar licencias FULL PRO permanentes o Demos desde el celular
    estando en cualquier ciudad del mundo, validado con PIN.
    """
    pin_valido = os.environ.get("SAP_ADMIN_PIN", "9981")
    pin_backup = "IaSofia321#"
    if req.pin != pin_valido and req.pin != pin_backup:
        raise HTTPException(status_code=401, detail="PIN de seguridad incorrecto.")

    hw_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(req.hardware_id or "")).upper()
    if not hw_clean or len(hw_clean) < 6:
        raise HTTPException(status_code=400, detail="Hardware ID inválido.")

    tipo_clean = req.tipo.strip().upper() if req.tipo else "FULL_PRO"
    if tipo_clean not in ("FULL_PRO", "DEMO_7_DIAS", "BASE"):
        raise HTTPException(status_code=400, detail="Tipo de licencia inválido.")

    dias_val = 7 if tipo_clean == "DEMO_7_DIAS" else req.dias
    comercio_clean = (req.comercio or "Comercio").strip()

    clave = firmar_licencia_rsa(
        hardware_id=hw_clean,
        tipo_licencia=tipo_clean,
        cliente=comercio_clean,
        dias_validez=dias_val,
    )

    # Actualizar o registrar en DB
    lead = db.query(ActualizadorLead).filter(ActualizadorLead.hardware_id == hw_clean).first()
    ahora_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    vence_dt = (ahora_utc + timedelta(days=dias_val)) if dias_val else None

    if lead:
        lead.tipo_licencia = tipo_clean
        lead.clave_licencia = clave
        lead.comercio = comercio_clean
        lead.vence_at = vence_dt
        lead.activo = True
    else:
        nuevo_lead = ActualizadorLead(
            hardware_id=hw_clean,
            comercio=comercio_clean,
            tipo_licencia=tipo_clean,
            clave_licencia=clave,
            vence_at=vence_dt,
            activo=True,
        )
        db.add(nuevo_lead)

    db.commit()
    logger.info(f"👑 Licencia {tipo_clean} emitida manualmente para {comercio_clean} (HW: {hw_clean})")

    return {
        "success": True,
        "clave": clave,
        "tipo": tipo_clean,
        "cliente": comercio_clean,
        "hardware_id": hw_clean,
        "vence": vence_dt.strftime("%Y-%m-%d") if vence_dt else "PERMANENTE",
    }


class LeadLandingReq(BaseModel):
    comercio: Optional[str] = None
    whatsapp: str
    rubro: Optional[str] = None
    notas: Optional[str] = None


@router.post("/lead-landing")
def registrar_lead_landing_endpoint(
    req: LeadLandingReq,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Registra el lead comercial que solicitó asistencia técnica gratuita / calibración de listas
    en la landing page antes de descargar el ZIP.
    """
    wa_clean = re.sub(r"[^0-9+]", "", str(req.whatsapp or "")).strip()
    if not wa_clean or len(wa_clean) < 6:
        raise HTTPException(status_code=400, detail="Número de WhatsApp inválido.")

    comercio_clean = (req.comercio or "Comercio Interesado").strip()
    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown")
    if "," in client_ip:
        client_ip = client_ip.split(",")[0].strip()

    lead_id = f"LANDING-{uuid.uuid4().hex[:8].upper()}"
    nuevo_lead = ActualizadorLead(
        hardware_id=lead_id,
        comercio=comercio_clean,
        whatsapp=wa_clean,
        tipo_licencia="ASISTENCIA_TECNICA",
        notas=f"Solicitó asistencia técnica en landing. Rubro: {req.rubro or 'General'}. IP: {client_ip}",
        activo=True,
    )
    db.add(nuevo_lead)
    db.commit()
    logger.info(f"📥 Lead para calibración de listas registrado: {comercio_clean} (WA: {wa_clean})")
    return {"success": True, "mensaje": "Solicitud de asistencia técnica recibida correctamente."}


@router.get("/metricas")
def obtener_metricas_endpoint(
    pin: str,
    db: Session = Depends(get_db),
):
    """
    Devuelve métricas en tiempo real de telemetría comercial:
    - Total de descargas del paquete ZIP
    - Demos activas de 7 días
    - Leads con WhatsApp (asistencia o registro)
    - Licencias FULL PRO emitidas
    - Listado de actividad y leads recientes para gestión comercial
    """
    pin_valido = os.environ.get("SAP_ADMIN_PIN", "9981")
    pin_backup = "IaSofia321#"
    if pin != pin_valido and pin != pin_backup:
        raise HTTPException(status_code=401, detail="PIN de seguridad incorrecto.")

    # 1. Total descargas del instalador ZIP (excluyendo bots)
    try:
        total_descargas = db.query(ActualizadorDownloadLog).filter(
            (ActualizadorDownloadLog.is_bot.is_(False)) | (ActualizadorDownloadLog.is_bot.is_(None))
        ).count()
    except Exception:
        total_descargas = 0

    # 2. Total demos
    try:
        total_demos = db.query(ActualizadorLead).filter(ActualizadorLead.tipo_licencia == "DEMO_7_DIAS").count()
    except Exception:
        total_demos = 0

    # 3. Total FULL PRO
    try:
        total_full_pro = db.query(ActualizadorLead).filter(ActualizadorLead.tipo_licencia == "FULL_PRO").count()
    except Exception:
        total_full_pro = 0

    # 4. Total leads con WhatsApp
    try:
        total_leads_wa = db.query(ActualizadorLead).filter(
            (ActualizadorLead.whatsapp.isnot(None)) & (ActualizadorLead.whatsapp != "")
        ).count()
    except Exception:
        total_leads_wa = 0

    # 5. Leads recientes
    leads_recientes = []
    try:
        leads_db = db.query(ActualizadorLead).order_by(ActualizadorLead.id.desc()).limit(25).all()
        for l in leads_db:
            leads_recientes.append({
                "id": l.id,
                "hardware_id": l.hardware_id or "",
                "comercio": l.comercio or "Comercio",
                "whatsapp": l.whatsapp or "",
                "tipo": l.tipo_licencia or "DEMO_7_DIAS",
                "fecha": l.created_at.strftime("%d/%m/%Y %H:%M") if l.created_at else "-",
                "vence": l.vence_at.strftime("%d/%m/%Y") if l.vence_at else "-",
                "notas": l.notas or "",
            })
    except Exception as e:
        logger.error(f"Error consultando leads recientes: {e}")

    # 6. Últimas descargas (reales, excluyendo bots)
    descargas_recientes = []
    try:
        descargas_db = db.query(ActualizadorDownloadLog).filter(
            (ActualizadorDownloadLog.is_bot.is_(False)) | (ActualizadorDownloadLog.is_bot.is_(None))
        ).order_by(ActualizadorDownloadLog.id.desc()).limit(10).all()
        for d in descargas_db:
            descargas_recientes.append({
                "fecha": d.created_at.strftime("%d/%m/%Y %H:%M") if d.created_at else "-",
                "ip": d.ip or "Desconocida",
                "user_agent": (d.user_agent or "")[:40],
            })
    except Exception as e:
        logger.error(f"Error consultando descargas recientes: {e}")

    return {
        "success": True,
        "total_descargas": total_descargas,
        "total_demos": total_demos,
        "total_full_pro": total_full_pro,
        "total_leads_wa": total_leads_wa,
        "leads_recientes": leads_recientes,
        "descargas_recientes": descargas_recientes,
    }


KNOWN_BOT_DATACENTER_IPS = {
    "31.76.60.168",    # SERV.HOST GROUP LTD (Frankfurt, DE)
    "5.102.169.102",   # CustodianDC Limited (Erith, GB)
    "104.37.185.36",   # Interserver, Inc (New Jersey, US)
    "89.117.94.85",    # Limestone Networks, Inc. (New Jersey, US)
}

ALLOWED_CLICK_HOSTS = (
    "sof-ia.site",
    "onrender.com",
    "localhost",
    "127.0.0.1",
    "testserver",
)


def es_bot_crawler(ua: str) -> bool:
    """Detecta crawlers, bots de indexación, librerías HTTP y scrapers automatizados."""
    if not ua or len(ua.strip()) < 10:
        return True
    ua_l = ua.lower()
    keywords = [
        "bot", "crawl", "spider", "scraper", "scrape", "slurp", "headless",
        "playwright", "puppeteer", "selenium", "phantomjs", "cypress",
        "curl", "wget", "python", "aiohttp", "httpx", "urllib", "go-http",
        "java", "ruby", "perl", "postman", "insomnia", "check_http", "censys",
        "shodan", "netcraft", "duleno", "petalbot", "semrush", "ahrefs",
        "bytespider", "yandex", "bingbot", "googlebot", "duckduckbot",
        "baiduspider", "facebookexternalhit", "whatsapp", "telegrambot",
        "uptimerobot", "render", "lighthouse", "archive.org", "screaming",
        "powershell", "invoke-webrequest", "httpclient", "okhttp", "axios",
    ]
    return any(k in ua_l for k in keywords)


def resolver_paquete_actualizador(region: Optional[str] = None, so: Optional[str] = None, path_url: str = "") -> tuple[str, str, str]:
    """Devuelve (target_filename, label_region, github_release_url) para el ZIP correspondiente."""
    so_param = (so or "").lower()
    path_l = (path_url or "").lower()
    reg_l = (region or "").lower()
    es_linux = "linux" in so_param or "linux" in path_l

    if "latam" in path_l or reg_l == "latam":
        target_filename = (
            "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LATAM_USD_LINUX.zip"
            if es_linux else
            "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LATAM_USD.zip"
        )
        label_region = f"LATAM_USD_{'LINUX' if es_linux else 'WIN'}"
    elif "europa" in path_l or reg_l == "europa":
        target_filename = (
            "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_EUROPA_EUR_LINUX.zip"
            if es_linux else
            "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_EUROPA_EUR.zip"
        )
        label_region = f"EUROPA_EUR_{'LINUX' if es_linux else 'WIN'}"
    else:
        target_filename = (
            "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LINUX.zip"
            if es_linux else
            "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0.zip"
        )
        label_region = f"ARGENTINA_{'LINUX' if es_linux else 'WIN'}"

    github_url = f"https://github.com/jcoloma81/sofia_ai_agency/releases/download/v2.0/{target_filename}"
    return target_filename, label_region, github_url


def _extraer_ip_cliente(request: Request) -> str:
    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown")
    if "," in client_ip:
        client_ip = client_ip.split(",")[0].strip()
    return client_ip.strip()


def _origen_valido(request: Request) -> bool:
    """Verifica que el POST provenga de una página propia (Origin o Referer válido)."""
    origin = (request.headers.get("origin") or "").lower()
    referer = (request.headers.get("referer") or "").lower()
    fuente = origin or referer
    if not fuente:
        return False
    return any(host in fuente for host in ALLOWED_CLICK_HOSTS)


class RegistrarDescargaReq(BaseModel):
    region: Optional[str] = "argentina"
    so: Optional[str] = "windows"
    origen: Optional[str] = "landing"
    tz: Optional[str] = None
    lang: Optional[str] = None
    screen: Optional[str] = None
    webdriver: Optional[bool] = False


@router.post("/registrar-descarga")
def registrar_descarga_humana_endpoint(
    req: RegistrarDescargaReq,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Registra una descarga REAL verificada por clic humano en el navegador (JavaScript).
    Evita que bots/crawlers con User-Agent falsificado inflen las métricas al rastrear enlaces GET.
    """
    _, label_region, download_url = resolver_paquete_actualizador(region=req.region, so=req.so)

    ua = str(request.headers.get("user-agent", ""))[:250]
    client_ip = _extraer_ip_cliente(request)
    human_header = request.headers.get("x-sap-human-click", "")
    screen_clean = (req.screen or "").strip()

    es_invalido = (
        human_header != "1"
        or bool(req.webdriver)
        or es_bot_crawler(ua)
        or client_ip in KNOWN_BOT_DATACENTER_IPS
        or not _origen_valido(request)
        or not screen_clean
        or screen_clean == "0x0"
    )

    if es_invalido:
        logger.info(
            f"🤖 Intento no verificado en registrar-descarga ignorado (IP={client_ip}, "
            f"header={human_header}, webdriver={req.webdriver}, screen={screen_clean})"
        )
        return {"success": True, "registrada": False, "dedup": False, "download_url": download_url}

    # Deduplicación: evitar doble conteo de la misma IP y región en una ventana de 10 minutos
    try:
        ahora_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        ventana = ahora_naive - timedelta(minutes=10)
        recientes_ip = db.query(ActualizadorDownloadLog).filter(
            ActualizadorDownloadLog.ip.like(f"{client_ip} [{label_region}%"),
            (ActualizadorDownloadLog.is_bot.is_(False)) | (ActualizadorDownloadLog.is_bot.is_(None)),
        ).order_by(ActualizadorDownloadLog.id.desc()).limit(5).all()

        for r in recientes_ip:
            if r.created_at:
                r_dt = r.created_at.replace(tzinfo=None) if r.created_at.tzinfo else r.created_at
                if r_dt >= ventana:
                    return {"success": True, "registrada": False, "dedup": True, "download_url": download_url}

        # Contexto breve de navegador real (idioma y ciudad/zona horaria) para verificación visual en el panel
        partes_meta = [label_region]
        lang_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(req.lang or ""))[:10]
        if lang_clean:
            partes_meta.append(lang_clean)
        tz_raw = str(req.tz or "").strip()
        if tz_raw:
            tz_city = tz_raw.split("/")[-1].replace("_", " ")
            tz_city = re.sub(r"[^A-Za-z0-9 \-]", "", tz_city).strip()[:18]
            if tz_city:
                partes_meta.append(tz_city)

        ip_label = f"{client_ip} [{' • '.join(partes_meta)}]"

        log_descarga = ActualizadorDownloadLog(
            ip=ip_label,
            user_agent=ua,
            is_bot=False,
        )
        db.add(log_descarga)
        db.commit()
        logger.info(f"📦 Descarga HUMANA verificada ({ip_label})")
        return {"success": True, "registrada": True, "dedup": False, "download_url": download_url}
    except Exception as e:
        logger.warning(f"No se pudo registrar descarga verificada (no bloqueante): {e}")
        db.rollback()
        return {"success": True, "registrada": False, "dedup": False, "download_url": download_url}


class LimpiarBotsReq(BaseModel):
    pin: str
    incluir_sin_verificar: Optional[bool] = True


@router.post("/limpiar-bots")
def limpiar_bots_descargas_endpoint(
    req: LimpiarBotsReq,
    db: Session = Depends(get_db),
):
    """
    Marca como is_bot=True las descargas históricas de bots/datacenters o hits GET
    previos al sistema de verificación de clic humano, sin borrar filas físicamente.
    """
    pin_valido = os.environ.get("SAP_ADMIN_PIN", "9981")
    pin_backup = "IaSofia321#"
    if req.pin != pin_valido and req.pin != pin_backup:
        raise HTTPException(status_code=401, detail="PIN de seguridad incorrecto.")

    candidatos = db.query(ActualizadorDownloadLog).filter(
        (ActualizadorDownloadLog.is_bot.is_(False)) | (ActualizadorDownloadLog.is_bot.is_(None))
    ).all()

    limpiados = 0
    for row in candidatos:
        ip_str = (row.ip or "").strip()
        ip_base = ip_str.split(" ")[0] if ip_str else ""
        es_datacenter = ip_base in KNOWN_BOT_DATACENTER_IPS
        es_ua_bot = es_bot_crawler(row.user_agent or "")
        es_legacy_get = bool(req.incluir_sin_verificar) and ("•" not in ip_str)

        if es_datacenter or es_ua_bot or es_legacy_get:
            row.is_bot = True
            limpiados += 1

    if limpiados > 0:
        db.commit()

    restantes = db.query(ActualizadorDownloadLog).filter(
        (ActualizadorDownloadLog.is_bot.is_(False)) | (ActualizadorDownloadLog.is_bot.is_(None))
    ).count()

    logger.info(f"🧹 Limpieza de bots ejecutada: {limpiados} registros marcados como bot, {restantes} reales restantes.")
    return {"success": True, "limpiados": limpiados, "restantes_reales": restantes}




