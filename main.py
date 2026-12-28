import logging
from datetime import datetime, timezone
from typing import Optional
from fastapi import FastAPI, Depends, Request
from fastapi.middleware.cors import CORSMiddleware

import os
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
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

# Demo Interactiva Auto-Guiada 1-Clic para Centros Médicos (WhatsApp Oficial)
@app.get("/demo-sofia")
@app.get("/demo-salud")
def redirect_demo_sofia():
    from urllib.parse import quote
    wa_phone = "5493435720312"
    prefill = quote("Hola, quiero probar la demo de Centro Médico")
    return RedirectResponse(url=f"https://wa.me/{wa_phone}?text={prefill}", status_code=302)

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

# Propuesta Integral Llave en Mano para Centros Médicos (4 Pages A4)
@app.get("/descargar-dossier-salud", response_class=FileResponse)
@app.get("/dossier-salud", response_class=FileResponse)
@app.get("/dossier-centros-medicos", response_class=FileResponse)
def serve_dossier_centro_medico_pdf():
    pdf_path = os.path.join(os.path.dirname(__file__), "docs", "Propuesta_Integral_Centro_Medico_Sofia.pdf")
    return FileResponse(pdf_path, media_type="application/pdf", filename="Propuesta_Integral_Centro_Medico_Sofia.pdf")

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

from app.routers.licencias import (
    es_bot_crawler,
    resolver_paquete_actualizador,
)

@app.get("/robots.txt")
def serve_robots_txt():
    from fastapi.responses import PlainTextResponse
    contenido = (
        "User-agent: *\n"
        "Disallow: /descargar-actualizador\n"
        "Disallow: /descargar-actualizador-pro\n"
        "Disallow: /descargar-actualizador-latam\n"
        "Disallow: /descargar-actualizador-europa\n"
        "Disallow: /api/\n"
        "Disallow: /generador-movil\n"
        "Disallow: /generador-licencias\n"
    )
    return PlainTextResponse(content=contenido, media_type="text/plain")

@app.get("/descargar-actualizador")
@app.get("/descargar-actualizador-pro")
@app.get("/descargar-actualizador-latam")
@app.get("/descargar-actualizador-europa")
def serve_descargar_actualizador(
    request: Request,
    region: Optional[str] = None,
    so: Optional[str] = None,
    os_type: Optional[str] = None,
    ui: Optional[str] = None,
    db: Session = Depends(get_db)
):
    # Determinar paquete regional y SO (Windows por defecto 98%)
    so_param = (so or os_type or "").lower()
    _, label_region, github_release_url = resolver_paquete_actualizador(
        region=region,
        so=so_param,
        path_url=request.url.path,
    )

    # La telemetría comercial real ahora se registra exclusivamente vía POST /api/licencias/registrar-descarga
    # al detectar un clic humano en el navegador. Los GET directos (crawlers/scanners con UA falsificado,
    # scripts o enlaces sin interacción JS) siguen recibiendo el ZIP pero NO contaminan las métricas.
    if ui == "1":
        logger.info(f"📦 Redirigiendo descarga verificada desde UI ({label_region}) -> GitHub Releases")
    else:
        ua = str(request.headers.get("user-agent", ""))[:100]
        client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown")
        if "," in client_ip:
            client_ip = client_ip.split(",")[0].strip()
        logger.info(
            f"🤖 GET directo sin clic JS verificado ({label_region}, IP={client_ip}, UA={ua[:60]}) — redirigido sin sumar a métricas."
        )

    # Redirección oficial de alta velocidad a GitHub Releases CDN (0 MB consumidos en Render, ancho de banda ilimitado)
    from fastapi.responses import RedirectResponse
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
@app.get("/privacidad")
def privacy_policy():
    from fastapi.responses import HTMLResponse
    html = """<!DOCTYPE html><html lang="es"><head><title>Política de Privacidad - SOF-IA / Sofía AI</title><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
    <body style="font-family:system-ui,-apple-system,sans-serif;max-width:820px;margin:40px auto;line-height:1.65;color:#1e293b;padding:24px;">
    <h1>Política de Privacidad — SOF-IA / Sofía AI Agency</h1>
    <p><strong>Última actualización:</strong> Diciembre 2026</p>
    <h2>1. Identificación del Titular Legal</h2>
    <p>El sitio web <strong>https://sof-ia.site</strong> y la plataforma <strong>SOF-IA / Sofía AI Agency</strong> son operados bajo la titularidad legal de:</p>
    <ul>
      <li><strong>Nombre legal / Razón social:</strong> COLOMA FELIPE JAVIER (Felipe Javier Coloma)</li>
      <li><strong>CUIT:</strong> 20-28647775-6</li>
      <li><strong>Domicilio fiscal y comercial:</strong> Nogoyá 572, Paraná (CP 3100), Entre Ríos, Argentina</li>
      <li><strong>Teléfono / WhatsApp comercial:</strong> +54 9 343 453-6447</li>
      <li><strong>Correo electrónico:</strong> <a href="mailto:colomajavier@gmail.com">colomajavier@gmail.com</a></li>
    </ul>
    <h2>2. Datos Recopilados y Finalidad</h2>
    <p>Respetamos su privacidad y protegemos los datos personales recopilados exclusivamente para la gestión de consultas comerciales, demostraciones interactivas, coordinación de turnos y atención al cliente a través de la API oficial de WhatsApp Cloud de Meta.</p>
    <p>No vendemos, alquilamos ni compartimos datos personales con terceros ajenos a la prestación estricta del servicio solicitado.</p>
    <h2>3. Conservación y Eliminación de Datos</h2>
    <p>Usted puede solicitar el acceso, rectificación o eliminación definitiva de sus datos personales y de su historial de conversaciones en cualquier momento escribiendo a <a href="mailto:colomajavier@gmail.com">colomajavier@gmail.com</a> o vía WhatsApp al <strong>+54 9 343 453-6447</strong>. Las solicitudes se procesan en un plazo máximo de 72 horas hábiles.</p>
    <hr style="margin-top:32px;border:none;border-top:1px solid #e2e8f0;">
    <p style="font-size:13px;color:#64748b;">© 2026 COLOMA FELIPE JAVIER — CUIT 20-28647775-6 · Nogoyá 572, Paraná (3100), Entre Ríos, Argentina · <a href="/">Volver a sof-ia.site</a></p>
    </body></html>"""
    return HTMLResponse(content=html)

@app.get("/terms")
@app.get("/terminos")
def terms_of_service():
    from fastapi.responses import HTMLResponse
    html = """<!DOCTYPE html><html lang="es"><head><title>Términos de Servicio - SOF-IA / Sofía AI</title><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
    <body style="font-family:system-ui,-apple-system,sans-serif;max-width:820px;margin:40px auto;line-height:1.65;color:#1e293b;padding:24px;">
    <h1>Términos de Servicio — SOF-IA / Sofía AI Agency</h1>
    <p><strong>Última actualización:</strong> Diciembre 2026</p>
    <h2>1. Titular del Servicio</h2>
    <p>La plataforma <strong>SOF-IA / Sofía AI Agency</strong> (<strong>https://sof-ia.site</strong>) es provista y operada por <strong>COLOMA FELIPE JAVIER</strong> (CUIT 20-28647775-6), con domicilio en Nogoyá 572, Paraná (CP 3100), Entre Ríos, Argentina.</p>
    <h2>2. Objeto y Uso del Servicio</h2>
    <p>Al interactuar con nuestros canales automatizados sobre WhatsApp Cloud API oficial o utilizar nuestras soluciones de software, usted acepta el uso de inteligencia artificial para la asistencia en consultas comerciales, coordinación de turnos, gestión de pedidos y demostraciones del servicio.</p>
    <h2>3. Contacto Legal y Soporte</h2>
    <p>Para consultas comerciales, soporte técnico o asuntos legales, puede comunicarse a <a href="mailto:colomajavier@gmail.com">colomajavier@gmail.com</a> o al teléfono <strong>+54 9 343 453-6447</strong>.</p>
    <hr style="margin-top:32px;border:none;border-top:1px solid #e2e8f0;">
    <p style="font-size:13px;color:#64748b;">© 2026 COLOMA FELIPE JAVIER — CUIT 20-28647775-6 · Nogoyá 572, Paraná (3100), Entre Ríos, Argentina · <a href="/">Volver a sof-ia.site</a></p>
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
