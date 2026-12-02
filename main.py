import logging
from datetime import datetime, timezone
from typing import Optional
from fastapi import FastAPI, Depends, Request
from fastapi.middleware.cors import CORSMiddleware

import os
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from sqlalchemy.orm import Session
from app.database import Base, engine, get_db, run_auto_migrations, verify_database_health
from app.routers.webhook import router as webhook_router
from app.routers.outreach import router as outreach_router
from app.routers.dashboard import router as dashboard_router, verify_admin_credentials
from app.routers.bridge import router as bridge_router
from app.routers.tenants import router as tenants_router
from app.routers.payments import router as payments_router
from app.routers.onboarding import router as onboarding_router
from app.routers.sync import router as sync_router
from app.routers.licencias import router as licencias_router
from app.routers.actualizador_demo import router as actualizador_demo_router
from app.models.actualizador import ActualizadorLead, ActualizadorDownloadLog
from app.config.settings import settings

# Initialize logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("sofia_ai_agency")

# Create database tables automatically
Base.metadata.create_all(bind=engine)
run_auto_migrations(engine)


import asyncio
from contextlib import asynccontextmanager

async def appointment_cron_worker():
    """
    Autonomous 24/7 background worker running on Render.
    Every 30 minutes, it:
    1. Runs scan_and_send_appointment_reminders (handles 24h reminders & waitlist timeouts) from 08:00 to 20:59 hs Argentina.
    2. Runs secretary pre-cutoff shield once between 17:30 and 17:59 hs.
    3. Runs the 18:00 hs cutoff once between 18:00 and 18:35 hs (NEVER late at night at 21:00+).
    4. Runs daily closing report once between 20:00 and 20:30 hs (skipped automatically for empty clinics).
    """
    logger.info("⏰ Appointment cron background worker initialized.")
    # Small initial wait to allow server startup and DB initialization
    await asyncio.sleep(20)

    last_pre_cutoff_day = None
    last_cutoff_day = None
    last_closing_report_day = None

    while True:
        try:
            from app.database import SessionLocal
            from app.services.appointment_service import AppointmentService

            db = SessionLocal()
            try:
                # Evaluated based on Argentina local time (UTC-3)
                from datetime import timedelta
                now_utc = datetime.now(timezone.utc)
                local_dt = now_utc - timedelta(hours=3)
                local_hour = local_dt.hour
                local_minute = local_dt.minute
                local_day_key = local_dt.strftime("%Y-%m-%d")

                # 1. Reminders & waitlist timeout sweeper (08:00 to 20:59 hs Argentina; stops at 21:00 hs)
                if 8 <= local_hour <= 20:
                    results = await AppointmentService.scan_and_send_appointment_reminders(db)
                    if results.get("reminders_48h") or results.get("reminders_24h") or results.get("timeouts_processed"):
                        logger.info(f"⏰ Cron Reminders Dispatched: {results}")

                # 2. Secretary pre-cutoff shield window: 17:30 - 17:59 (once per day)
                if local_hour == 17 and 30 <= local_minute <= 59 and last_pre_cutoff_day != local_day_key:
                    await AppointmentService.broadcast_secretary_pre_cutoff_reports(db)
                    last_pre_cutoff_day = local_day_key

                # 3. Cutoff waitlist cascade window: strictly 18:00 - 18:35 (once per day, never at 21hs+)
                if local_hour == 18 and 0 <= local_minute <= 35 and last_cutoff_day != local_day_key:
                    await AppointmentService.execute_all_cutoff_auto_cancellations(db)
                    last_cutoff_day = local_day_key

                # 4. Daily doctor executive closing report: 20:00 - 20:30 hs (once per day)
                if local_hour == 20 and 0 <= local_minute <= 30 and last_closing_report_day != local_day_key:
                    await AppointmentService.broadcast_daily_doctor_closing_reports(db)
                    last_closing_report_day = local_day_key

            except Exception as e:
                logger.error(f"Error executing appointment cron check: {e}")
            finally:
                db.close()

            # Sleep 30 minutes before next sweep
            await asyncio.sleep(1800)
        except asyncio.CancelledError:
            logger.info("⏰ Appointment cron background worker stopped.")
            break
        except Exception as e:
            logger.error(f"Unexpected error in appointment cron worker loop: {e}")
            await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cron_enabled = os.getenv("ENABLE_CRON_WORKER", "true").lower() in ("true", "1", "yes")
    cron_task = None
    if cron_enabled:
        cron_task = asyncio.create_task(appointment_cron_worker())
        logger.info("🚀 Background appointment cron worker launched.")
    else:
        logger.info("ℹ️ Background appointment cron worker disabled by configuration.")
    try:
        yield
    finally:
        if cron_task:
            cron_task.cancel()
            try:
                await cron_task
            except asyncio.CancelledError:
                pass
            logger.info("🛑 Background appointment cron worker stopped.")


app = FastAPI(
    title="Sofía AI Agency — Autonomous WhatsApp & Multi-Industry Business Platform",
    description="Autonomous multi-industry and B2B WhatsApp platform powered by Google Gemini 1.5 Multimodal, Official Meta WhatsApp Cloud API, and Mercado Pago.",
    version="2.0.0",
    lifespan=lifespan
)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Assets Directory
assets_dir = os.path.join(os.path.dirname(__file__), "assets")
if os.path.exists(assets_dir):
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

# Health endpoint
@app.get("/health")
def health_check():
    db_ok = verify_database_health(engine)
    return {
        "status": "healthy" if db_ok else "degraded",
        "database": "connected" if db_ok else "unreachable",
        "platform": "sofia_ai_agency",
        "version": "1.0.0",
        "meta_configured": bool(settings.META_ACCESS_TOKEN and settings.META_PHONE_NUMBER_ID),
        "meta_phone_id": settings.META_PHONE_NUMBER_ID,
        "meta_token_suffix": settings.META_ACCESS_TOKEN[-6:] if settings.META_ACCESS_TOKEN else None,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

# SOF-IA Agency — Home Matriz
@app.get("/", response_class=FileResponse)
@app.get("/agency", response_class=FileResponse)
def serve_agency_home():
    home_path = os.path.join(os.path.dirname(__file__), "app", "static", "home_agency.html")
    return FileResponse(home_path)

# Sofía AI — Landing Oficial, Propuesta Comercial & Precios
@app.get("/sofia", response_class=FileResponse)
@app.get("/propuesta", response_class=FileResponse)
@app.get("/precios", response_class=FileResponse)
def serve_propuesta():
    propuesta_path = os.path.join(os.path.dirname(__file__), "app", "static", "propuesta_comercial.html")
    return FileResponse(propuesta_path)

# Interactive Style Lab & Entropy Showcase
@app.get("/estilos", response_class=FileResponse)
@app.get("/preview-estilos", response_class=FileResponse)
def serve_preview_estilos():
    preview_path = os.path.join(os.path.dirname(__file__), "app", "static", "preview_estilos.html")
    return FileResponse(preview_path)

# Ficha de Alta de Cliente & Relevamiento Operativo
@app.get("/alta", response_class=FileResponse)
@app.get("/alta-cliente", response_class=FileResponse)
@app.get("/onboarding", response_class=FileResponse)
@app.get("/ficha", response_class=FileResponse)
@app.get("/ficha_alta_cliente.html", response_class=FileResponse)
def serve_alta_cliente():
    alta_path = os.path.join(os.path.dirname(__file__), "app", "static", "ficha_alta_cliente.html")
    return FileResponse(alta_path)

# Cartel Oficial Imprimible & Kit de Acceso QR para la Clínica
@app.get("/acceso/{slug}", response_class=HTMLResponse)
@app.get("/qr/{slug}", response_class=HTMLResponse)
def serve_clinic_access_card(slug: str, db: Session = Depends(get_db)):
    from fastapi import HTTPException
    from app.models.tenant import Tenant
    from app.services.poster_generator import generate_clinic_access_html

    tenant = db.query(Tenant).filter(Tenant.slug == slug.lower().strip()).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Consultorio o comercio no encontrado.")
    html_content = generate_clinic_access_html(tenant)
    return HTMLResponse(content=html_content)

# Executive Technical Architecture & Meeting Cheat Sheet
@app.get("/hoja-de-ruta", response_class=FileResponse)
@app.get("/arquitectura", response_class=FileResponse)
@app.get("/cheat-sheet", response_class=FileResponse)
def serve_hoja_de_ruta():
    doc_path = os.path.join(os.path.dirname(__file__), "docs", "hoja_de_ruta_tecnica.html")
    return FileResponse(doc_path)

# Commercial Multi-Tenant Manual & Pitch PDF for Businesses
@app.get("/manual-rubros", response_class=FileResponse)
@app.get("/guia-comercial", response_class=FileResponse)
def serve_manual_rubros_html():
    doc_path = os.path.join(os.path.dirname(__file__), "docs", "manual_comercial_sofia_rubros.html")
    return FileResponse(doc_path)

@app.get("/manual-rubros-pdf", response_class=FileResponse)
@app.get("/descargar-guia-pdf", response_class=FileResponse)
@app.get("/descargar-guia-activacion-pdf", response_class=FileResponse)
def serve_manual_rubros_pdf():
    pdf_path = os.path.join(os.path.dirname(__file__), "docs", "FLUJO_VENTA_Y_ACTIVACION_REMOTA_SOFIA.pdf")
    if not os.path.exists(pdf_path):
        pdf_path = os.path.join(os.path.dirname(__file__), "docs", "Manual_Comercial_Sofia_Rubros.pdf")
    return FileResponse(pdf_path, media_type="application/pdf", filename="Guia_Inicio_y_Activacion_Sofia.pdf")

# Monetization, Pricing Policy & Meta Cloud Costs
@app.get("/modelo-costos", response_class=FileResponse)
@app.get("/politica-precios", response_class=FileResponse)
def serve_modelo_costos_html():
    doc_path = os.path.join(os.path.dirname(__file__), "docs", "modelo_monetizacion_costos_meta.html")
    return FileResponse(doc_path)

@app.get("/descargar-costos-pdf", response_class=FileResponse)
@app.get("/modelo-costos-pdf", response_class=FileResponse)
def serve_modelo_costos_pdf():
    pdf_path = os.path.join(os.path.dirname(__file__), "docs", "Modelo_Monetizacion_Costos_Meta.pdf")
    return FileResponse(pdf_path, media_type="application/pdf", filename="Modelo_Monetizacion_Costos_Meta.pdf")

# Visual Catalog of Meta Templates (2 Pages A4)
@app.get("/catalogo-plantillas", response_class=FileResponse)
def serve_catalogo_plantillas_html():
    doc_path = os.path.join(os.path.dirname(__file__), "docs", "catalogo_visual_plantillas_meta_sofia.html")
    return FileResponse(doc_path)

@app.get("/descargar-catalogo-pdf", response_class=FileResponse)
@app.get("/catalogo-plantillas-pdf", response_class=FileResponse)
def serve_catalogo_plantillas_pdf():
    pdf_path = os.path.join(os.path.dirname(__file__), "docs", "Catalogo_Visual_Plantillas_Meta_Sofia.pdf")
    return FileResponse(pdf_path, media_type="application/pdf", filename="Catalogo_Visual_Plantillas_Meta_Sofia.pdf")

# Sales Playbook & Objections Manual (2 Pages A4)
@app.get("/manual-ventas", response_class=FileResponse)
def serve_manual_ventas_html():
    doc_path = os.path.join(os.path.dirname(__file__), "docs", "manual_ventas_y_objeciones_sofia.html")
    return FileResponse(doc_path)

@app.get("/descargar-manual-ventas-pdf", response_class=FileResponse)
@app.get("/manual-ventas-pdf", response_class=FileResponse)
def serve_manual_ventas_pdf():
    pdf_path = os.path.join(os.path.dirname(__file__), "docs", "MANUAL_VENTAS_Y_OBJECIONES_SOFIA.pdf")
    return FileResponse(pdf_path, media_type="application/pdf", filename="MANUAL_VENTAS_Y_OBJECIONES_SOFIA.pdf")

# Client-Facing Modo Jefe Guide & Pre-Delivery QA Checklist (2 Pages A4)
@app.get("/modo-jefe", response_class=FileResponse)
def serve_modo_jefe_html():
    doc_path = os.path.join(os.path.dirname(__file__), "docs", "manual_modo_jefe_cliente.html")
    return FileResponse(doc_path)

@app.get("/descargar-modo-jefe-pdf", response_class=FileResponse)
@app.get("/modo-jefe-pdf", response_class=FileResponse)
def serve_modo_jefe_pdf():
    pdf_path = os.path.join(os.path.dirname(__file__), "docs", "MANUAL_MODO_JEFE_CLIENTE.pdf")
    return FileResponse(pdf_path, media_type="application/pdf", filename="MANUAL_MODO_JEFE_CLIENTE.pdf")

# Súper Actualizador de Precios PRO — Landing Oficial & Descarga Directa
@app.get("/generador-movil", response_class=FileResponse)
@app.get("/generador-licencias", response_class=FileResponse)
def serve_generador_movil():
    path = os.path.join(os.path.dirname(__file__), "app", "static", "generador_movil.html")
    return FileResponse(path)

@app.get("/actualizador", response_class=FileResponse)
@app.get("/actualizador-precios", response_class=FileResponse)
@app.get("/precios-pro", response_class=FileResponse)
@app.get("/actualizador-latam", response_class=FileResponse)
@app.get("/actualizador-europa", response_class=FileResponse)
def serve_actualizador_landing():
    landing_path = os.path.join(os.path.dirname(__file__), "app", "static", "actualizador_precios.html")
    return FileResponse(landing_path)

@app.get("/manual", response_class=FileResponse)
@app.get("/manual-actualizador", response_class=FileResponse)
@app.get("/manual-practico", response_class=FileResponse)
def serve_manual_actualizador():
    manual_path = os.path.join(os.path.dirname(__file__), "app", "static", "manual_actualizador.html")
    return FileResponse(manual_path)

def es_bot_crawler(ua: str) -> bool:
    """Detecta crawlers, bots de indexacion, librerias HTTP y scrapers automatizados."""
    if not ua or len(ua.strip()) < 10:
        return True
    ua_l = ua.lower()
    keywords = [
        "bot", "crawl", "spider", "scraper", "scrape", "slurp", "headless",
        "curl", "wget", "python", "aiohttp", "httpx", "urllib", "go-http",
        "java", "ruby", "perl", "postman", "insomnia", "check_http", "censys",
        "shodan", "netcraft", "duleno", "petalbot", "semrush", "ahrefs",
        "bytespider", "yandex", "bingbot", "googlebot", "duckduckbot",
        "baiduspider", "facebookexternalhit", "whatsapp", "telegrambot",
        "uptimerobot", "render", "lighthouse", "archive.org", "screaming"
    ]
    return any(k in ua_l for k in keywords)

@app.get("/descargar-actualizador")
@app.get("/descargar-actualizador-pro")
@app.get("/descargar-actualizador-latam")
@app.get("/descargar-actualizador-europa")
def serve_descargar_actualizador(
    request: Request,
    region: Optional[str] = None,
    so: Optional[str] = None,
    os_type: Optional[str] = None,
    db: Session = Depends(get_db)
):
    # Determinar si solicita versión Linux o Windows (Windows por defecto 98%)
    so_param = (so or os_type or "").lower()
    es_linux = "linux" in so_param or "linux" in request.url.path

    # Determinar edición regional según la URL o parámetro
    path_url = request.url.path
    if "latam" in path_url or region == "latam":
        target_filename = "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LATAM_USD_LINUX.zip" if es_linux else "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LATAM_USD.zip"
        label_region = f"LATAM_USD_{'LINUX' if es_linux else 'WIN'}"
    elif "europa" in path_url or region == "europa":
        target_filename = "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_EUROPA_EUR_LINUX.zip" if es_linux else "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_EUROPA_EUR.zip"
        label_region = f"EUROPA_EUR_{'LINUX' if es_linux else 'WIN'}"
    else:
        target_filename = "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0_LINUX.zip" if es_linux else "PAQUETE_INSTALADOR_CLIENTE_SAP_v2.0.zip"
        label_region = f"ARGENTINA_{'LINUX' if es_linux else 'WIN'}"

    # Registrar telemetría de descarga para Javier (exclusivamente para usuarios reales, filtrando bots)
    ua = str(request.headers.get("user-agent", ""))[:250]
    es_bot = es_bot_crawler(ua)

    if not es_bot:
        try:
            client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown")
            if "," in client_ip:
                client_ip = client_ip.split(",")[0].strip()

            log_descarga = ActualizadorDownloadLog(
                ip=f"{client_ip} [{label_region}]",
                user_agent=ua,
                is_bot=False
            )
            db.add(log_descarga)
            db.commit()
            logger.info(f"📦 Descarga REAL registrada de Súper Actualizador PRO ({label_region}) desde IP: {client_ip}")
        except Exception as e:
            logger.warning(f"No se pudo registrar log de descarga (no bloqueante): {e}")
            db.rollback()
    else:
        logger.info(f"🤖 Bot/Crawler detectado en descarga ({ua[:60]}), ignorado para métricas comerciales.")

    # Redirección oficial de alta velocidad a GitHub Releases CDN (0 MB consumidos en Render, ancho de banda ilimitado)
    from fastapi.responses import RedirectResponse
    github_release_url = f"https://github.com/jcoloma81/sofia_ai_agency/releases/download/v2.0/{target_filename}"
    return RedirectResponse(url=github_release_url, status_code=302)

# Air Control — Redirección oficial a AirControlPro.net
@app.get("/air-control")
@app.get("/aircontrol")
def redirect_air_control():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="https://aircontrolpro.net/", status_code=307)

# Executive Web Dashboard (Restricted Admin Access)
@app.get("/dashboard", response_class=FileResponse, dependencies=[Depends(verify_admin_credentials)])
@app.get("/admin", response_class=FileResponse, dependencies=[Depends(verify_admin_credentials)])
def serve_dashboard():
    dashboard_path = os.path.join(os.path.dirname(__file__), "app", "static", "dashboard.html")
    return FileResponse(dashboard_path)

@app.get("/privacy")
def privacy_policy():
    from fastapi.responses import HTMLResponse
    html = """<!DOCTYPE html><html><head><title>Política de Privacidad - Sofía AI</title><meta charset='utf-8'></head>
    <body style='font-family:sans-serif;max-width:800px;margin:40px auto;line-height:1.6;color:#333;padding:20px;'>
    <h1>Política de Privacidad de Sofía AI Agency</h1>
    <p>Última actualización: Septiembre 2026</p>
    <p>Sofía AI Agency respeta su privacidad y protege los datos personales recopilados exclusivamente para la gestión de consultas comerciales y atención al cliente a través de la API oficial de WhatsApp.</p>
    <p>No compartimos datos personales con terceros ni comercializamos información de usuarios.</p>
    <p>Para consultas o baja de datos, contacte a: colomajavier@gmail.com</p>
    </body></html>"""
    return HTMLResponse(content=html)

@app.get("/terms")
def terms_of_service():
    from fastapi.responses import HTMLResponse
    html = """<!DOCTYPE html><html><head><title>Términos de Servicio - Sofía AI</title><meta charset='utf-8'></head>
    <body style='font-family:sans-serif;max-width:800px;margin:40px auto;line-height:1.6;color:#333;padding:20px;'>
    <h1>Términos de Servicio de Sofía AI Agency</h1>
    <p>Al interactuar con nuestros canales automatizados, usted acepta el uso de inteligencia artificial para la asistencia y coordinación de demostraciones comerciales y pedidos.</p>
    <p>Contacto: colomajavier@gmail.com</p>
    </body></html>"""
    return HTMLResponse(content=html)

# Mount Webhook, Outreach & Dashboard Routers
app.include_router(dashboard_router, tags=["Executive Dashboard"])
app.include_router(webhook_router, tags=["WhatsApp Webhook"])
app.include_router(webhook_router, prefix="/api/v1", tags=["WhatsApp Webhook v1"])
app.include_router(webhook_router, prefix="/api/v1/webhook", tags=["WhatsApp Webhook v1 Extra"])
app.include_router(outreach_router, prefix="/api/v1/outreach", tags=["Outreach v1"])
app.include_router(bridge_router, prefix="/api/v1/bridge", tags=["Sofía Bridge"])
app.include_router(tenants_router)
app.include_router(tenants_router, prefix="/api/v1")
app.include_router(payments_router)
app.include_router(onboarding_router)
app.include_router(onboarding_router, prefix="/api/v1")
app.include_router(sync_router)
app.include_router(licencias_router)
app.include_router(actualizador_demo_router)

# Backward compatibility routes
app.include_router(webhook_router, prefix="/api/v1/prospecting", tags=["Prospecting Compatibility"])
app.include_router(outreach_router, prefix="/api/v1/prospecting", tags=["Prospecting Compatibility"])

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
