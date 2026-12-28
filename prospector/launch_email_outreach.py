"""
Lanzador de prospección B2B por Email Corporativo (Súper Actualizador PRO y Sofía Clínicas).
Envía correos con autenticación SPF/DKIM desde javier@sof-ia.site vía Brevo SMTP,
con Reply-To directo configurado en .env, y auto-routing Gmail Directo para casillas @gmail.com.
"""
import os
import sys
import time
import argparse
import asyncio
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone
from typing import Optional, List

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import SessionLocal
from app.models.prospect import Prospect
from app.config.settings import settings

def build_email_content(merchant_name: str, contact_name: Optional[str] = None) -> tuple[str, str, str]:
    """Generates ultra-clean 1-on-1 conversational B2B email to land in Gmail Primary inbox."""
    saludo_nombre = f" {contact_name.strip()}" if contact_name and contact_name.strip() else ""
    comercio_ref = f"a {merchant_name.strip()}" if merchant_name and merchant_name.strip() else "tu comercio"
    nombre_comercio = merchant_name.strip() if merchant_name else "tu comercio"

    subject = f"Consulta rápida sobre listas de proveedores ({nombre_comercio})"

    plain_text = f"""Hola{saludo_nombre}, ¿cómo estás?

Te escribo porque encontré {comercio_ref} en Google Maps y quería hacerte una consulta rápida: ¿cómo se están manejando hoy cuando los distribuidores o mayoristas les mandan listas en Excel o PDF con aumentos de precios?

Desarrollamos un software privado que corre directo en tu computadora (Windows o Linux), sin abonos mensuales (Súper Actualizador PRO), pensado para comercios y distribuidoras: subís la lista tal cual te la manda el mayorista y en minutos actualizás tus precios con descuentos escalonados, IVA y tus márgenes de ganancia. Además, compara varios proveedores a la vez para detectar quién tiene cada artículo más barato y te arma los pedidos de compra en Excel ya separados para cada proveedor (esto es lo más potente del Actualizador PRO). Te ahorra horas de trabajo manual y plata en cada compra.

Podés descargar la Demo Libre y probarlo hoy mismo en tu computadora con tus propias listas reales (sin tarjeta ni registro) para conocer sus 3 herramientas (Actualizador Masivo, Comparador de Proveedores y Radar de Precios):
https://sof-ia.site/actualizador

También podés entrar a nuestra página de Instagram para ver las demos:
https://www.instagram.com/sof_ia.tech/

O si preferís, podés hablar directamente conmigo como asesor técnico respondiendo a este mensaje o por WhatsApp al +54 9 343 453-6447.

Estamos más que convencidos de que es una solución muy útil para hacerte ahorrar tiempo y dinero.

Un saludo cordial,
Javier Coloma
Asesor Técnico • Sofía Tech
WhatsApp: +54 9 343 453-6447 (Paraná, Entre Ríos, Argentina)
Web: https://sof-ia.site/actualizador
"""

    html_text = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
</head>
<body style="font-family: Arial, Helvetica, sans-serif; font-size: 15px; color: #1f2937; line-height: 1.6; margin: 0; padding: 10px 0;">
  <p>Hola<strong>{saludo_nombre}</strong>, ¿cómo estás?</p>
  
  <p>Te escribo porque encontré <strong>{comercio_ref}</strong> en Google Maps y quería hacerte una consulta rápida: ¿cómo se están manejando hoy cuando los distribuidores o mayoristas les mandan listas en Excel o PDF con aumentos de precios?</p>

  <p>Desarrollamos un software privado que corre directo en tu computadora (Windows o Linux), sin abonos mensuales (<strong>Súper Actualizador PRO</strong>), pensado para comercios y distribuidoras: subís la lista tal cual te la manda el mayorista y en minutos actualizás tus precios con descuentos escalonados, IVA y tus márgenes de ganancia. Además, compara varios proveedores a la vez para detectar quién tiene cada artículo más barato y te arma los pedidos de compra en Excel ya separados para cada proveedor (esto es lo más potente del Actualizador PRO). Te ahorra horas de trabajo manual y plata en cada compra.</p>

  <p>Podés descargar la <strong>Demo Libre</strong> y probarlo hoy mismo en tu computadora con tus propias listas reales (sin tarjeta ni registro) para conocer sus 3 herramientas (Actualizador Masivo, Comparador de Proveedores y Radar de Precios):<br>
  <a href="https://sof-ia.site/actualizador" style="color: #0f766e;">https://sof-ia.site/actualizador</a></p>

  <p>También podés entrar a nuestra página de Instagram para ver las demos:<br>
  <a href="https://www.instagram.com/sof_ia.tech/" style="color: #0f766e;">https://www.instagram.com/sof_ia.tech/</a></p>

  <p>O si preferís, podés hablar directamente conmigo como asesor técnico respondiendo a este mensaje o por WhatsApp al +54 9 343 453-6447.</p>

  <p>Estamos más que convencidos de que es una solución muy útil para hacerte ahorrar tiempo y dinero.</p>

  <p style="margin-top: 25px; margin-bottom: 5px;">Un saludo cordial,</p>
  <p style="margin-top: 0; line-height: 1.4;">
    <strong>Javier Coloma</strong><br>
    <span style="color: #0f766e; font-size: 14px;">Asesor Técnico • Sofía Tech</span><br>
    <span style="font-size: 13px; color: #4b5563;">
      WhatsApp: <a href="https://wa.me/5493434536447" style="color: #111827; text-decoration: none;">+54 9 343 453-6447</a> (Paraná, Entre Ríos, Argentina)<br>
      Web: <a href="https://sof-ia.site/actualizador" style="color: #0f766e; text-decoration: none;">sof-ia.site/actualizador</a>
    </span>
  </p>
</body>
</html>"""

    return subject, plain_text, html_text


def build_clinicas_email_content(
    clinic_name: str,
    city: Optional[str] = None,
    contact_name: Optional[str] = None
) -> tuple[str, str, str]:
    """Generates clean 1-on-1 B2B email for medical centers (Sofía WhatsApp + optional landline AI)."""
    saludo_nombre = f" {contact_name.strip()}" if contact_name and contact_name.strip() else ""
    nombre_centro = clinic_name.strip() if clinic_name and clinic_name.strip() else "su centro médico"
    centro_ref = f"a {nombre_centro}" if clinic_name and clinic_name.strip() else "su centro médico"
    ubicacion_ref = f"en {city.strip()}" if city and city.strip() else "en la zona"

    subject = f"Consulta rápida sobre turnos y recepción ({nombre_centro})"

    plain_text = f"""Hola{saludo_nombre}, ¿cómo están?

Encontré {centro_ref} buscando centros médicos {ubicacion_ref} y quería hacerles una consulta breve: ¿cómo se están organizando hoy cuando se satura la recepción entre mensajes de WhatsApp, llamados al teléfono fijo y pacientes que faltan sin avisar?

Somos de Paraná y desarrollamos SOF-IA, un sistema de atención con Inteligencia Artificial pensado específicamente para consultorios y centros médicos que trabaja como apoyo de sus secretarias las 24 horas:

• WhatsApp Oficial 24/7 (API de Meta): responde con trato natural consultas frecuentes (obras sociales, horarios, estudios), agenda turnos y envía recordatorios automáticos 48h y 24h antes para bajar el ausentismo. Si un paciente cancela, ofrece el hueco libre a la lista de espera.
• Atención del teléfono fijo (opcional): para pacientes mayores que prefieren llamar, atiende sobre su mismo número fijo sin dar ocupado y le deja el pedido transcrito y ordenado a recepción para devolver el llamado sin perder a nadie.
• Orden en sala de espera (opcional): recepción ágil por DNI en tablet de mostrador, llamador para el médico desde el celular y pantalla en el televisor existente.

Pueden comenzar solo con WhatsApp (sin instalar equipos ni cambiar la planilla que ya usa secretaría) o sumar los módulos que necesiten. Pueden probar la demo interactiva en 1 minuto directo desde el celular acá:
https://sof-ia.site/demo-sofia

Si quieren ver el dossier completo o coordinar una charla breve de 10 minutos acá en Paraná para ver cómo se adaptaría a su centro, me responden este correo o me escriben por WhatsApp al +54 9 343 453-6447.

Un saludo cordial,
Javier Coloma
SOF-IA • Soluciones para Centros Médicos
WhatsApp: +54 9 343 453-6447 (Paraná, Entre Ríos)
Web: https://sof-ia.site/sofia
"""

    html_text = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
</head>
<body style="font-family: Arial, Helvetica, sans-serif; font-size: 15px; color: #1f2937; line-height: 1.6; margin: 0; padding: 10px 0;">
  <p>Hola<strong>{saludo_nombre}</strong>, ¿cómo están?</p>

  <p>Encontré <strong>{centro_ref}</strong> buscando centros médicos {ubicacion_ref} y quería hacerles una consulta breve: ¿cómo se están organizando hoy cuando se satura la recepción entre mensajes de WhatsApp, llamados al teléfono fijo y pacientes que faltan sin avisar?</p>

  <p>Somos de Paraná y desarrollamos <strong>SOF-IA</strong>, un sistema de atención con Inteligencia Artificial pensado específicamente para consultorios y centros médicos que trabaja como apoyo de sus secretarias las 24 horas:</p>

  <ul style="padding-left: 20px; margin: 12px 0;">
    <li style="margin-bottom: 8px;"><strong>WhatsApp Oficial 24/7 (API de Meta):</strong> responde con trato natural consultas frecuentes (obras sociales, horarios, estudios), agenda turnos y envía recordatorios automáticos 48h y 24h antes para bajar el ausentismo. Si un paciente cancela, ofrece el hueco libre a la lista de espera.</li>
    <li style="margin-bottom: 8px;"><strong>Atención del teléfono fijo (opcional):</strong> para pacientes mayores que prefieren llamar, atiende sobre su mismo número fijo sin dar ocupado y le deja el pedido transcrito y ordenado a recepción para devolver el llamado sin perder a nadie.</li>
    <li style="margin-bottom: 8px;"><strong>Orden en sala de espera (opcional):</strong> recepción ágil por DNI en tablet de mostrador, llamador para el médico desde el celular y pantalla en el televisor existente.</li>
  </ul>

  <p>Pueden comenzar solo con WhatsApp (sin instalar equipos ni cambiar la planilla que ya usa secretaría) o sumar los módulos que necesiten. Pueden probar la <strong>demo interactiva en 1 minuto</strong> directo desde el celular acá:<br>
  <a href="https://sof-ia.site/demo-sofia" style="color: #0f766e;">https://sof-ia.site/demo-sofia</a></p>

  <p>Si quieren ver el dossier completo o coordinar una charla breve de 10 minutos acá en Paraná para ver cómo se adaptaría a su centro, me responden este correo o me escriben por WhatsApp al <a href="https://wa.me/5493434536447" style="color: #0f766e; text-decoration: none;">+54 9 343 453-6447</a>.</p>

  <p style="margin-top: 25px; margin-bottom: 5px;">Un saludo cordial,</p>
  <p style="margin-top: 0; line-height: 1.4;">
    <strong>Javier Coloma</strong><br>
    <span style="color: #0f766e; font-size: 14px;">SOF-IA • Soluciones para Centros Médicos</span><br>
    <span style="font-size: 13px; color: #4b5563;">
      WhatsApp: <a href="https://wa.me/5493434536447" style="color: #111827; text-decoration: none;">+54 9 343 453-6447</a> (Paraná, Entre Ríos)<br>
      Web: <a href="https://sof-ia.site/sofia" style="color: #0f766e; text-decoration: none;">sof-ia.site/sofia</a>
    </span>
  </p>
</body>
</html>"""

    return subject, plain_text, html_text


def send_email_via_brevo(to_email: str, subject: str, plain_text: str, html_text: Optional[str] = None) -> bool:
    """Sends an email through Brevo SMTP using authenticated domain javier@sof-ia.site."""
    smtp_server = settings.BREVO_SMTP_SERVER
    smtp_port = settings.BREVO_SMTP_PORT
    smtp_user = settings.BREVO_SMTP_USER
    smtp_pass = settings.BREVO_SMTP_PASSWORD
    from_email = settings.BREVO_MAIL_FROM or "javier@sof-ia.site"
    reply_to = settings.BREVO_MAIL_REPLY_TO or "javiercolma82@gmail.com"

    if not smtp_user or not smtp_pass:
        print("❌ Error: Credenciales de Brevo SMTP no configuradas en settings/.env")
        return False

    if html_text:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"Javier Coloma | Sofía Tech <{from_email}>"
        msg["To"] = to_email
        msg["Reply-To"] = reply_to
        msg.attach(MIMEText(plain_text, "plain", "utf-8"))
        msg.attach(MIMEText(html_text, "html", "utf-8"))
    else:
        msg = MIMEText(plain_text, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = f"Javier Coloma <{from_email}>"
        msg["To"] = to_email
        msg["Reply-To"] = reply_to

    try:
        with smtplib.SMTP(smtp_server, smtp_port, timeout=20) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
            return True
    except Exception as e:
        print(f"   ❌ Error enviando email vía Brevo a {to_email}: {e}")
        return False


def send_email_via_gmail(to_email: str, subject: str, plain_text: str) -> bool:
    """Sends an email through native Google SMTP (100% Primary Inbox for @gmail.com recipients)."""
    gmail_user = settings.MAIL_USERNAME
    gmail_pass = settings.MAIL_PASSWORD

    if not gmail_user or not gmail_pass:
        print("❌ Error: Credenciales de Gmail SMTP no configuradas en settings/.env")
        return False

    msg = MIMEText(plain_text, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = f"Javier Coloma <{gmail_user}>"
    msg["To"] = to_email
    msg["Reply-To"] = gmail_user

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
            server.starttls()
            server.login(gmail_user, gmail_pass)
            server.send_message(msg)
            return True
    except Exception as e:
        print(f"   ❌ Error enviando email vía Gmail SMTP a {to_email}: {e}")
        return False


def send_email_smart(to_email: str, subject: str, plain_text: str, html_text: Optional[str] = None, engine: str = "gmail") -> bool:
    """Smart routing: Defaults to Gmail Directo (Primary inbox). Optional 'auto' or 'brevo' overrides."""
    is_gmail_recipient = "@gmail.com" in to_email.lower()

    if engine == "gmail" or (engine == "auto" and is_gmail_recipient):
        print("      [Motor: Gmail Directo (Bandeja Principal)]")
        return send_email_via_gmail(to_email, subject, plain_text)
    else:
        print("      [Motor: Brevo Corporativo javier@sof-ia.site (SPF/DKIM)]")
        return send_email_via_brevo(to_email, subject, plain_text, html_text)


def run_email_campaign(
    limit: int = 15,
    dry_run: bool = False,
    delay_seconds: int = 15,
    test_to: Optional[str] = None,
    engine: str = "gmail",
    plain_only: bool = False,
    campaign: str = "actualizador_pro"
):
    """Executes the cold B2B email outreach campaign."""
    is_clinicas = (campaign == "sofia_clinicas")
    campaign_label = "Sofía AI — Centros Médicos" if is_clinicas else "Súper Actualizador PRO"

    if test_to:
        print("=" * 75)
        print(f"🧪 MODO TEST ({campaign_label}): Enviando correo de prueba individual")
        print(f"📧 Destinatario: {test_to} | Motor: {engine} | Solo texto: {plain_only}")
        print("=" * 75)
        if is_clinicas:
            subj, plain, html = build_clinicas_email_content(
                clinic_name="Centro Médico Demo",
                city="Paraná",
                contact_name="Javier"
            )
        else:
            subj, plain, html = build_email_content(merchant_name="Ferretería Demo", contact_name="Javier")
        html_payload = None if plain_only else html
        if dry_run:
            print(f"[DRY-RUN] Se enviaría correo con asunto: '{subj}'")
            print("-" * 75)
            print(plain)
            return
        success = send_email_smart(test_to, subj, plain, html_payload, engine=engine)
        if success:
            print(f"✅ Correo de prueba enviado exitosamente a {test_to}")
        else:
            print(f"❌ Falló el envío de prueba a {test_to}")
        return

    db = SessionLocal()
    try:
        leads = db.query(Prospect).filter(
            Prospect.campaign == campaign,
            Prospect.status == "pending",
            Prospect.email != None,
            Prospect.email != ""
        ).order_by(Prospect.id.asc()).limit(limit).all()

        if not leads:
            print(f"ℹ️ No hay prospectos pendientes con email en la campaña '{campaign}'.")
            return

        entity_plural = "centros médicos" if is_clinicas else "comercios"
        engine_desc = "GMAIL DIRECTO (100% Bandeja Principal)" if engine == "gmail" else f"{engine.upper()}"
        print("=" * 75)
        print(f"🚀 DESPACHADOR OFICIAL DE EMAIL B2B ({campaign_label})")
        print(f"🎯 Total a procesar: {len(leads)} {entity_plural} con email (estado: pending)")
        print(f"📧 Motor de envío: {engine_desc}")
        print(f"⏱️ Intervalo entre envíos: {delay_seconds}s | Modo Dry-Run: {dry_run}")
        print("=" * 75)

        sent_count = 0
        error_count = 0

        for idx, lead in enumerate(leads, 1):
            target_email = lead.email.strip()
            print(f"\n[{idx}/{len(leads)}] {lead.name} ({lead.city or 'S/D'}) | Email: {target_email}")

            if is_clinicas:
                subj, plain, html = build_clinicas_email_content(
                    clinic_name=lead.name,
                    city=lead.city,
                    contact_name=lead.contact_name
                )
            else:
                subj, plain, html = build_email_content(merchant_name=lead.name, contact_name=lead.contact_name)
            html_payload = None if plain_only else html

            if dry_run:
                print(f"   [DRY-RUN] Se enviaría correo a {target_email} con asunto: '{subj}'")
                sent_count += 1
                continue

            success = send_email_smart(target_email, subj, plain, html_payload, engine=engine)
            if success:
                lead.status = "email_contacted"
                lead.updated_at = datetime.now(timezone.utc)
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                note_entry = f"Email enviado ({now_str})"
                lead.notes = f"{lead.notes} | {note_entry}" if lead.notes else note_entry
                db.commit()
                print(f"   ✅ Email enviado con éxito a {target_email}. Estado actualizado a 'email_contacted'.")
                sent_count += 1
            else:
                error_count += 1

            if idx < len(leads) and not dry_run:
                print(f"   ⏳ Esperando {delay_seconds}s para cuidar reputación de dominio...")
                time.sleep(delay_seconds)

        print("\n" + "=" * 75)
        print(f"🏁 Campaña de Email ({campaign}) finalizada: {sent_count} enviados | {error_count} errores")
        print("=" * 75)

        if not dry_run and sent_count > 0:
            try:
                from prospector.export_leads_excel import export_leads_to_excel
                export_leads_to_excel(campaign=campaign)
            except Exception as e:
                print(f"⚠️ Error actualizando Excel: {e}")

    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Lanzador de prospección B2B por Email (Actualizador Pro / Sofía Clínicas)")
    parser.add_argument("--campaign", type=str, default="actualizador_pro", choices=["actualizador_pro", "sofia_clinicas"], help="Campaña a despachar (default: actualizador_pro)")
    parser.add_argument("--limit", type=int, default=15, help="Cantidad de prospectos con email a enviar (default: 15)")
    parser.add_argument("--dry-run", action="store_true", help="Simula el envío sin disparar correos reales")
    parser.add_argument("--delay", type=int, default=15, help="Segundos entre envíos (default: 15)")
    parser.add_argument("--test-to", type=str, default=None, help="Envía un correo de prueba a esta casilla específica")
    parser.add_argument("--engine", type=str, default="gmail", choices=["gmail", "auto", "brevo"], help="Motor de envío (default: gmail — bandeja Principal)")
    parser.add_argument("--plain-only", action="store_true", help="Envía solo texto plano sin HTML para maximizar entrada a Principal")

    args = parser.parse_args()
    run_email_campaign(
        limit=args.limit,
        dry_run=args.dry_run,
        delay_seconds=args.delay,
        test_to=args.test_to,
        engine=args.engine,
        plain_only=args.plain_only,
        campaign=args.campaign
    )
