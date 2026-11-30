"""
Lanzador de prospección B2B oficial para Actualizador Pro (Meta Cloud API).
Despacha la plantilla aprobada a los comercios cosechados con pausas seguras.
"""
import os
import sys
import time
import argparse
import asyncio
from datetime import datetime, timezone

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import SessionLocal
from app.models.prospect import Prospect
from app.services import whatsapp
from app.config.settings import settings

import requests

def get_best_available_template() -> str:
    """Checks Meta API for the highest version approved template for Actualizador Pro."""
    try:
        headers = {"Authorization": f"Bearer {settings.META_ACCESS_TOKEN}"}
        url = f"https://graph.facebook.com/v21.0/{settings.META_WABA_ID}/message_templates"
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            templates = res.json().get("data", [])
            status_map = {t.get("name"): t.get("status") for t in templates}
            for candidate in ["actualizador_comercios_v4", "actualizador_comercios_v3", "actualizador_comercios_v2"]:
                if status_map.get(candidate) == "APPROVED":
                    return candidate
    except Exception as e:
        print(f"⚠️ Error consultando estado de plantillas Meta: {e}")
    return "actualizador_comercios_v2"


async def run_actualizador_campaign(
    limit: int = 15,
    dry_run: bool = False,
    delay_seconds: int = 25,
    template_name: str = "auto",
    include_emailed: bool = False
):
    if template_name == "auto":
        template_name = get_best_available_template()
    db = SessionLocal()
    try:
        allowed_statuses = ["pending", "email_contacted"] if include_emailed else ["pending"]
        leads = db.query(Prospect).filter(
            Prospect.campaign == "actualizador_pro",
            Prospect.status.in_(allowed_statuses),
            Prospect.phone != None,
            Prospect.phone != ""
        ).order_by(Prospect.id.asc()).limit(limit).all()

        if not leads:
            print("ℹ️ No hay prospectos pendientes en la campaña 'actualizador_pro'.")
            return

        actualizador_phone_id = getattr(settings, "META_ACTUALIZADOR_PHONE_NUMBER_ID", "1409866025551880")
        whatsapp.set_current_phone_id(actualizador_phone_id)

        print("=" * 75)
        print("🚀 DESPACHADOR OFICIAL DE PROSPECCIÓN (Actualizador Pro)")
        print(f"🎯 Total a procesar: {len(leads)} comercios (estados: {allowed_statuses})")
        print(f"📋 Plantilla Meta: {template_name}")
        print(f"📱 Chip Emisor: {actualizador_phone_id} (+54 9 343 570-8612)")
        print(f"⏱️ Intervalo entre envíos: {delay_seconds}s | Modo Dry-Run: {dry_run}")
        print("=" * 75)

        sent_count = 0
        error_count = 0

        for idx, lead in enumerate(leads, 1):
            clean_phone = "".join(filter(str.isdigit, lead.phone or ""))
            print(f"\n[{idx}/{len(leads)}] {lead.name} ({lead.city or 'S/D'}) | Tel: {clean_phone}")

            if dry_run:
                print(f"   [DRY-RUN] Se enviaría plantilla '{template_name}' a {clean_phone}")
                sent_count += 1
                continue

            success = await whatsapp.send_whatsapp_template(
                to_phone=clean_phone,
                template_name=template_name,
                language_code="es_AR",
                phone_number_id=actualizador_phone_id
            )

            if success:
                lead.status = "whatsapp_contacted"
                lead.updated_at = datetime.now(timezone.utc)
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                note_entry = f"WhatsApp enviado ({template_name} - {now_str})"
                lead.notes = f"{lead.notes} | {note_entry}" if lead.notes else note_entry
                db.commit()
                print(f"   ✅ Plantilla enviada con éxito. Estado actualizado a 'whatsapp_contacted'.")
                sent_count += 1
            else:
                print(f"   ❌ Error al enviar plantilla a {clean_phone}.")
                error_count += 1

            if idx < len(leads) and not dry_run:
                print(f"   ⏳ Esperando {delay_seconds}s para evitar rate-limits de Meta...")
                await asyncio.sleep(delay_seconds)

        print("\n" + "=" * 75)
        print(f"🏁 Campaña finalizada: {sent_count} enviados | {error_count} errores")
        print("=" * 75)

        if not dry_run and sent_count > 0:
            try:
                from prospector.export_leads_excel import export_leads_to_excel
                export_leads_to_excel()
            except Exception as e:
                print(f"⚠️ Error actualizando Excel: {e}")

    finally:
        db.close()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Lanzador de prospección Actualizador Pro")
    parser.add_argument("--limit", type=int, default=15, help="Cantidad de comercios a enviar (default: 15)")
    parser.add_argument("--dry-run", action="store_true", help="Simula el envío sin disparar mensajes reales")
    parser.add_argument("--delay", type=int, default=25, help="Segundos entre envíos (default: 25)")
    parser.add_argument("--template", type=str, default="auto", help="Nombre de plantilla Meta (default: auto - elige v4 si está aprobada o v2)")
    parser.add_argument("--include-emailed", action="store_true", help="Permite enviar seguimiento por WhatsApp a comercios previamente contactados por Email")

    args = parser.parse_args()
    asyncio.run(run_actualizador_campaign(
        limit=args.limit,
        dry_run=args.dry_run,
        delay_seconds=args.delay,
        template_name=args.template,
        include_emailed=args.include_emailed
    ))
