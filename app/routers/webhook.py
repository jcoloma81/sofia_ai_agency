import re
import json
import base64
import logging
import asyncio
from typing import Optional, Dict, Any
from datetime import datetime, timezone
import httpx
from fastapi import APIRouter, Depends, Request, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel

from app.database import get_db
from app.models.prospect import Prospect, WebhookEvent
from app.models.tenant import Tenant
from app.services import brain, whatsapp
from app.config.settings import settings
from app.services.boss_mode import is_boss_number, process_boss_message
from app.services.catalog import catalog_service, parse_supplier_price_update_text
from app.services.order_engine import (
    parse_order_text,
    format_order_summary_message,
    detect_order_intent,
    is_order_confirmation,
    parse_order_or_inquiry_with_ai,
    build_product_inquiry_reply
)

logger = logging.getLogger(__name__)

router = APIRouter()

PROCESSED_MESSAGE_IDS = set()

class WebhookMessagePayload(BaseModel):
    phone: str
    message: str
    contact_name: Optional[str] = None
    complex_name: Optional[str] = None
    city: Optional[str] = None

@router.get("/events")
def get_recent_webhook_events(db: Session = Depends(get_db)):
    events = db.query(WebhookEvent).order_by(WebhookEvent.id.desc()).limit(15).all()
    return [{"id": e.id, "created_at": str(e.created_at), "payload": json.loads(e.payload) if e.payload else {}} for e in events]

@router.get("/webhook")
def verify_webhook_ping(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token")
):
    """
    Handles both:
    1. Official Meta WhatsApp Cloud API verification handshake (GET with hub.mode, hub.challenge, hub.verify_token).
    2. General healthcheck pings from browsers or uptime monitors.
    """
    if hub_mode == "subscribe":
        expected_token = settings.META_VERIFY_TOKEN
        if hub_verify_token == expected_token:
            logger.info(f"✅ Meta Webhook verification successful! Returning challenge: {hub_challenge}")
            return PlainTextResponse(content=str(hub_challenge or ""), status_code=200)
        else:
            logger.warning(f"❌ Meta Webhook verification failed: verify_token mismatch ({hub_verify_token})")
            return PlainTextResponse(content="Verification token mismatch", status_code=403)

    return {"status": "ok", "service": "Sofía AI Agency Webhook"}

@router.post("/webhook")
async def receive_whatsapp_webhook(
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Receives incoming WhatsApp messages from prospects or human agents.
    """
    body = await request.json()
    logger.info(f"Incoming WhatsApp webhook payload: {body}")

    # Persist raw webhook payload for debugging & traceability
    try:
        raw_event = WebhookEvent(payload=json.dumps(body))
        db.add(raw_event)
        db.commit()
    except Exception as log_err:
        logger.error(f"Error persisting webhook event: {log_err}")

    phone = ""
    message = ""
    contact_name = None
    quoted_context = ""
    audio_b64 = None
    audio_mime = None
    doc_bytes = None
    doc_name = None
    image_bytes = None
    image_mime = "image/jpeg"
    button_id = body.get("button_id") or body.get("interactive_button_id")
    is_incoming_voice = False
    recipient_phone_id = None
    replied_to_msg_id = None

    # 0. Handle Official Meta WhatsApp Cloud API format (Production & Dashboard Test Tool)
    if body.get("object") == "whatsapp_business_account" or ("value" in body and isinstance(body.get("value"), dict) and "messages" in body["value"]):
        incoming_meta_msg = None
        meta_contacts = []

        if body.get("object") == "whatsapp_business_account":
            entries = body.get("entry", [])
            for entry in entries:
                changes = entry.get("changes", [])
                for change in changes:
                    value = change.get("value", {})
                    if "messages" in value and isinstance(value["messages"], list) and len(value["messages"]) > 0:
                        incoming_meta_msg = value["messages"][0]
                        meta_contacts = value.get("contacts", [])
                        recipient_phone_id = value.get("metadata", {}).get("phone_number_id")
                        if recipient_phone_id:
                            whatsapp.set_current_phone_id(recipient_phone_id)
                        break
                if incoming_meta_msg:
                    break
        elif "value" in body:
            value = body["value"]
            if "messages" in value and isinstance(value["messages"], list) and len(value["messages"]) > 0:
                incoming_meta_msg = value["messages"][0]
                meta_contacts = value.get("contacts", [])
                recipient_phone_id = value.get("metadata", {}).get("phone_number_id")
                if recipient_phone_id:
                    whatsapp.set_current_phone_id(recipient_phone_id)

        if not incoming_meta_msg:
            # Inspect delivery status updates (e.g. Meta Error 131047: 24h window closed)
            try:
                entries_list = body.get("entry", []) if body.get("object") == "whatsapp_business_account" else [body]
                for ent in entries_list:
                    changes_list = ent.get("changes", [ent]) if isinstance(ent, dict) else []
                    for ch in changes_list:
                        val = ch.get("value", ch) if isinstance(ch, dict) else {}
                        statuses = val.get("statuses", []) if isinstance(val, dict) else []
                        for st in statuses:
                            if isinstance(st, dict) and st.get("status") == "failed":
                                errs = st.get("errors", [])
                                recip = st.get("recipient_id", "")
                                for err in errs:
                                    logger.warning(
                                        f"⚠️ [META DELIVERY FAILED] Recipient: {recip} | Code: {err.get('code')} | Details: {err.get('message')}"
                                    )
            except Exception as status_err:
                logger.debug(f"Error inspecting webhook status: {status_err}")

            logger.info("Meta webhook event received (status update or non-message event)")
            return {"status": "success", "reason": "Meta status or non-message event received"}

        # Prevent duplicate handling from webhook retries
        msg_id = incoming_meta_msg.get("id")
        if msg_id:
            if msg_id in PROCESSED_MESSAGE_IDS:
                return {"status": "ignored", "reason": "Duplicate message ID"}
            PROCESSED_MESSAGE_IDS.add(msg_id)
            if len(PROCESSED_MESSAGE_IDS) > 2000:
                PROCESSED_MESSAGE_IDS.pop()

        phone = incoming_meta_msg.get("from", "")
        meta_ctx = incoming_meta_msg.get("context")
        if isinstance(meta_ctx, dict) and meta_ctx.get("id"):
            replied_to_msg_id = str(meta_ctx.get("id")).strip()
        if meta_contacts and isinstance(meta_contacts, list) and len(meta_contacts) > 0:
            contact_name = meta_contacts[0].get("profile", {}).get("name")

        msg_type = incoming_meta_msg.get("type")
        if msg_type == "text":
            message = incoming_meta_msg.get("text", {}).get("body", "")
        elif msg_type == "button":
            btn_data = incoming_meta_msg.get("button", {})
            message = btn_data.get("text") or btn_data.get("payload") or ""
            button_id = btn_data.get("payload") or btn_data.get("text")
        elif msg_type == "interactive":
            interactive = incoming_meta_msg.get("interactive", {})
            if interactive.get("type") == "button_reply" or "button_reply" in interactive:
                b_reply = interactive.get("button_reply", {})
                message = b_reply.get("title", "")
                button_id = b_reply.get("id")
            elif interactive.get("type") == "list_reply" or "list_reply" in interactive:
                l_reply = interactive.get("list_reply", {})
                message = l_reply.get("title", "")
                button_id = l_reply.get("id")
        elif msg_type == "image":
            image_info = incoming_meta_msg.get("image", {})
            media_id = image_info.get("id")
            image_mime = image_info.get("mime_type", "image/jpeg")
            caption = image_info.get("caption", "")
            message = caption or "(Imagen adjunta recibida)"
            if media_id and settings.META_ACCESS_TOKEN:
                try:
                    meta_headers = {"Authorization": f"Bearer {settings.META_ACCESS_TOKEN}"}
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        info_res = await client.get(f"https://graph.facebook.com/v20.0/{media_id}", headers=meta_headers)
                        if info_res.status_code == 200:
                            download_url = info_res.json().get("url")
                            if download_url:
                                img_res = await client.get(download_url, headers=meta_headers)
                                if img_res.status_code == 200:
                                    image_bytes = img_res.content
                                    logger.info(f"📷 Meta image downloaded ({len(image_bytes)} bytes)")
                except Exception as img_err:
                    logger.error(f"Error downloading Meta image: {img_err}")
        elif msg_type in ["voice", "audio"]:
            is_incoming_voice = True
            audio_info = incoming_meta_msg.get("audio") or incoming_meta_msg.get("voice") or {}
            media_id = audio_info.get("id")
            audio_mime = audio_info.get("mime_type", "audio/ogg")
            if media_id and settings.META_ACCESS_TOKEN:
                try:
                    meta_headers = {"Authorization": f"Bearer {settings.META_ACCESS_TOKEN}"}
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        info_res = await client.get(f"https://graph.facebook.com/v20.0/{media_id}", headers=meta_headers)
                        if info_res.status_code == 200:
                            download_url = info_res.json().get("url")
                            if download_url:
                                audio_res = await client.get(download_url, headers=meta_headers)
                                if audio_res.status_code == 200:
                                    audio_b64 = base64.b64encode(audio_res.content).decode("utf-8")
                                    transcription = await brain.transcribe_audio_gemini(audio_b64, audio_mime)
                                    if transcription:
                                        message = transcription
                                        logger.info(f"🎙️ Meta voice note transcribed: '{message}'")
                                    else:
                                        message = "(Nota de voz recibida)"
                                    logger.info(f"🎙️ Meta voice note downloaded ({len(audio_res.content)} bytes) for {phone}")
                except Exception as audio_err:
                    logger.error(f"Error processing Meta voice note: {audio_err}")
        elif msg_type == "document":
            doc_info = incoming_meta_msg.get("document", {})
            media_id = doc_info.get("id")
            doc_name = doc_info.get("filename") or "documento.pdf"
            if media_id and settings.META_ACCESS_TOKEN:
                try:
                    meta_headers = {"Authorization": f"Bearer {settings.META_ACCESS_TOKEN}"}
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        info_res = await client.get(f"https://graph.facebook.com/v20.0/{media_id}", headers=meta_headers)
                        if info_res.status_code == 200:
                            download_url = info_res.json().get("url")
                            if download_url:
                                doc_res = await client.get(download_url, headers=meta_headers)
                                if doc_res.status_code == 200:
                                    doc_bytes = doc_res.content
                                    message = f"(Documento adjunto recibido: {doc_name})"
                                    logger.info(f"📁 Meta document downloaded ({len(doc_bytes)} bytes): {doc_name}")
                except Exception as doc_err:
                    logger.error(f"Error processing Meta document: {doc_err}")
        elif msg_type == "contacts":
            contacts_list = incoming_meta_msg.get("contacts", [])
            if contacts_list and isinstance(contacts_list, list):
                c_item = contacts_list[0]
                c_name_obj = c_item.get("name", {})
                c_name = c_name_obj.get("formatted_name") or c_name_obj.get("first_name") or "Proveedor"
                c_phones = c_item.get("phones", [])
                c_phone = ""
                if c_phones and isinstance(c_phones, list):
                    c_phone = c_phones[0].get("phone") or c_phones[0].get("wa_id") or ""
                c_phone_digits = "".join(filter(str.isdigit, c_phone))
                message = f"agendá al proveedor {c_name} al {c_phone_digits}"
                logger.info(f"📇 Meta contact received: '{c_name}' -> '{c_phone_digits}'")

    # 1. Handle Whapi.Cloud format
    elif "messages" in body and isinstance(body["messages"], list) and len(body["messages"]) > 0:
        first_msg = body["messages"][0]

        # Check if message is sent by ourselves
        if first_msg.get("from_me") is True:
            # If sent from mobile or web, Javier typed manually!
            # Activate human_takeover ONLY for this specific prospect
            if first_msg.get("source") in ["mobile", "web"]:
                chat_id = str(first_msg.get("chat_id", ""))
                clean_recipient = "".join(filter(str.isdigit, chat_id.split("@")[0]))
                if clean_recipient:
                    target_lead = db.query(Prospect).filter(Prospect.phone == clean_recipient).first()
                    if target_lead:
                        target_lead.status = "human_takeover"
                        manual_text = first_msg.get("text", {}).get("body", "") if isinstance(first_msg.get("text"), dict) else first_msg.get("body", "")
                        if manual_text:
                            try:
                                history = json.loads(target_lead.conversation_history or "[]")
                            except Exception:
                                history = []
                            history.append({
                                "sender": "javier_human",
                                "text": str(manual_text).strip(),
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            })
                            target_lead.conversation_history = json.dumps(history, ensure_ascii=False)
                        db.commit()
                        logger.info(f"👤 Human Takeover activated for chat {clean_recipient}. Sofia will stay silent on this chat.")
                return {"status": "success", "reason": "Human takeover recorded"}

            # Default for API or tests: ignore self messages
            return {"status": "ignored", "reason": "Self message ignored"}

        # Prevent duplicate handling from webhook retries
        msg_id = first_msg.get("id")
        if msg_id:
            if msg_id in PROCESSED_MESSAGE_IDS:
                return {"status": "ignored", "reason": "Duplicate message ID"}
            PROCESSED_MESSAGE_IDS.add(msg_id)
            if len(PROCESSED_MESSAGE_IDS) > 2000:
                PROCESSED_MESSAGE_IDS.pop()

        chat_id = str(first_msg.get("chat_id", ""))
        sender = str(first_msg.get("from", ""))
        if chat_id.endswith("@s.whatsapp.net"):
            phone = chat_id.split("@")[0]
        elif sender and not sender.endswith("@lid"):
            phone = sender.split("@")[0]
        else:
            phone = chat_id.split("@")[0] or sender.split("@")[0]

        contact_name = first_msg.get("from_name")

        # Audio / Voice extraction
        msg_type = first_msg.get("type")
        if msg_type in ["voice", "audio"]:
            voice_data = first_msg.get("voice") or first_msg.get("audio") or {}
            audio_link = voice_data.get("link") or first_msg.get("link")
            audio_mime = voice_data.get("mime_type") or "audio/ogg"
            if audio_link:
                try:
                    headers = {}
                    if "gate.whapi.cloud" in audio_link and settings.WHATSAPP_API_TOKEN:
                        headers["Authorization"] = f"Bearer {settings.WHATSAPP_API_TOKEN}"
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        audio_res = await client.get(audio_link, headers=headers)
                        if audio_res.status_code == 200:
                            audio_b64 = base64.b64encode(audio_res.content).decode("utf-8")
                            # Transcribe voice note so Boss mode and Order engine can process spoken words
                            transcription = await brain.transcribe_audio_gemini(audio_b64, audio_mime)
                            if transcription:
                                message = transcription
                                logger.info(f"🎙️ WhatsApp voice note transcribed: '{message}'")
                            else:
                                message = "(Nota de voz enviada por el cliente)"
                            logger.info(f"🎙️ WhatsApp voice note downloaded ({len(audio_res.content)} bytes) for {phone}")
                except Exception as audio_err:
                    logger.error(f"Error downloading WhatsApp voice note from {audio_link}: {audio_err}")
        elif msg_type == "document":
            doc_data = first_msg.get("document") or {}
            doc_link = doc_data.get("link") or first_msg.get("link")
            doc_name = doc_data.get("filename") or first_msg.get("filename") or "documento"
            if doc_link:
                try:
                    headers = {}
                    if "gate.whapi.cloud" in doc_link and settings.WHATSAPP_API_TOKEN:
                        headers["Authorization"] = f"Bearer {settings.WHATSAPP_API_TOKEN}"
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        doc_res = await client.get(doc_link, headers=headers)
                        if doc_res.status_code == 200:
                            doc_bytes = doc_res.content
                            message = f"(Documento adjunto recibido: {doc_name})"
                            logger.info(f"📁 WhatsApp document downloaded ({len(doc_bytes)} bytes): {doc_name}")
                except Exception as doc_err:
                    logger.error(f"Error downloading WhatsApp document from {doc_link}: {doc_err}")
        elif msg_type in ["contact", "contacts"]:
            contact_data = first_msg.get("contact") or (first_msg.get("contacts", [{}])[0] if isinstance(first_msg.get("contacts"), list) and len(first_msg.get("contacts")) > 0 else {})
            c_name = contact_data.get("name") or "Proveedor"
            vcard_text = contact_data.get("vcard", "")
            raw_phone = phone_m.group(1) if phone_m else contact_data.get("phone", "")
            c_phone_digits = "".join(filter(str.isdigit, raw_phone))
            message = f"agendá al proveedor {c_name} al {c_phone_digits}"
            logger.info(f"📇 Whapi contact received: '{c_name}' -> '{c_phone_digits}'")

        # Text extraction (if not voice note or document)
        if not message:
            if isinstance(first_msg.get("text"), dict):
                message = first_msg["text"].get("body", "")
            else:
                message = first_msg.get("body", "") or first_msg.get("text", "")

        # Incorporate quoted context if present
        context_data = first_msg.get("context", {}) if isinstance(first_msg.get("context"), dict) else {}
        if not replied_to_msg_id:
            q_id = context_data.get("quoted_id") or context_data.get("id")
            if q_id:
                replied_to_msg_id = str(q_id).strip()
        quoted = (
            context_data.get("quoted_content", {}).get("body")
            or context_data.get("body")
            or context_data.get("text")
            or ""
        )
        if quoted and str(quoted).strip():
            quoted_context = str(quoted).strip()
            if quoted_context not in message:
                message = f"{message} [En respuesta a: \"{quoted_context}\"]"

    # 2. Handle nested Baileys/Evolution API format
    elif not message and isinstance(body.get("data"), dict):
        data = body["data"]
        phone = data.get("key", {}).get("remoteJid", "").split("@")[0] or phone
        message = data.get("message", {}).get("conversation", "") or ""
        ctx_info = data.get("message", {}).get("extendedTextMessage", {}).get("contextInfo", {})
        if ctx_info:
            if not replied_to_msg_id and ctx_info.get("stanzaId"):
                replied_to_msg_id = str(ctx_info.get("stanzaId")).strip()
            quoted_b = (
                ctx_info.get("quotedMessage", {}).get("conversation")
                or ctx_info.get("quotedMessage", {}).get("extendedTextMessage", {}).get("text")
                or ""
            )
            if quoted_b and str(quoted_b).strip():
                quoted_context = str(quoted_b).strip()
                if quoted_context not in message:
                    message = f"{message} [En respuesta a: \"{quoted_context}\"]"

    # 3. Direct/standard test format
    if not message:
        phone = phone or body.get("phone") or body.get("from") or body.get("sender") or ""
        message = body.get("message") or body.get("text") or body.get("body") or ""
        contact_name = contact_name or body.get("contact_name")
        doc_b64_raw = body.get("doc_base64") or body.get("doc_bytes_b64")
        if not doc_bytes and doc_b64_raw:
            doc_bytes = base64.b64decode(doc_b64_raw)
            doc_name = body.get("doc_name", "catalogo.xlsx")
            if not message:
                message = f"(Documento adjunto recibido: {doc_name})"

    if not quoted_context:
        cand_q = body.get("quoted") or body.get("quoted_text") or (body.get("context") if isinstance(body.get("context"), str) else "") or ""
        if cand_q and str(cand_q).strip():
            quoted_context = str(cand_q).strip()
            if quoted_context not in message:
                message = f"{message} [En respuesta a: \"{quoted_context}\"]"

    if not replied_to_msg_id:
        direct_ctx_id = body.get("reply_to_message_id") or (body.get("context", {}).get("id") if isinstance(body.get("context"), dict) else None)
        if direct_ctx_id:
            replied_to_msg_id = str(direct_ctx_id).strip()

    clean_phone = "".join(filter(str.isdigit, str(phone)))
    if not clean_phone or not message:
        return {"status": "ignored", "reason": "Missing phone or message"}

    # Executive command check from Javier's personal alert line (Modo Jefe)
    template_btn_texts = {
        "sí adelantar turno", "si adelantar turno",
        "mantener turno actual",
        "confirmo asistencia",
        "reprogramar",
        "no podré asistir", "no podre asistir",
        "tomar turno", "no, paso",
        "sí, confirmo", "si, confirmo", "no, reprogramar"
    }
    msg_lower_check = (message or "").strip().lower()
    is_appointment_button = bool(
        (button_id and (
            button_id.startswith("claim_apt_") or
            button_id.startswith("reject_apt_") or
            button_id.startswith("confirm_apt_") or
            button_id.startswith("cancel_apt_") or
            button_id.startswith("fast_track_") or
            button_id.startswith("demo_menu_") or
            button_id.strip().lower() in template_btn_texts
        )) or (msg_lower_check in template_btn_texts)
    )
    # Explicit Boss/Demo commands must ALWAYS reach Boss Mode — never intercepted by pending secretary inquiries or tenant simulation
    is_explicit_boss_cmd = (
        msg_lower_check.startswith("#demo")
        or msg_lower_check.startswith("demo ")
        or msg_lower_check in {
            "demo", "demo reset", "reset demo", "demo status",
            "salir de demo", "terminar demo", "fin demo", "modo jefe"
        }
    )

    # Also allow clinic secretary commands when boss phone is configured as a Tenant's owner_phone
    secretary_cmd_keywords = (
        "agenda de mañana", "agenda mañana", "ver agenda", "turnos de mañana", "turnos mañana",
        "estado de turnos", "turnos libres", "sin confirmar", "reporte de turnos", "reporte",
        "mantener a ", "mantener #", "mantener todos", "liberar turnos", "liberar huecos", "liberar", "cortar",
        "anotá a ", "anota a ", "agendá a ", "agendar a ", "sumá a ", "suma a ",
        "pausar sofia", "pausar turnero", "desactivar sofia", "modo manual", "frenar sofia",
        "activar sofia", "reanudar sofia", "modo automatico", "iniciar sofia",
        "estado sofia", "status sofia", "como esta sofia", "recordatorios ahora", "enviar recordatorios", "recordar ahora",
        "recetas", "ver recetas", "pedidos de recetas", "pedidos de receta", "recetas de hoy", "recetas pendientes",
        "lista de recetas", "recetas pami", "recetas listas", "recetas cargadas", "recetas ya listas", "recetas firmadas",
        "recetas subidas", "listas las recetas", "lista la receta", "cargadas las recetas", "cargada la receta",
        "receta lista", "receta cargada", "receta firmada", "receta subida", "cargar receta", "anotar receta", "anotá receta",
        "alertas silenciosas", "modo silencioso", "alertas en bloque", "silenciar alertas",
        "alertas inmediatas", "modo inmediato", "avisar todo", "alertas 1 a 1",
        "estado alertas", "modo alertas",
        "consultas pendientes", "preguntas pendientes", "ver consultas"
    )
    is_tenant_secretary_cmd = (not is_explicit_boss_cmd) and (
        any(k in msg_lower_check for k in secretary_cmd_keywords)
        or msg_lower_check in {"estado", "status", "receta", "alertas", "notificaciones", "consultas", "pendientes"}
    )

    # Check if boss phone is owner of a tenant with a pending Organic RAG patient inquiry
    has_pending_secretary_inquiry = False
    if is_boss_number(clean_phone) and not is_tenant_secretary_cmd and not is_explicit_boss_cmd:
        try:
            from app.models.tenant import TenantInquiry
            boss_phone_variants = [clean_phone]
            if clean_phone.startswith("549"):
                boss_phone_variants.append("54" + clean_phone[3:])
            elif clean_phone.startswith("54") and not clean_phone.startswith("549"):
                boss_phone_variants.append("549" + clean_phone[2:])
            owned_ids = [
                t_row.id for t_row in db.query(Tenant.id).filter(
                    Tenant.owner_phone.in_(boss_phone_variants),
                    Tenant.active == True
                ).all()
            ]
            if owned_ids:
                pending_inq = db.query(TenantInquiry).filter(
                    TenantInquiry.tenant_id.in_(owned_ids),
                    TenantInquiry.status == "pending_secretary"
                ).first()
                if pending_inq:
                    has_pending_secretary_inquiry = True
        except Exception as inq_chk_err:
            logger.debug(f"Error checking pending secretary inquiry for boss phone: {inq_chk_err}")

    # Check if boss is explicitly exiting simulation ('modo jefe', 'salir de prueba', etc.)
    if is_boss_number(clean_phone) and msg_lower_check in {"modo jefe", "salir de prueba", "fin prueba", "terminar prueba"}:
        from app.services.live_demo import live_demo_service
        from app.models.tenant import TenantSession
        boss_rec_exit = db.query(Prospect).filter(Prospect.phone == clean_phone).first()
        if boss_rec_exit:
            boss_rec_exit.status = "director"
            boss_rec_exit.name = "Javier Coloma (Director)"
            boss_rec_exit.campaign = "boss_mode"
        db.query(TenantSession).filter(TenantSession.phone == clean_phone).delete(synchronize_session=False)
        db.commit()
        live_demo_service.reset_demo_mode()
        revert_msg = "✅ Simulación finalizada. Has vuelto a Modo Jefe (Director)."
        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=revert_msg)
        return {"status": "success", "action": "exit_simulation", "reply": revert_msg}

    # Check if boss is explicitly targeting a tenant via hashtag (e.g. #alvear, #clinica_alvear) or in patient simulation
    is_boss_tenant_override = False
    is_boss_patient_sim = False
    if is_boss_number(clean_phone) and not is_explicit_boss_cmd:
        from app.services.tenant_service import TenantService
        boss_rec = db.query(Prospect).filter(Prospect.phone == clean_phone).first()
        first_w = msg_lower_check.split()[0] if msg_lower_check else ""
        
        # A. Hashtag direct routing: #alvear, #clinica_alvear, etc.
        if first_w.startswith("#"):
            tag = first_w.lstrip("#")
            for t in db.query(Tenant).filter(Tenant.active == True).all():
                candidate_tags = [t.slug.lower(), (t.deep_link_keyword or "").lower(), t.slug.replace("clinica_", "").lower()]
                if tag in candidate_tags:
                    is_boss_tenant_override = True
                    message = re.sub(r'^#[a-zA-Z0-9_-]+\s*', '', message).strip()
                    TenantService.set_active_session(db, clean_phone, t.slug)
                    logger.info(f"🎯 Boss hashtag override routed to tenant '{t.slug}': message='{message}'")
                    break

        # A2. Boss testing the public 1-click showroom link (sof-ia.site/demo-sofia) or tapping its menu buttons
        elif TenantService.is_public_demo_trigger(message) or (button_id and button_id.startswith("demo_menu_")):
            demo_t = TenantService.ensure_public_centro_medico_demo(db)
            if not boss_rec:
                boss_rec = Prospect(phone=clean_phone, name="Javier Coloma (Director)", campaign="boss_mode", status="director")
                db.add(boss_rec)
            boss_rec.status = "in_conversation"
            boss_rec.campaign = f"tenant_sim_{demo_t.slug}"
            db.commit()
            TenantService.set_active_session(db, clean_phone, demo_t.slug)
            is_boss_tenant_override = True
            is_boss_patient_sim = True
            logger.info("🎯 Boss entered public self-guided demo (demo_centro_medico) in patient sim mode.")

        # B. Persistent patient simulation command (e.g. 'modo paciente alvear', 'simular paciente alvear')
        elif any(msg_lower_check.startswith(prefix) for prefix in ["modo paciente ", "simular paciente "]):
            target_slug_arg = msg_lower_check.split()[-1].strip()
            target_t = None
            for t in db.query(Tenant).filter(Tenant.active == True).all():
                if target_slug_arg in [t.slug.lower(), (t.deep_link_keyword or "").lower(), t.slug.replace("clinica_", "").lower()]:
                    target_t = t
                    break
            if target_t:
                if not boss_rec:
                    boss_rec = Prospect(phone=clean_phone, name="Javier Coloma (Director)", campaign="boss_mode", status="director")
                    db.add(boss_rec)
                boss_rec.status = "in_conversation"
                boss_rec.campaign = f"tenant_sim_{target_t.slug}"
                db.commit()
                from app.services.tenant_service import TenantService
                TenantService.set_active_session(db, clean_phone, target_t.slug)
                sim_reply = (
                    f"🎭 *¡Modo Paciente Activado para {target_t.name}!* 🏥\n\n"
                    f"A partir de ahora Sofía te atiende como la recepcionista médica de la clínica.\n"
                    f"Podés consultar tus turnos, pedir cambios o simular ser un paciente.\n\n"
                    f"💡 *Para volver a Modo Jefe en cualquier momento, escribí:* `modo jefe`"
                )
                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=sim_reply)
                return {"status": "success", "action": "tenant_simulation_started", "reply": sim_reply}

        # C. If in active patient simulation, route to tenant unless boss says 'modo jefe' or 'salir'
        elif boss_rec and boss_rec.campaign and boss_rec.campaign.startswith("tenant_sim_") and boss_rec.status == "in_conversation":
            if msg_lower_check in ["modo jefe", "salir", "fin prueba", "terminar prueba", "salir de prueba"]:
                boss_rec.status = "director"
                boss_rec.name = "Javier Coloma (Director)"
                boss_rec.campaign = "boss_mode"
                db.commit()
                revert_msg = "✅ Simulación de paciente finalizada. Has vuelto a Modo Jefe (Director)."
                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=revert_msg)
                return {"status": "success", "action": "exit_simulation", "reply": revert_msg}
            sim_slug = boss_rec.campaign.replace("tenant_sim_", "")
            from app.services.tenant_service import TenantService
            target_t = TenantService.get_tenant_by_slug(db, sim_slug)
            if target_t:
                is_boss_tenant_override = True
                is_boss_patient_sim = True
                TenantService.set_active_session(db, clean_phone, target_t.slug)

    if is_boss_number(clean_phone) and not is_appointment_button and not is_tenant_secretary_cmd and not is_boss_tenant_override and not has_pending_secretary_inquiry:
        boss_record = db.query(Prospect).filter(Prospect.phone == clean_phone).first()

        # Check if boss is running a live Prospect Simulation
        if boss_record and boss_record.campaign == "ai_agency" and boss_record.status in ["contacted", "in_conversation"]:
            clean_cmd = message.strip().lower()
            if clean_cmd in ["modo jefe", "salir de prueba", "terminar prueba", "fin prueba"]:
                boss_record.status = "director"
                boss_record.name = "Javier Coloma (Director)"
                boss_record.campaign = "boss_mode"
                db.commit()
                revert_msg = "✅ Simulación finalizada. Has vuelto a Modo Jefe (Director)."
                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=revert_msg)
                return {"status": "success", "action": "exit_simulation", "reply": revert_msg}
            logger.info(f"🧪 Boss number {clean_phone} is in PROSPECT SIMULATION mode ('{boss_record.name}'). Falling through to prospect flow.")
        else:
            if not boss_record:
                boss_record = Prospect(
                    phone=clean_phone,
                    name="Javier Coloma (Director)",
                    contact_name="Javier",
                    city="Paraná / Central",
                    campaign="boss_mode",
                    status="director",
                    conversation_history="[]"
                )
                db.add(boss_record)
                db.commit()
                db.refresh(boss_record)

            try:
                boss_history = json.loads(boss_record.conversation_history or "[]")
            except Exception:
                boss_history = []

            history_item_text = "🎙️ [Nota de voz recibida]" if audio_b64 else message.strip()
            boss_history.append({
                "sender": "boss",
                "text": history_item_text,
                "timestamp": datetime.now(timezone.utc).isoformat()
            })

            handled, boss_reply, boss_action = await process_boss_message(
                db=db,
                sender_phone=clean_phone,
                text=message,
                doc_bytes=doc_bytes,
                doc_name=doc_name,
                conversation_history=boss_history
            )
            if handled:
                boss_history.append({
                    "sender": "ai",
                    "text": boss_reply.strip(),
                    "timestamp": datetime.now(timezone.utc).isoformat()
                })
                boss_record.conversation_history = json.dumps(boss_history, ensure_ascii=False)
                boss_record.updated_at = datetime.now(timezone.utc)
                db.commit()

                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=boss_reply)
                if getattr(settings, "ENABLE_VOICE_RESPONSES", False) and (is_incoming_voice or clean_phone in ["5493434536447", "543434536447"]):
                    try:
                        from app.services.voice import text_to_speech_bytes
                        audio_bytes = await text_to_speech_bytes(boss_reply)
                        if audio_bytes:
                            await whatsapp.send_whatsapp_audio(to_phone=clean_phone, audio_bytes=audio_bytes)
                            logger.info(f"🎙️ Sent boss voice response audio to {clean_phone}")
                    except Exception as v_err:
                        logger.error(f"Error generating boss voice response: {v_err}")

                return {"status": "success", "action": boss_action, "reply": boss_reply}

    # -----------------------------------------------------------------
    # ENTERPRISE MULTI-TENANT ROUTING (CLINICS, GYMS, OPTICS, COMMERCE)
    # -----------------------------------------------------------------
    from app.services.tenant_service import tenant_service
    from app.services.tenant_dispatcher import tenant_dispatcher

    tenant = None
    cleaned_msg = message

    # Explicit interactive button IDs MUST take priority over any stale session or owner_phone fallback
    if button_id:
        try:
            from app.models.tenant import Appointment
            parts = button_id.split("_")
            if button_id.startswith("demo_menu_"):
                tenant = tenant_service.ensure_public_centro_medico_demo(db)
                tenant_service.set_active_session(db, clean_phone, tenant.slug)
            elif (button_id.startswith("claim_apt_") or button_id.startswith("reject_apt_") or
                  button_id.startswith("cancel_apt_") or button_id.startswith("confirm_apt_")):
                apt_id = int(parts[2])
                apt = db.query(Appointment).filter(Appointment.id == apt_id).first()
                if apt and apt.tenant:
                    tenant = apt.tenant
                    tenant_service.set_active_session(db, clean_phone, tenant.slug)
            elif button_id.startswith("fast_track_"):
                apt_id = int(parts[3])
                apt = db.query(Appointment).filter(Appointment.id == apt_id).first()
                if apt and apt.tenant:
                    tenant = apt.tenant
                    tenant_service.set_active_session(db, clean_phone, tenant.slug)
        except Exception as b_err:
            logger.error(f"Error resolving tenant from button_id {button_id}: {b_err}")

    if not tenant:
        tenant, cleaned_msg = tenant_service.resolve_incoming_tenant(db, clean_phone, message)

    if tenant:
        logger.info(f"🏢 Enterprise Tenant resolved: '{tenant.name}' ({tenant.slug}) for phone {clean_phone}")
        handled, tenant_reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=clean_phone,
            message=cleaned_msg,
            interactive_button_id=button_id,
            image_bytes=image_bytes,
            image_mime=image_mime,
            force_patient_mode=is_boss_patient_sim,
            reply_to_message_id=replied_to_msg_id
        )
        if handled:
            return {"status": "success", "tenant": tenant.slug, "reply": tenant_reply}

    # -------------------------------------------------------------
    # NON-HEALTHCARE VERTICAL DEMO INQUIRY ROUTER (EQUIPO DE VENTAS)
    # -------------------------------------------------------------
    msg_low = message.lower().strip()
    is_vertical_sales_inquiry = any(
        kw in msg_low for kw in [
            "gimnasio", "gimnasios", "clubes",
            "veterinaria", "veterinarias",
            "taller mecánico", "taller mecanico", "talleres y ópticas", "talleres y opticas",
            "distribuidora", "distribuidoras", "mayorista", "mayoristas"
        ]
    ) and any(
        trigger in msg_low for trigger in [
            "demo", "interesa", "mostrarte una demo", "equipo de ventas", "probar la demo", "ver una demo", "solicitar demo", "equipo"
        ]
    )

    if is_vertical_sales_inquiry:
        sector_name = "tu rubro"
        if any(w in msg_low for w in ["gimnasio", "club"]):
            sector_name = "Gimnasios y Clubes"
        elif "veterinaria" in msg_low:
            sector_name = "Veterinarias y Prevención"
        elif any(w in msg_low for w in ["taller", "optica", "óptica"]):
            sector_name = "Talleres Técnicos y Ópticas"
        elif any(w in msg_low for w in ["distribuidora", "mayorista"]):
            sector_name = "Distribuidoras Mayoristas y Excel en Vivo"

        reply_text = (
            f"¡Hola! Muchas gracias por escribirnos y por tu interés en *Sofía AI*.\n\n"
            f"Actualmente esta línea central en vivo está operando con prioridad para *Clínicas y Consultorios Médicos* para garantizar la privacidad y blindaje de las agendas.\n\n"
            f"¡Pero despreocupate! *Alguien de nuestro equipo de ventas se va a comunicar en breve con vos para mostrarte una demo sobre {sector_name} :)* 🙌"
        )
        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=reply_text)

        # Notify Javier (Sales Alert)
        if settings.WHATSAPP_ALERT_PHONE:
            sales_alert = (
                f"🔥 *NUEVO LEAD DE VENTAS (Landing Sofía)*\n\n"
                f"📱 Celular: +{clean_phone}\n"
                f"🏢 Sector de Interés: *{sector_name}*\n"
                f"💬 Mensaje: \"{message}\"\n\n"
                f"👉 Ya le confirmamos que alguien del equipo de ventas se comunicará a la brevedad."
            )
            await whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=sales_alert)

        return {"status": "success", "action": "lead_sales_routed", "reply": reply_text}

    # Find or create prospect (supporting multi-merchant shared suppliers)
    from app.services.boss_mode import normalize_argentine_phone

    norm_clean_phone = normalize_argentine_phone(clean_phone)
    cand_phones = [clean_phone]
    if norm_clean_phone != clean_phone:
        cand_phones.append(norm_clean_phone)

    # Check for all supplier records matching this sender phone
    supplier_records = db.query(Prospect).filter(
        Prospect.phone.in_(cand_phones),
        ((Prospect.business_type == "proveedor") | (Prospect.campaign == "supplier") | (Prospect.notes.like("%proveedor%")))
    ).all()

    if supplier_records:
        prospect = supplier_records[0]
    else:
        prospect = db.query(Prospect).filter(Prospect.phone.in_(cand_phones)).first()

    # Enforce campaign isolation for dedicated Actualizador Pro line (1409866025551880)
    actualizador_phone_id = getattr(settings, "META_ACTUALIZADOR_PHONE_NUMBER_ID", "1409866025551880")
    is_actualizador_line = (recipient_phone_id == actualizador_phone_id)
    if is_actualizador_line and prospect and prospect.campaign != "actualizador_pro":
        prospect.campaign = "actualizador_pro"
        db.commit()

    if not prospect:
        default_city = "Paraná / Entre Ríos" if not clean_phone.startswith("55") else "Feira de Santana / Bahia (Brasil)"
        inferred_campaign = body.get("campaign")
        if not inferred_campaign:
            msg_and_name = f"{message} {body.get('complex_name', '')} {body.get('name', '')}".lower()
            if is_actualizador_line or any(w in msg_and_name for w in ["actualizador", "quiero más info", "quiero mas info", "ver cómo funciona", "ver como funciona", "pestaña", "pestañas", "lista de precios", "listas", "proveedor", "proveedores"]):
                inferred_campaign = "actualizador_pro"
            elif any(w in msg_and_name for w in ["cabaña", "cabañas", "alojamiento", "hospedaje", "aire acondicionado", "air control"]):
                inferred_campaign = "air_control"
            elif any(w in msg_and_name for w in ["cancha", "futbol", "fútbol", "torneo"]):
                inferred_campaign = "canchas_futbol"
            else:
                inferred_campaign = "ai_agency"

        default_name = f"Comercio ({clean_phone})" if inferred_campaign == "actualizador_pro" else (f"Alojamiento ({clean_phone})" if inferred_campaign == "air_control" else f"Prospecto ({clean_phone})")
        prospect = Prospect(
            phone=clean_phone,
            name=body.get("complex_name") or body.get("name") or default_name,
            contact_name=body.get("contact_name") or contact_name,
            city=body.get("city") or default_city,
            campaign=inferred_campaign,
            status="in_conversation",
            conversation_history="[]"
        )
        db.add(prospect)
        db.commit()
        db.refresh(prospect)

    # -------------------------------------------------------------
    # 0.95 AUDIO / WHATSAPP ONBOARDING ENGINE (CLINICS & DOCTORS)
    # -------------------------------------------------------------
    from app.services.audio_onboarding import audio_onboarding_service, DEFAULT_PROMPT_STEP_1

    is_audio_onboarding_active = (
        prospect.campaign == "onboarding_audio" and prospect.status == "in_progress"
    )
    is_triggering_onboarding = audio_onboarding_service.is_onboarding_trigger(message)

    if is_audio_onboarding_active or is_triggering_onboarding:
        # If user is triggering fresh start
        if is_triggering_onboarding and not is_audio_onboarding_active:
            prospect, session = audio_onboarding_service.get_or_create_session(db, clean_phone)
            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=DEFAULT_PROMPT_STEP_1)
            return {"status": "success", "action": "audio_onboarding_started", "reply": DEFAULT_PROMPT_STEP_1}

        # Otherwise, process the step with audio or text!
        handled, step_reply, step_meta = await audio_onboarding_service.process_step(
            db=db,
            phone=clean_phone,
            audio_b64=audio_b64,
            audio_mime=audio_mime,
            text=message
        )
        if handled:
            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=step_reply)
            return {
                "status": "success",
                "action": "audio_onboarding_completed" if step_meta.get("is_complete") else "audio_onboarding_step_advanced",
                "reply": step_reply,
                "meta": step_meta
            }

    # Determine if sender is a supplier and resolve all linked merchants
    is_supplier_sender = (
        len(supplier_records) > 0
        or (prospect and (
            prospect.business_type == "proveedor"
            or prospect.campaign == "supplier"
            or (prospect.notes and "proveedor" in str(prospect.notes).lower())
        ))
    )

    linked_merchants = set()
    for s_rec in supplier_records:
        if s_rec.merchant_phone:
            linked_merchants.add(s_rec.merchant_phone)
        if s_rec.notes:
            try:
                m_data = json.loads(s_rec.notes)
                if isinstance(m_data, dict) and m_data.get("merchant_phone"):
                    linked_merchants.add(m_data["merchant_phone"])
            except Exception:
                pass

    if prospect and prospect.merchant_phone:
        linked_merchants.add(prospect.merchant_phone)
    if prospect and prospect.notes:
        try:
            m_data = json.loads(prospect.notes)
            if isinstance(m_data, dict) and m_data.get("merchant_phone"):
                linked_merchants.add(m_data["merchant_phone"])
        except Exception:
            pass

    if not linked_merchants and is_supplier_sender:
        from app.services.boss_mode import get_active_onboarded_client
        active_c = get_active_onboarded_client(db)
        if active_c and active_c.get("phone"):
            linked_merchants.add(active_c.get("phone"))

    # If this specific prospect is in human_takeover, check if 6 hours have passed
    if prospect.status == "human_takeover":
        last_human_time = None
        try:
            temp_history = json.loads(prospect.conversation_history or "[]")
            for msg_item in reversed(temp_history):
                if msg_item.get("sender") in ["javier_human", "boss"]:
                    ts_str = msg_item.get("timestamp")
                    if ts_str:
                        last_human_time = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        break
        except Exception:
            pass

        ref_time = last_human_time or prospect.updated_at
        if ref_time:
            if ref_time.tzinfo is None:
                ref_time = ref_time.replace(tzinfo=timezone.utc)
            elapsed_seconds = (datetime.now(timezone.utc) - ref_time).total_seconds()
            if elapsed_seconds > 6 * 3600:
                logger.info(f"⏰ Auto-reactivating Sofia for {clean_phone}: 6 hours of human takeover have elapsed.")
                prospect.status = "in_conversation"
                prospect.updated_at = datetime.now(timezone.utc)
                db.commit()

        # If STILL in human_takeover (within 6 hours), log message and remain silent
        if prospect.status == "human_takeover":
            try:
                history = json.loads(prospect.conversation_history or "[]")
            except Exception:
                history = []
            history.append({
                "sender": "prospect",
                "text": message.strip(),
                "timestamp": datetime.now(timezone.utc).isoformat()
            })
            prospect.conversation_history = json.dumps(history, ensure_ascii=False)
            db.commit()
            logger.info(f"Prospect {clean_phone} is in human_takeover (within 6h window). Sofia remains silent.")
            return {"status": "ignored", "reason": "Prospect in human_takeover mode (Sofia silenced for this chat)"}

    # Parse and update conversation history
    try:
        history = json.loads(prospect.conversation_history or "[]")
    except Exception:
        history = []

    # 0. Opt-out / BAJA handling (compliant with footer "Respondé BAJA...")
    clean_msg_lower = message.strip().lower().strip('"').strip("'")
    if clean_msg_lower in [
        "baja", "cancelar", "stop", "desuscribir", "no me interesa", "dar de baja",
        "ahora no, gracias", "ahora no gracias", "ahora no", "no gracias", "no, gracias"
    ]:
        prospect.status = "unsubscribed"
        history.append({
            "sender": "prospect",
            "text": message.strip(),
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
        baja_reply = "Entendido. Ya te dimos de baja para no enviarte más mensajes. ¡Muchas gracias y que tengas un excelente día!"
        history.append({
            "sender": "ai",
            "text": baja_reply,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()
        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=baja_reply)
        logger.info(f"🚫 Prospect {clean_phone} requested opt-out (BAJA). Unsubscribed successfully.")
        return {"status": "success", "action": "opt_out", "reply": baja_reply}

    if prospect.status == "unsubscribed":
        logger.info(f"🚫 Prospect {clean_phone} is unsubscribed. Ignoring message.")
        return {"status": "ignored", "reason": "Prospect is unsubscribed"}

    history_text = "🎙️ [Nota de voz recibida]" if audio_b64 else message.strip()
    history.append({
        "sender": "prospect",
        "text": history_text,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })

    # 0.5 Document upload (supplier catalog, price list, PDF or Excel)
    if doc_bytes and doc_name:
        fname = doc_name.lower()
        if fname.endswith((".xlsx", ".xls", ".csv", ".pdf")):
            safe_name = brain.sanitize_contact_first_name(prospect.contact_name) or "amigo"
            count = 0
            if is_supplier_sender:
                # Multi-merchant broadcast: Update catalog for all linked merchants
                if fname.endswith((".xlsx", ".xls")):
                    count = catalog_service.load_from_excel_bytes(
                        doc_bytes,
                        filename=doc_name,
                        merchant_phone=linked_merchants,
                        supplier_name=prospect.name,
                        db=db
                    )
                elif fname.endswith(".csv"):
                    try:
                        csv_str = doc_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        csv_str = doc_bytes.decode("latin-1", errors="ignore")
                    count = catalog_service.load_from_csv(csv_str, source_name=doc_name)
                    if db and linked_merchants and catalog_service.products:
                        for m_p in linked_merchants:
                            catalog_service.save_merchant_products(catalog_service.products, merchant_phone=m_p, supplier_name=prospect.name, db=db)
                elif fname.endswith(".pdf"):
                    count = await catalog_service.load_from_pdf_bytes(
                        doc_bytes,
                        filename=doc_name,
                        merchant_phone=linked_merchants,
                        supplier_name=prospect.name,
                        db=db
                    )

                if count > 0:
                    doc_reply = (
                        f"¡Recibí tu lista *{doc_name}*, {safe_name}! 📁\n\n"
                        f"Ya procesé y actualicé *{count} productos* en los catálogos de tus comercios clientes que gestionan sus compras conmigo. "
                        f"Muchas gracias por mantenernos al día para los próximos pedidos de reposición. 🙌📦"
                    )
                    for s_rec in (supplier_records or [prospect]):
                        try:
                            h = json.loads(s_rec.conversation_history or "[]")
                        except Exception:
                            h = []
                        h.append({"sender": "ai", "text": doc_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                        s_rec.conversation_history = json.dumps(h, ensure_ascii=False)
                        s_rec.updated_at = datetime.now(timezone.utc)
                    db.commit()

                    # Alert every linked merchant about their supplier's new price list
                    sup_biz = prospect.name or "Proveedor"
                    merchant_alert = (
                        f"📁 *NUEVA LISTA DE PRECIOS DE TU PROVEEDOR* 📈\n\n"
                        f"🏢 *Proveedor:* {sup_biz} (+{clean_phone})\n"
                        f"Acaba de enviar su catálogo actualizado: `{doc_name}`\n"
                        f"• *Artículos cargados:* {count}\n\n"
                        f"💡 *Sofía ya actualizó los costos de {sup_biz} en tu catálogo para tus próximas consultas y pedidos.*"
                    )
                    for m_phone in linked_merchants:
                        if m_phone and m_phone != clean_phone:
                            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=m_phone, text=merchant_alert))

                    if settings.WHATSAPP_ALERT_PHONE and settings.WHATSAPP_ALERT_PHONE != clean_phone and settings.WHATSAPP_ALERT_PHONE not in linked_merchants:
                        asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=merchant_alert))

                    await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=doc_reply)
                    return {"status": "success", "action": "supplier_catalog_loaded", "count": count, "reply": doc_reply}
                else:
                    doc_reply = f"Recibí el archivo `{doc_name}`, pero no pude extraer listas de precios automáticas. Verificá que contenga texto legible o tablas de productos."
                    for s_rec in (supplier_records or [prospect]):
                        try:
                            h = json.loads(s_rec.conversation_history or "[]")
                        except Exception:
                            h = []
                        h.append({"sender": "ai", "text": doc_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                        s_rec.conversation_history = json.dumps(h, ensure_ascii=False)
                        s_rec.updated_at = datetime.now(timezone.utc)
                    db.commit()
                    await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=doc_reply)
                    return {"status": "success", "action": "supplier_catalog_error", "reply": doc_reply}

            else:
                # Normal client / merchant document upload
                if fname.endswith((".xlsx", ".xls")):
                    count = catalog_service.load_from_excel_bytes(doc_bytes, filename=doc_name)
                elif fname.endswith(".csv"):
                    try:
                        csv_str = doc_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        csv_str = doc_bytes.decode("latin-1", errors="ignore")
                    count = catalog_service.load_from_csv(csv_str, source_name=doc_name)
                elif fname.endswith(".pdf"):
                    count = await catalog_service.load_from_pdf_bytes(doc_bytes, filename=doc_name)

                if count > 0:
                    doc_reply = (
                        f"¡Recibí tu lista *{doc_name}*, {safe_name}! 📁\n\n"
                        f"Ya procesé y sincronicé *{count} productos* en el catálogo. "
                        f"Ya podés consultarme precios o hacerme pedidos sobre cualquiera de estos artículos."
                    )
                    history.append({"sender": "ai", "text": doc_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                    prospect.conversation_history = json.dumps(history, ensure_ascii=False)
                    prospect.updated_at = datetime.now(timezone.utc)
                    db.commit()

                    # Alert the boss (Javier)
                    if settings.WHATSAPP_ALERT_PHONE:
                        boss_alert = (
                            f"🔔 *Nuevo catálogo recibido de cliente*\n\n"
                            f"• *Cliente:* {prospect.name} ({prospect.contact_name or 'Titular'})\n"
                            f"• *Teléfono:* {prospect.phone}\n"
                            f"• *Archivo:* `{doc_name}`\n"
                            f"• *Artículos cargados:* {count}\n\n"
                            f"Sofía ya actualizó el catálogo activo automáticamente."
                        )
                        asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=boss_alert))

                    await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=doc_reply)
                    return {"status": "success", "action": "prospect_catalog_loaded", "count": count, "reply": doc_reply}
                else:
                    doc_reply = f"Recibí el archivo `{doc_name}`, pero no pude extraer listas de precios automáticas. Verificá que contenga texto legible o tablas de productos."
                    history.append({"sender": "ai", "text": doc_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                    prospect.conversation_history = json.dumps(history, ensure_ascii=False)
                    prospect.updated_at = datetime.now(timezone.utc)
                    db.commit()
                    await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=doc_reply)
                    return {"status": "success", "action": "prospect_catalog_error", "reply": doc_reply}

    # 0.6 Incoming Supplier Messages: Price Updates or Registration Acknowledgments
    if is_supplier_sender and message:
        # Check if supplier has an unanswered inquiry or active disambiguation from any merchant
        has_pending_inquiry = False
        for s_rec in (supplier_records or [prospect]):
            if s_rec.notes:
                try:
                    meta_n_check = json.loads(s_rec.notes)
                    if isinstance(meta_n_check, dict):
                        if (meta_n_check.get("last_inquiry") and not meta_n_check.get("last_inquiry", {}).get("replied")) or meta_n_check.get("pending_disambiguation"):
                            has_pending_inquiry = True
                            break
                except Exception:
                    pass

        # A. Acknowledgment of presentation ("Agendado", "Recibido", "Listo", etc.)
        if not has_pending_inquiry and clean_msg_lower in [
            "agendado", "recibido", "agendada", "recibida", "listo", "dale", "ok", "buenisimo", "buenísimo",
            "perfecto", "agendados", "recibidos", "ya te agende", "ya te agendé", "agendado gracias", "recibido gracias"
        ]:
            sup_contact = brain.sanitize_contact_first_name(prospect.contact_name) or "amigo"
            ack_reply = (
                f"¡Muchas gracias, {sup_contact}! 🙌✨\n\n"
                f"Apenas tus comercios clientes tengan lista su reposición, te paso los pedidos por acá detallados con códigos y en PDF para facilitarte la carga.\n\n"
                f"💡 Si tenés aumentos o cambios de lista vigentes, podés enviármelos por acá en cualquier momento (en archivo o simplemente escribiéndome qué sube). Se actualizarán automáticamente para todos tus clientes que usan Sofía. ¡Que tengas una excelente jornada! 📦"
            )

            # Record in all supplier records
            for s_rec in (supplier_records or [prospect]):
                try:
                    h = json.loads(s_rec.conversation_history or "[]")
                except Exception:
                    h = []
                h.append({"sender": "ai", "text": ack_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                s_rec.conversation_history = json.dumps(h, ensure_ascii=False)
                s_rec.updated_at = datetime.now(timezone.utc)
            db.commit()

            # Alert ALL linked merchants and boss that supplier confirmed registration
            sup_biz = prospect.name or "Proveedor"
            alert_ack = (
                f"✅ *¡PROVEEDOR CONFIRMÓ RECEPCIÓN!* 📦\n\n"
                f"• *Proveedor:* {sup_biz}\n"
                f"• *Contacto:* {prospect.contact_name or 'Titular'}\n"
                f"• *Respuesta:* _«{message.strip()}»_\n\n"
                f"Sofía ya quedó agendada en su WhatsApp para pasarle los pedidos de tu comercio."
            )
            for m_phone in linked_merchants:
                if m_phone and m_phone != clean_phone:
                    asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=m_phone, text=alert_ack))
            if settings.WHATSAPP_ALERT_PHONE and settings.WHATSAPP_ALERT_PHONE != clean_phone and settings.WHATSAPP_ALERT_PHONE not in linked_merchants:
                asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=alert_ack))

            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=ack_reply)
            return {"status": "success", "action": "supplier_acknowledged", "reply": ack_reply}

        # B. Informal Free-Text Price Update from Supplier
        is_general_price_broadcast = any(k in clean_msg_lower for k in [
            "aumento general", "sube todo", "aumenta todo", "aumento de", "suba de", "nueva lista",
            "nuevos precios para todos", "aumentaron todos", "lista de precios actualizada",
            "cambio de precios", "cambio de lista", "aumentos"
        ])
        if not has_pending_inquiry or is_general_price_broadcast:
            price_upd_data = await parse_supplier_price_update_text(message)
        else:
            price_upd_data = {"is_price_update": False}
        if price_upd_data.get("is_price_update") and price_upd_data.get("updates"):
            updates = price_upd_data["updates"]
            sup_contact = brain.sanitize_contact_first_name(prospect.contact_name) or "amigo"

            sup_bullets = []
            for u in updates:
                p_brand = u.get("product_or_brand", "").title()
                if u.get("type") == "percentage":
                    sup_bullets.append(f"• *{p_brand}:* +{u.get('value')}%")
                else:
                    v = u.get("value", 0)
                    v_str = f"${int(v):,}".replace(",", ".") if float(v).is_integer() else f"${v:,.2f}"
                    sup_bullets.append(f"• *{p_brand}:* {v_str}")

            bullet_text = "\n".join(sup_bullets)
            supplier_reply = (
                f"¡Entendido, {sup_contact}! 👍 Ya registré los aumentos informados:\n\n"
                f"{bullet_text}\n\n"
                f"Muchas gracias por el aviso. Ya quedó actualizado en los catálogos de tus comercios clientes que gestionan sus compras conmigo para sus próximos pedidos de reposición. 📋📦"
            )

            for s_rec in (supplier_records or [prospect]):
                try:
                    h = json.loads(s_rec.conversation_history or "[]")
                except Exception:
                    h = []
                h.append({"sender": "ai", "text": supplier_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                s_rec.conversation_history = json.dumps(h, ensure_ascii=False)
                s_rec.updated_at = datetime.now(timezone.utc)
            db.commit()

            # Broadcast updates to ALL linked merchants
            target_merchants = list(linked_merchants) if linked_merchants else [None]
            for m_phone in target_merchants:
                modified = catalog_service.process_supplier_price_updates(
                    updates,
                    supplier_name=prospect.name,
                    merchant_phone=m_phone,
                    db=db
                )

                merchant_lines = []
                if modified:
                    for m in modified:
                        m_name = m["product"]
                        m_old = f"${int(m['old_price']):,}".replace(",", ".") if m['old_price'] > 0 else "Nuevo"
                        m_new = f"${int(m['new_price']):,}".replace(",", ".")
                        pct_str = f" (+{m['percentage']}%)" if m.get('percentage') else ""
                        merchant_lines.append(f"• *{m_name}:* {m_old} ➔ *{m_new}*{pct_str}")
                else:
                    merchant_lines = sup_bullets

                merchant_alert = (
                    f"🔔 *AVISO DE AUMENTO DE TU PROVEEDOR* 📈\n\n"
                    f"🏢 *Proveedor:* {prospect.name} (+{clean_phone})\n"
                    f"Acaba de informar actualizaciones de precios por WhatsApp:\n\n"
                    f"{chr(10).join(merchant_lines)}\n\n"
                    f"💡 *Sofía ya actualizó los costos en tu catálogo para que no pierdas margen en tus próximas ventas y pedidos de reposición.*"
                )

                if m_phone and m_phone != clean_phone:
                    asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=m_phone, text=merchant_alert))

            if settings.WHATSAPP_ALERT_PHONE and settings.WHATSAPP_ALERT_PHONE != clean_phone and settings.WHATSAPP_ALERT_PHONE not in target_merchants:
                asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=merchant_alert))

            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=supplier_reply)
            return {"status": "success", "action": "supplier_price_updated", "reply": supplier_reply, "updates": updates}

        # C. Conversational Reply from Supplier (e.g. answering merchant inquiry, delivery dates, or stock queries)
        sup_contact = brain.sanitize_contact_first_name(prospect.contact_name) or prospect.name or "Proveedor"
        sup_biz = prospect.name or "Distribuidor"

        # -------------------------------------------------------------------------
        # SUB-CASE C0: Supplier is answering an active disambiguation prompt
        # -------------------------------------------------------------------------
        active_disam = None
        for s_rec in (supplier_records or [prospect]):
            if s_rec.notes:
                try:
                    m_dict = json.loads(s_rec.notes)
                    if isinstance(m_dict, dict) and m_dict.get("pending_disambiguation"):
                        active_disam = m_dict.get("pending_disambiguation")
                        break
                except Exception:
                    pass

        if active_disam and isinstance(active_disam, dict) and active_disam.get("options"):
            options = active_disam.get("options", [])
            selected_option = None
            clean_ans = clean_msg_lower.strip()

            # 1. Match by numeric choice (e.g. "1", "el 1", "opcion 1", "1, si tenemos...")
            num_match = re.search(r'\b([1-9])\b', clean_ans)
            if num_match:
                idx = int(num_match.group(1))
                for opt in options:
                    if opt.get("num") == idx:
                        selected_option = opt
                        break

            # 2. Match by business name or owner keyword
            if not selected_option:
                for opt in options:
                    b_words = [w for w in re.split(r'[\s\-_\/]+', opt.get("merchant_biz", "").lower())
                               if len(w) >= 4 and w not in ["ferreteria", "ferretería", "distribuidora", "corralon", "corralón", "almacen", "almacén", "kiosco", "comercio", "supermercado"]]
                    owner_word = (opt.get("merchant_owner") or "").lower().strip()
                    if (owner_word and len(owner_word) >= 3 and owner_word in clean_ans) or any(w in clean_ans for w in b_words):
                        selected_option = opt
                        break

            if selected_option:
                target_merchant_phone = selected_option.get("merchant_phone")
                target_biz_name = selected_option.get("merchant_biz", "tu comercio")
                target_inquiry_text = selected_option.get("inquiry", "")

                stored_msg = active_disam.get("supplier_message", "")
                extra_msg = re.sub(r'^(?:opci[oó]n\s+|el\s+)?\b[1-9]\b[:,\-\s]*', '', message.strip(), flags=re.IGNORECASE).strip()
                if len(extra_msg) >= 4 and extra_msg.lower() not in [o.get("merchant_biz", "").lower() for o in options]:
                    relayed_content = extra_msg
                else:
                    relayed_content = stored_msg or message.strip()

                relayed_content = re.sub(r'\[En respuesta a:[^\]]+\]', '', relayed_content).strip()

                # Mark inquiry as replied and clear pending_disambiguation in all supplier records
                for s_rec in (supplier_records or [prospect]):
                    if s_rec.notes:
                        try:
                            n_dict = json.loads(s_rec.notes)
                            if isinstance(n_dict, dict):
                                if "pending_disambiguation" in n_dict:
                                    del n_dict["pending_disambiguation"]
                                inq = n_dict.get("last_inquiry")
                                if inq and (s_rec.merchant_phone == target_merchant_phone or inq.get("merchant_phone") == target_merchant_phone):
                                    inq["replied"] = True
                                    n_dict["last_inquiry"] = inq
                                s_rec.notes = json.dumps(n_dict, ensure_ascii=False)
                                s_rec.updated_at = datetime.now(timezone.utc)
                        except Exception:
                            pass
                db.commit()

                merchant_reply = (
                    f"📩 *RESPUESTA DE TU PROVEEDOR* 💬✨\n\n"
                    f"🏢 *Proveedor:* {sup_biz} ({sup_contact})\n"
                )
                if target_inquiry_text:
                    merchant_reply += f"❓ *Tu consulta fue:* _«{target_inquiry_text}»_\n\n"
                merchant_reply += (
                    f"💬 *Respondió:*\n"
                    f"_«{relayed_content}»_\n\n"
                    f"💡 *Si querés responderle o hacerle otra consulta, decime:*\n"
                    f"_«Sofi, decile a {sup_contact} que [tu mensaje]»_"
                )

                sup_ack_reply = (
                    f"¡Muchas gracias, {sup_contact}! 👍 Ya le transmití tu respuesta al comercio (*{target_biz_name}*)."
                )

                if target_merchant_phone and target_merchant_phone != clean_phone:
                    asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=target_merchant_phone, text=merchant_reply))
                if settings.WHATSAPP_ALERT_PHONE and settings.WHATSAPP_ALERT_PHONE != clean_phone and settings.WHATSAPP_ALERT_PHONE != target_merchant_phone:
                    asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=merchant_reply))

                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=sup_ack_reply)
                return {
                    "status": "success",
                    "action": "supplier_reply_relayed",
                    "reply": sup_ack_reply,
                    "merchant_phone": target_merchant_phone,
                    "disambiguated": True
                }
            else:
                opt_preview = "\n".join([f"{o['num']}️⃣ *{o['merchant_biz']}*" for o in options])
                desempate_remind = (
                    f"¡Hola {sup_contact}! Para no confundir los comercios, por favor indicame el número de opción:\n\n"
                    f"{opt_preview}\n\n"
                    f"👉 Respondé simplemente *1* o *2* (o el nombre del negocio)."
                )
                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=desempate_remind)
                return {
                    "status": "success",
                    "action": "supplier_disambiguation_reminded",
                    "reply": desempate_remind
                }

        # -------------------------------------------------------------------------
        # SUB-CASE C1: Normal Incoming Supplier Response (Triple Blindaje en Cascada)
        # -------------------------------------------------------------------------
        # Collect all active unanswered inquiries
        pending_inquiries = []
        for s_rec in (supplier_records or [prospect]):
            if s_rec.notes:
                try:
                    meta_n = json.loads(s_rec.notes)
                    if isinstance(meta_n, dict):
                        inq = meta_n.get("last_inquiry")
                        if inq and not inq.get("replied"):
                            pending_inquiries.append({
                                "s_rec": s_rec,
                                "meta_n": meta_n,
                                "inquiry": inq,
                                "merchant_phone": s_rec.merchant_phone or inq.get("merchant_phone"),
                                "merchant_biz": inq.get("merchant_biz") or s_rec.name or "Comercio",
                                "merchant_owner": inq.get("merchant_owner") or ""
                            })
                except Exception:
                    pass

        target_inquiry = None

        # 🛡️ CAPA 1: Detección por Contexto Citado (Swipe / Reply)
        quoted_candidate = quoted_context or ""
        if not quoted_candidate and "[En respuesta a:" in message:
            m_q = re.search(r'\[En respuesta a:\s*"([^"]+)"\]', message)
            if m_q:
                quoted_candidate = m_q.group(1)

        if quoted_candidate and pending_inquiries:
            q_lower = quoted_candidate.lower().strip()
            for p_inq in pending_inquiries:
                inq_body = (p_inq["inquiry"].get("inquiry") or "").lower()
                b_name = p_inq["merchant_biz"].lower()
                o_name = p_inq["merchant_owner"].lower()
                if (inq_body and (inq_body in q_lower or q_lower in inq_body)) or \
                   (b_name and b_name in q_lower) or \
                   (o_name and len(o_name) >= 3 and o_name in q_lower):
                    target_inquiry = p_inq
                    break
                inq_words = [w for w in re.split(r'\W+', inq_body) if len(w) >= 4]
                if inq_words and sum(1 for w in inq_words if w in q_lower) >= max(1, len(inq_words) // 2):
                    target_inquiry = p_inq
                    break

        # 🛡️ CAPA 2: Detección por mención explícita del comercio o dueño en el texto / audio
        if not target_inquiry and pending_inquiries:
            matched_by_mention = []
            for p_inq in pending_inquiries:
                b_tokens = [w for w in re.split(r'[\s\-_\/]+', p_inq["merchant_biz"].lower())
                            if len(w) >= 4 and w not in ["ferreteria", "ferretería", "distribuidora", "corralon", "corralón", "almacen", "almacén", "kiosco", "comercio", "supermercado"]]
                o_name = (p_inq["merchant_owner"] or "").lower().strip()
                if any(t in clean_msg_lower for t in b_tokens) or (o_name and len(o_name) >= 3 and o_name in clean_msg_lower):
                    matched_by_mention.append(p_inq)
            if len(matched_by_mention) == 1:
                target_inquiry = matched_by_mention[0]

        # 🛡️ CAPA 3: Desempate Preventivo Anti-Colisión
        if not target_inquiry:
            if len(pending_inquiries) == 1:
                # Sin colisión: hay exactamente una consulta abierta
                target_inquiry = pending_inquiries[0]
            elif len(pending_inquiries) >= 2:
                # 🛑 ¡FRENO PREVENTIVO! Hay 2 o más consultas abiertas y no citó ni nombró a nadie
                options = []
                opt_lines = []
                for idx, p_inq in enumerate(pending_inquiries[:5], 1):
                    b_name = p_inq["merchant_biz"]
                    q_text = p_inq["inquiry"].get("inquiry", "")
                    if len(q_text) > 60:
                        q_text = q_text[:57] + "..."
                    options.append({
                        "num": idx,
                        "merchant_phone": p_inq["merchant_phone"],
                        "merchant_biz": b_name,
                        "inquiry": q_text,
                        "s_rec_id": p_inq["s_rec"].id
                    })
                    num_emoji = f"{idx}️⃣"
                    opt_lines.append(f"{num_emoji} *{b_name}:* _«{q_text}»_")

                clean_user_msg = re.sub(r'\[En respuesta a:[^\]]+\]', '', message).strip()
                disam_payload = {
                    "supplier_message": clean_user_msg,
                    "options": options,
                    "created_at": datetime.now(timezone.utc).isoformat()
                }
                for s_rec in (supplier_records or [prospect]):
                    try:
                        n_dict = json.loads(s_rec.notes or "{}") if s_rec.notes and s_rec.notes.startswith("{") else {}
                        n_dict["pending_disambiguation"] = disam_payload
                        s_rec.notes = json.dumps(n_dict, ensure_ascii=False)
                    except Exception:
                        pass
                db.commit()

                desempate_reply = (
                    f"🤔 *¡Hola {sup_contact}!* Tengo consultas pendientes de distintos comercios:\n\n"
                    + "\n\n".join(opt_lines) + "\n\n"
                    f"👉 *¿Para cuál de ellos es tu respuesta?*\n"
                    f"Respondé con el número (*1* o *2*) o el nombre del negocio así se la paso en el acto."
                )
                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=desempate_reply)
                return {
                    "status": "success",
                    "action": "supplier_disambiguation_requested",
                    "reply": desempate_reply,
                    "options_count": len(options)
                }

        # Resolution for target_inquiry (or fallback if 0 pending inquiries)
        inquiry_merchant = target_inquiry["merchant_phone"] if target_inquiry else None
        target_s_rec = target_inquiry["s_rec"] if target_inquiry else None
        last_inquiry = target_inquiry["inquiry"] if target_inquiry else None

        clean_relayed_text = re.sub(r'\[En respuesta a:[^\]]+\]', '', message).strip()

        merchant_reply = (
            f"📩 *RESPUESTA DE TU PROVEEDOR* 💬✨\n\n"
            f"🏢 *Proveedor:* {sup_biz} ({sup_contact})\n"
        )
        if last_inquiry and last_inquiry.get("inquiry"):
            merchant_reply += f"❓ *Tu consulta fue:* _«{last_inquiry['inquiry']}»_\n\n"
        merchant_reply += (
            f"💬 *Respondió:*\n"
            f"_«{clean_relayed_text}»_\n\n"
            f"💡 *Si querés responderle o hacerle otra consulta, decime:*\n"
            f"_«Sofi, decile a {sup_contact} que [tu mensaje]»_"
        )

        sup_ack_biz = (target_inquiry.get("merchant_biz") if target_inquiry else None)
        if sup_ack_biz:
            sup_ack_reply = f"¡Muchas gracias, {sup_contact}! 👍 Ya le transmití tu respuesta al comercio (*{sup_ack_biz}*)."
        else:
            sup_ack_reply = f"¡Muchas gracias, {sup_contact}! 👍 Ya le transmití tu respuesta al comercio."

        if last_inquiry and target_s_rec:
            last_inquiry["replied"] = True
            try:
                meta_n = json.loads(target_s_rec.notes)
                meta_n["last_inquiry"] = last_inquiry
                target_s_rec.notes = json.dumps(meta_n, ensure_ascii=False)
                target_s_rec.updated_at = datetime.now(timezone.utc)
                db.commit()
            except Exception:
                pass

        for s_rec in (supplier_records or [prospect]):
            try:
                h = json.loads(s_rec.conversation_history or "[]")
            except Exception:
                h = []
            h.append({"sender": "ai", "text": sup_ack_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
            s_rec.conversation_history = json.dumps(h, ensure_ascii=False)
            s_rec.updated_at = datetime.now(timezone.utc)
        db.commit()

        recipients = [inquiry_merchant] if inquiry_merchant else list(linked_merchants)
        for r_phone in recipients:
            if r_phone and r_phone != clean_phone:
                asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=r_phone, text=merchant_reply))

        if settings.WHATSAPP_ALERT_PHONE and settings.WHATSAPP_ALERT_PHONE != clean_phone and settings.WHATSAPP_ALERT_PHONE not in recipients:
            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=merchant_reply))

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=sup_ack_reply)
        return {"status": "success", "action": "supplier_reply_relayed", "reply": sup_ack_reply, "merchant_phone": inquiry_merchant}

    # 0.8 Merchant / Boss Directives from Client (e.g. dispatching orders to suppliers or managing baskets)
    merchant_dispatch_triggers = [
        "mandale el pedido a", "mandar pedido a", "pasar pedido a", "enviar pedido a",
        "mandale el pedido", "mandar el pedido", "mandá el pedido", "mandar pedido",
        "enviá el pedido", "enviale el pedido", "enviar el pedido", "enviar pedido",
        "pasale el pedido", "pasá el pedido", "pasar el pedido", "pasar pedido",
        "despachá el pedido", "despachale el pedido", "despachar pedido", "despachar el pedido",
        "hacé el pedido", "hacele el pedido", "hacer el pedido", "hacer pedido",
        "cerrá el pedido", "cerrale el pedido", "cerrar el pedido", "cerrar pedido",
        "mandale la orden", "enviá la orden", "enviar orden", "mandar orden",
        "mandale los faltantes", "pasale los faltantes", "enviá los faltantes", "mandar faltantes",
        "mandá lo que anotamos", "mandale lo que anotamos", "pasale lo que anotamos", "enviá lo que anotamos",
        "mandale a", "mandá a", "hacele el pedido a", "hacé el pedido a",
        "despachar pedido a", "despachale a", "pasale el pedido a", "enviá el pedido a",
        "enviar a la distribuidora", "mandar a la distribuidora", "pasale a", "enviale a", "envíale a",
        "mandale para", "enviá para", "mandá para", "despachá para", "despachale para", "pasale para",
        "anota para", "anotame para", "anotá para", "anotale a", "anotá a", "anota a",
        "cargale a", "cargá para", "sumale a", "sumá para", "agregale a", "agregá para",
        "pedidos a proveedores", "pedidos pendientes", "que pedidos tengo", "qué pedidos tengo", "ver canasta",
        "que tengo para pedir", "qué tengo para pedir", "que le tengo anotado", "qué le tengo anotado",
        "que tengo anotado", "qué tengo anotado", "que falta", "qué falta", "canasta", "canastas",
        "resumen", "mi resumen", "resumen de pedidos", "resumen pedidos", "ver resumen"
    ]
    merchant_supplier_triggers = [
        "agendá al proveedor", "agenda al proveedor", "agendar proveedor", "agendá a", "agenda a", "agendar a",
        "anotá al proveedor", "anota al proveedor", "anotar proveedor", "guardá al proveedor", "guarda al proveedor",
        "guardar proveedor", "nuevo proveedor", "proveedor nuevo", "el proveedor es", "el proveedor de",
        "agendá al viajante", "agenda al viajante", "agendar viajante", "anotá al viajante", "anota al viajante",
        "agendá al preventista", "agenda al preventista", "agendar preventista", "anotá al preventista", "anota al preventista", "guardá al preventista",
        "agendá al corredor", "agenda al corredor", "agendar corredor", "anotá al corredor", "anota al corredor", "guardá al corredor",
        "agendá al distribuidor", "agenda al distribuidor", "agendar distribuidor",
        "agendá a la distribuidora", "agenda a la distribuidora", "guardá la distribuidora", "guardar distribuidora",
        "eliminar proveedor", "borrar proveedor", "dar de baja proveedor", "eliminar al proveedor", "borrar al proveedor",
        "eliminar distribuidora", "borrar distribuidora", "eliminar preventista", "borrar preventista", "dar de baja preventista",
        "eliminar viajante", "borrar viajante", "proveedores", "mis proveedores", "ver proveedores",
        "lista de proveedores", "quienes son mis proveedores",
        "cambió de número", "cambio de numero", "cambió el número", "cambio el numero", "cambió de número al",
        "cambió de teléfono", "cambio de telefono", "cambió de whatsapp", "cambio de whatsapp",
        "nuevo número", "nuevo numero", "nuevo teléfono", "nuevo whatsapp", "actualizar teléfono", "actualizar telefono",
        "actualizar número", "actualizar numero", "actualizá el número", "actualiza el numero"
    ]
    merchant_client_triggers = [
        "eliminar comercio", "borrar comercio", "dar de baja comercio", "eliminar al comercio",
        "eliminar cliente", "borrar cliente", "dar de baja cliente", "eliminar al cliente",
        "dar de baja mi comercio", "eliminar mi comercio", "borrar mi comercio", "dar de baja mi negocio"
    ]
    merchant_inquiry_triggers = [
        "preguntale a", "preguntale al", "preguntale a la", "pregúntale a", "pregúntale al", "pregúntale a la",
        "consultale a", "consultale al", "consultale a la", "consúltale a", "consúltale al", "consúltale a la",
        "decile a", "decile al", "decile a la", "décile a", "dile a",
        "escribile a", "escribile al", "escribile a la", "escríbile a", "escríbele a",
        "avisale a", "avisale al", "avisale a la", "avísale a",
        "preguntar a", "consultar a", "decirle a", "escribirle a", "avisarle a",
        "mandale un mensaje a", "mandale mensaje a", "enviá un mensaje a", "enviale un mensaje a",
        "mandale a decir a"
    ]
    merchant_employee_triggers = [
        "empleado", "empleados", "mis empleados", "ver empleados", "listar empleados", "lista de empleados",
        "agregar empleado", "agregá empleado", "agrega empleado", "nuevo empleado", "alta empleado", "dar de alta empleado",
        "autorizar empleado", "autorizá a", "autoriza a", "autorizar a", "habilitar a", "habilitá a",
        "permiso a", "permiso para", "desautorizar", "desautorizá", "quitar permiso", "quitale el permiso",
        "eliminar empleado", "borrar empleado", "dar de baja empleado", "mi equipo", "equipo de trabajo",
        "quienes pueden pedir", "quiénes pueden pedir"
    ]
    is_merchant_action = (
        any(k in clean_msg_lower for k in merchant_dispatch_triggers + merchant_supplier_triggers + merchant_client_triggers + merchant_inquiry_triggers + merchant_employee_triggers)
        or (any(w in clean_msg_lower for w in ["proveedor", "distribuidora", "distribuidor", "viajante", "preventista", "corredor"]) and any(k in clean_msg_lower for k in ["agend", "anot", "guard", "telefono", "teléfono", "celular", "es el", "al ", "cambi", "nuevo", "actualiz"]))
        or (any(v in clean_msg_lower for v in ["mand", "envi", "pas", "despach", "cerr", "hac"]) and any(n in clean_msg_lower for n in ["pedido", "orden", "remito", "faltante"]))
        or (any(q in clean_msg_lower for q in ["pregunt", "consult", "decil", "escrib", "avis"]) and any(s in clean_msg_lower for s in ["proveedor", "distribuidora", "distribuidor", "viajante", "preventista", "corredor", "al ", "a la "]))
        or (any(e in clean_msg_lower for e in ["emplead", "repositor", "encargad"]) and any(a in clean_msg_lower for a in ["agreg", "alt", "autoriz", "habilit", "permis", "quit", "borr", "elimin"]))
        or (any(c in clean_msg_lower for c in ["comercio", "cliente", "negocio"]) and any(b in clean_msg_lower for b in ["elimin", "borr", "baja"]))
    )
    if is_merchant_action:
        handled_b, reply_b, action_b = await process_boss_message(
            db=db,
            sender_phone=clean_phone,
            text=message,
            conversation_history=history
        )
        if handled_b and not (action_b or "").startswith("boss_"):
            history.append({"sender": "ai", "text": reply_b, "timestamp": datetime.now(timezone.utc).isoformat()})
            prospect.conversation_history = json.dumps(history, ensure_ascii=False)
            prospect.updated_at = datetime.now(timezone.utc)
            db.commit()
            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=reply_b)
            return {"status": "success", "action": action_b, "reply": reply_b}

    # 1. Check if prospect is confirming an existing pending order
    is_confirming_order = False
    pending_order = None
    if prospect.notes:
        try:
            notes_dict = json.loads(prospect.notes)
            if isinstance(notes_dict, dict) and notes_dict.get("type") == "PEDIDO_PENDIENTE":
                if is_order_confirmation(message):
                    is_confirming_order = True
                    pending_order = notes_dict
        except Exception:
            pass

    if is_confirming_order and pending_order:
        class DummyItem:
            def __init__(self, name, presentation, qty, subtotal):
                self.product = type("P", (), {
                    "name": name,
                    "presentation": presentation,
                    "formatted_price": lambda: f"${int(subtotal/qty):,}".replace(",", ".") if qty > 0 else "$0"
                })()
                self.quantity = qty
                self.formatted_subtotal = lambda: f"${int(subtotal):,}".replace(",", ".")
                self.in_stock = True

        class DummyDraft:
            def __init__(self, items, total_str):
                self.items = items
                self.formatted_total = lambda: total_str

        dummy_items = [
            DummyItem(it["name"], it.get("presentation", "Unidad"), it["qty"], it.get("subtotal", 0))
            for it in pending_order.get("items", [])
        ]
        dummy_draft = DummyDraft(dummy_items, pending_order.get("total_str", "$0"))

        prospect.status = "order_confirmed"
        prospect.meeting_details = f"Pedido: {pending_order.get('total_str', '')}"
        prospect.notes = json.dumps({
            "type": "PEDIDO_CONFIRMADO",
            "items": pending_order.get("items", []),
            "total_str": pending_order.get("total_str", "")
        })

        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        contact_str = f" {safe_name}" if safe_name else ""
        order_confirmed_reply = (
            f"¡Excelente{contact_str}! Tu pedido ya fue ingresado a depósito para preparar el despacho. "
            f"En breve te avisamos cuando salga el camión de reparto. ¡Muchas gracias!"
        )

        history.append({"sender": "ai", "text": order_confirmed_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        asyncio.create_task(whatsapp.notify_owner_order_confirmed(
            client_name=prospect.name,
            contact_name=prospect.contact_name,
            phone=prospect.phone,
            city=prospect.city,
            order_draft=dummy_draft
        ))

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=order_confirmed_reply)
        return {
            "status": "success",
            "order_confirmed": True,
            "reply": order_confirmed_reply,
            "meeting_confirmed": False
        }

    # Check if a non-distributor live demo is currently active (e.g. consultorio, veterinaria, gym, taller)
    from app.services.live_demo import live_demo_service
    active_demo = live_demo_service.get_active_demo()
    is_non_distribuidora_demo = bool(active_demo and active_demo != "distribuidora")
    is_b2b_service_inquiry = any(k in clean_msg_lower for k in [
        "abono", "servicio", "software", "sistema", "agencia", "anuncio", "publicidad",
        "automatiz", "inteligencia artificial", "consultorio", "gimnasio", "gym",
        "veterinaria", "taller", "cancha", "canchas", "paciente", "cuanto sale el servicio",
        "cuánto sale el servicio", "precio del abono", "costo del abono"
    ])

    # 1.8 Multi-supplier Price Comparison Inquiry from Client (e.g. "¿Quién tiene más barato el foco LED 9W?")
    is_comparison_query = any(k in clean_msg_lower for k in [
        "mas barato", "más barato", "vende mas barato", "vende más barato",
        "tiene mas barato", "tiene más barato", "quien tiene", "quién tiene",
        "comparame", "comparar precios", "comparativa", "mejor precio",
        "quien me deja mas barato", "quién me deja más barato", "quien vende mas barato", "quién vende más barato"
    ]) and not any(k in clean_msg_lower for k in ["servicio", "software", "agencia", "abono", "ia"])

    if not is_non_distribuidora_demo and (is_comparison_query or clean_msg_lower in ["1", "opcion 1", "opción 1", "1️⃣"]):
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        comp_target = message
        if clean_msg_lower in ["1", "opcion 1", "opción 1", "1️⃣"]:
            comp_target = "foco LED 9W" if "ferret" in (catalog_service.current_rubro or "").lower() else "aceite"

        effective_phone = prospect.parent_merchant_phone if (prospect and prospect.parent_merchant_phone) else clean_phone
        formatted_comp = catalog_service.format_price_comparison(comp_target, requester_name=safe_name, merchant_phone=effective_phone, db=db)
        if formatted_comp:
            history.append({"sender": "ai", "text": formatted_comp, "timestamp": datetime.now(timezone.utc).isoformat()})
            prospect.conversation_history = json.dumps(history, ensure_ascii=False)
            prospect.updated_at = datetime.now(timezone.utc)
            db.commit()

            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=formatted_comp)
            return {
                "status": "success",
                "price_comparison": True,
                "reply": formatted_comp,
                "meeting_confirmed": False
            }

    # 1.9 Weekly Price Increases / Market Fluctuations (e.g. "¿Qué productos me aumentaron esta semana?")
    is_increase_query = any(k in clean_msg_lower for k in [
        "aumento", "aumentó", "aumentos", "aumentaron", "que aumento", "qué aumentó",
        "que productos me aumentaron", "qué productos me aumentaron", "subieron los precios",
        "variaciones de precio", "cambios de precio", "que subio", "qué subió"
    ]) and not any(k in clean_msg_lower for k in ["servicio", "software", "agencia", "abono", "ia"])

    if not is_non_distribuidora_demo and (is_increase_query or clean_msg_lower in ["3", "opcion 3", "opción 3", "3️⃣"]):
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        effective_phone = prospect.parent_merchant_phone if (prospect and prospect.parent_merchant_phone) else clean_phone
        weekly_summary = catalog_service.get_weekly_price_changes(requester_name=safe_name, merchant_phone=effective_phone, db=db)
        history.append({"sender": "ai", "text": weekly_summary, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=weekly_summary)
        return {
            "status": "success",
            "price_increases": True,
            "reply": weekly_summary,
            "meeting_confirmed": False
        }

    # 1.91 Instructions on loading/forwarding supplier catalogs (Option 4)
    if not is_non_distribuidora_demo and (clean_msg_lower in ["4", "opcion 4", "opción 4", "4️⃣"] or (
        any(k in clean_msg_lower for k in ["cargar lista", "como cargo", "cómo cargo", "mandar lista", "enviar lista", "subir lista"])
        and not any(k in clean_msg_lower for k in ["servicio", "software", "agencia", "abono", "ia"])
    )):
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        greeting = f"¡Hola {safe_name}! " if safe_name else "¡Hola! "
        catalog_instructions = (
            f"{greeting}📁 *CÓMO CARGAR LISTAS DE PROVEEDORES*\n\n"
            f"Para sincronizar tus proveedores en mi memoria, solo tenés que reenviarme por este mismo chat de WhatsApp cualquier archivo en *PDF o Excel (.xlsx / .csv)* que te manden tus viajantes o distribuidores.\n\n"
            f"⚡ *En segundos:* leo las tablas, extraigo los precios actualizados y los comparo automáticamente contra tus otros distribuidores para avisarte siempre quién te deja cada artículo más barato."
        )
        history.append({"sender": "ai", "text": catalog_instructions, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=catalog_instructions)
        return {
            "status": "success",
            "catalog_instructions": True,
            "reply": catalog_instructions,
            "meeting_confirmed": False
        }

    # 1.92 Registered Suppliers Inquiry (Option 5: e.g. "¿Qué proveedores tengo registrados?")
    is_suppliers_query = any(k in clean_msg_lower for k in [
        "que proveedores", "qué proveedores", "mis proveedores", "cuales proveedores", "cuáles proveedores",
        "proveedores registrados", "lista de proveedores", "distribuidores registrados", "proveedores"
    ]) and not any(k in clean_msg_lower for k in ["servicio", "software", "agencia", "abono", "ia"])

    if is_suppliers_query or clean_msg_lower in ["5", "opcion 5", "opción 5", "5️⃣"]:
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        effective_phone = prospect.parent_merchant_phone if (prospect and prospect.parent_merchant_phone) else clean_phone
        sup_summary = catalog_service.get_registered_suppliers_summary(requester_name=safe_name, merchant_phone=effective_phone, db=db)
        history.append({"sender": "ai", "text": sup_summary, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=sup_summary)
        return {
            "status": "success",
            "suppliers_summary": True,
            "reply": sup_summary,
            "meeting_confirmed": False
        }

    # 1.93 Register Supplier Guidance (Option 6: e.g. "cómo agendo un proveedor" or "6")
    is_sup_reg_guide = (
        clean_msg_lower in ["6", "opcion 6", "opción 6", "6️⃣"]
        or any(k in clean_msg_lower for k in ["como agendo un proveedor", "cómo agendo un proveedor", "como cargo un proveedor", "cómo cargo un proveedor", "agregar proveedor"])
    )
    if is_sup_reg_guide:
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        greeting = f"¡Hola {safe_name}! " if safe_name else "¡Hola! "
        reg_guide_reply = (
            f"{greeting}🤝 *CÓMO AGENDAR PROVEEDORES NUEVOS*\n\n"
            f"Podés registrar a cualquier viajante o distribuidora de 2 formas súper fáciles:\n\n"
            f"1️⃣ *Dictámelo por audio o texto:*\n"
            f"👉 _«Sofi, agendá a Carlos de Distribuidora El Progreso al 343 453-6447»_\n\n"
            f"2️⃣ *O compartime su contacto de WhatsApp:*\n"
            f"👉 Tocás el clip 📎 ➔ *Contacto* y me lo mandás directamente.\n\n"
            f"⚡ *¿Qué hago yo al instante?* Le escribo un WhatsApp presentándome de parte tuya, le pido que me agende y le solicito su lista de precios vigente en PDF o Excel para que tengas los costos actualizados desde el día 1."
        )
        history.append({"sender": "ai", "text": reg_guide_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=reg_guide_reply)
        return {
            "status": "success",
            "supplier_reg_guide": True,
            "reply": reg_guide_reply,
            "meeting_confirmed": False
        }

    # 1.94 Client User Guide / Manual (`manual`, `guia`, `instructivo`, `modo de uso`)
    manual_triggers = [
        "manual", "guia", "guía", "instructivo", "modo de uso", "manual de uso",
        "como se usa", "cómo se usa", "ayuda", "comandos", "opciones",
        "que podes hacer", "qué podés hacer", "que podés hacer", "que hace sofia", "qué hace sofía"
    ]
    if any(clean_msg_lower.strip() == k or clean_msg_lower.startswith(k + " ") for k in manual_triggers):
        from app.services.boss_mode import get_client_manual_text
        client_manual = get_client_manual_text()
        history.append({"sender": "ai", "text": client_manual, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=client_manual)
        return {
            "status": "success",
            "client_manual_sent": True,
            "reply": client_manual,
            "meeting_confirmed": False
        }

    # 1.945 Client FAQ & Commercial Security Guide (`dudas`, `faq`, `preguntas frecuentes`, `que pasa si`, `cómo funciona`)
    faq_triggers = [
        "dudas", "duda", "faq", "faqs", "preguntas frecuentes", "que pasa si", "qué pasa si",
        "como funciona", "cómo funciona", "detalles tecnicos", "detalles técnicos", "seguridad comercial",
        "garantias", "garantías"
    ]
    if any(clean_msg_lower.strip() == k or clean_msg_lower.startswith(k + " ") for k in faq_triggers):
        from app.services.boss_mode import get_client_faq_text
        client_faq = get_client_faq_text()
        history.append({"sender": "ai", "text": client_faq, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=client_faq)
        return {
            "status": "success",
            "client_faq_sent": True,
            "reply": client_faq,
            "meeting_confirmed": False
        }

    # 1.95 Guided Menu Repetition for newly onboarded client or employee greeting
    is_client_or_emp = (
        prospect.campaign in ["client_onboarding", "client_employee"]
        or bool(prospect.parent_merchant_phone)
    )
    if not is_non_distribuidora_demo and is_client_or_emp and clean_msg_lower in [
        "hola", "buenas", "buen dia", "buen día", "buenas tardes", "hola sofi", "hola sofia", "menu", "menú", "?"
    ]:
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name) or "amigo"
        b_name = prospect.name or "tu negocio"
        if prospect.parent_merchant_phone and db:
            owner_rec = db.query(Prospect).filter(
                (Prospect.phone == prospect.parent_merchant_phone) |
                (Prospect.phone == normalize_argentine_phone(prospect.parent_merchant_phone))
            ).first()
            if owner_rec and owner_rec.name:
                b_name = owner_rec.name
        is_ferret = "ferret" in (catalog_service.current_rubro or "").lower()
        commands_block = (
            "📌 *5 PALABRAS CLAVE QUE PODÉS ESCRIBIRME CUANDO QUIERAS:*\n"
            "📖 *manual* ➔ Te muestro la guía de uso completa y ejemplos de cómo pedirme cosas por audio o texto.\n"
            "🛡️ *dudas* ➔ Respuestas sobre aumentos, listas viejas o equivocadas de viajantes, privacidad y seguridad comercial.\n"
            "📊 *resumen* ➔ Te muestro todo lo que tenés anotado para pedirle a cada distribuidor y cuánto dinero te estás ahorrando.\n"
            "🏢 *proveedores* ➔ Te muestro la lista de tus distribuidores agendados con sus teléfonos y catálogos en memoria.\n"
            "👥 *empleados* ➔ Te muestro tu equipo de trabajo y permisos para despachar pedidos.\n\n"
        )
        if is_ferret:
            menu_reply = (
                f"¡Hola {safe_name}! 👋 Soy Sofía, tu asistente de compras en *{b_name}*.\n"
                f"Activé un catálogo de demostración con distribuidores de ferretería para que hagamos una prueba en vivo juntos.\n\n"
                f"🎯 *Podés mandarme un audio o texto probando cualquiera de estas opciones:*\n\n"
                f"1️⃣ _«Sofi, ¿quién tiene más barato el foco LED 9W?»_\n"
                f"2️⃣ _«Anotame 10 cajas de tornillos y 2 pinzas»_\n"
                f"3️⃣ _«¿Qué productos me aumentaron esta semana?»_\n"
                f"4️⃣ _Reenviame una lista de precios en PDF o Excel (¡si el viajante manda una lista equivocada, tus costos quedan 100% protegidos!)_ 🛡️\n"
                f"5️⃣ _«¿Qué proveedores tengo registrados?»_\n"
                f"6️⃣ _«Sofi, agendá a Carlos de Distribuidora El Progreso al 343...» (o «Carlos cambió de número al 343...»)_ 🆕\n"
                f"7️⃣ _Escribí «manual» para ver cómo usarme o «dudas» para preguntas frecuentes y seguridad comercial_\n"
                f"8️⃣ _«Sofi, preguntale a Pedro de Distribuidora Alem si el lunes hacen reparto»_ (¡Secretaria de compras!) 🆕\n"
                f"9️⃣ _«Sofi, agregá a Lucas como empleado al 343...»_ (¡Multiusuario para tu equipo!) 👥🆕\n\n"
                f"{commands_block}"
                f"¿Qué querés que revisemos primero?"
            )
        else:
            menu_reply = (
                f"¡Hola {safe_name}! 👋 Soy Sofía, tu asistente de compras en *{b_name}*.\n\n"
                f"🎯 *Podés mandarme un audio o texto probando cualquiera de estas opciones:*\n\n"
                f"1️⃣ _«Sofi, ¿quién tiene más barato el aceite de girasol?»_\n"
                f"2️⃣ _«Anotame 10 paquetes de harina y 5 cajas de galletitas»_\n"
                f"3️⃣ _«¿Qué productos me aumentaron esta semana?»_\n"
                f"4️⃣ _Reenviame una lista de precios en PDF o Excel (¡si el viajante manda una lista equivocada, tus costos quedan 100% protegidos!)_ 🛡️\n"
                f"5️⃣ _«¿Qué proveedores tengo registrados?»_\n"
                f"6️⃣ _«Sofi, agendá a Carlos de Distribuidora El Progreso al 343...» (o «Carlos cambió de número al 343...»)_ 🆕\n"
                f"7️⃣ _Escribí «manual» para ver cómo usarme o «dudas» para preguntas frecuentes y seguridad comercial_\n"
                f"8️⃣ _«Sofi, preguntale a Pedro de Distribuidora Alem si el lunes hacen reparto»_ (¡Secretaria de compras!) 🆕\n"
                f"9️⃣ _«Sofi, agregá a Lucas como empleado al 343...»_ (¡Multiusuario para tu equipo!) 👥🆕\n\n"
                f"{commands_block}"
                f"¿Qué querés que revisemos primero?"
            )
        history.append({"sender": "ai", "text": menu_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=menu_reply)
        return {
            "status": "success",
            "guided_menu": True,
            "reply": menu_reply,
            "meeting_confirmed": False
        }

    # 2. Check if customer wants to place a new order or consult product/stock
    analysis = None if (is_non_distribuidora_demo or is_b2b_service_inquiry) else await parse_order_or_inquiry_with_ai(message)
    if analysis and analysis.intent == "order":
        if analysis.draft.items:
            order_summary = format_order_summary_message(analysis.draft, prospect.contact_name)
            prospect.notes = json.dumps({
                "type": "PEDIDO_PENDIENTE",
                "items": [
                    {"name": it.product.name, "presentation": it.product.presentation, "qty": it.quantity, "subtotal": it.subtotal}
                    for it in analysis.draft.items if it.in_stock
                ],
                "total": analysis.draft.total,
                "total_str": analysis.draft.formatted_total()
            })
            history.append({"sender": "ai", "text": order_summary, "timestamp": datetime.now(timezone.utc).isoformat()})
            prospect.conversation_history = json.dumps(history, ensure_ascii=False)
            prospect.updated_at = datetime.now(timezone.utc)
            db.commit()

            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=order_summary)
            return {
                "status": "success",
                "order_draft": True,
                "reply": order_summary,
                "meeting_confirmed": False
            }
        elif analysis.draft.unmatched_queries:
            unmatched_str = ", ".join(f"*{q}*" for q in analysis.draft.unmatched_queries)
            unmatched_reply = (
                f"¡Hola! Disculpá, pero actualmente no trabajamos {unmatched_str} en nuestro catálogo de distribución "
                f"(manejamos líneas de alimentos, bebidas, lácteos y artículos de almacén).\n\n"
                f"💡 Si querés ver todos los artículos que tenemos disponibles para el reparto, "
                f"escribime 'mandame la lista' o consultame por productos puntuales."
            )
            history.append({"sender": "ai", "text": unmatched_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
            prospect.conversation_history = json.dumps(history, ensure_ascii=False)
            prospect.updated_at = datetime.now(timezone.utc)
            db.commit()

            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=unmatched_reply)
            return {
                "status": "success",
                "order_unmatched": True,
                "reply": unmatched_reply,
                "meeting_confirmed": False
            }
    elif analysis and analysis.intent == "product_inquiry":
        found_prods = [catalog_service.find_product_exact_or_best(q) for q in analysis.inquired_products]
        is_quote = any(p is not None for p in found_prods)
        inquiry_reply = build_product_inquiry_reply(analysis.inquired_products, contact_name=prospect.contact_name)
        history.append({"sender": "ai", "text": inquiry_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=inquiry_reply)
        return {
            "status": "success",
            "product_inquiry": True,
            "price_quote": is_quote,
            "reply": inquiry_reply,
            "meeting_confirmed": False
        }

    # 2.5 Check if customer asks for the full price list / catalog / Excel
    price_list_triggers = [
        "lista de precio", "lista de precios", "lista actualizada", "pasame la lista", 
        "mandame la lista", "pasanos la lista", "ver la lista", "catalogo", "catálogo", 
        "tienen lista", "tenes lista", "tenés lista", "mandame los precios", "pasame los precios",
        "precios actualizados", "que precios tenes", "qué precios tenés", "el excel", "mandame el excel",
        "pasame el excel", "tu excel", "la planilla",
        "lista completa", "lista de precios completa", "mandame la lista completa", "pasame la lista completa",
        "catalogo completo", "catálogo completo", "el catalogo", "el catálogo", "la lista", "lista entera",
        "todos los precios", "enviame la lista", "enviar la lista", "pasar la lista", "mandame el catalogo",
        "pasame el catalogo", "mandame el catálogo", "pasame el catálogo",
        # Brazilian Portuguese triggers
        "tabela de preço", "tabela de preços", "tabela de precos", "manda a tabela",
        "manda a lista", "passa a tabela", "tem tabela", "ver tabela"
    ]
    if not is_non_distribuidora_demo and (any(trigger in message.lower() for trigger in price_list_triggers) or (analysis and analysis.intent == "price_list_request")) and catalog_service.products:
        if not any(k in message.lower() for k in ["servicio", "software", "agencia", "abono", "ia"]):
            # Extract name if prospect introduced themselves (e.g. "soy Martin del kiosco..." or "sou a Mariana...")
            soy_match = re.search(r'\b(?:soy|me llamo|te habla|habla|sou|me chamo)\s+([a-zA-ZáéíóúÁÉÍÓÚñÑãõÃÕ]{3,15})\b', message, re.IGNORECASE)
            if soy_match:
                extracted_name = soy_match.group(1).capitalize()
                prospect.contact_name = extracted_name

            safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
            
            if brain.is_portuguese_interaction(message, clean_phone):
                contact_greeting = f"Oi {safe_name}! Tudo bem?" if safe_name else "Oi! Tudo bem?"
                price_list_reply = (
                    f"{contact_greeting} Segue aqui em anexo a nossa tabela de preços completa "
                    f"e atualizada em Excel para você conferir no celular ou no computador.\n\n"
                    f"📦 *Condições gerais:*\n"
                    f"• Pedidos anotados e despachados direto pro estoque.\n"
                    f"• Atendimento 24/7 com pronta-entrega.\n\n"
                    f"💡 Se preferir consultar o valor de algum item específico ou já fechar um pedido, "
                    f"é só me mandar mensagem ou áudio direto por aqui!"
                )
            else:
                contact_greeting = f"¡Hola {safe_name}! ¿Cómo estás?" if safe_name else "¡Hola! ¿Cómo estás?"
                price_list_reply = (
                    f"{contact_greeting} Te adjunto acá mismo el archivo de Excel con nuestra lista de precios "
                    f"completa y actualizada al día de hoy para que la mires tranquilo en el celu o la compu.\n\n"
                    f"📦 *Condiciones vigentes:*\n"
                    f"• Reparto con flete sin cargo a partir de $50.000.\n"
                    f"• Tomamos pedidos hasta las 21:00 hs para salir en el reparto de mañana.\n\n"
                    f"💡 Si preferís consultarme el precio de algún artículo puntual o armar tu pedido, "
                    f"escribime o mandame un audio directo por acá y te lo anoto en el acto."
                )

            history.append({"sender": "ai", "text": price_list_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
            prospect.conversation_history = json.dumps(history, ensure_ascii=False)
            prospect.updated_at = datetime.now(timezone.utc)
            db.commit()

            # 1. Send explanatory WhatsApp text
            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=price_list_reply)

            # 2. Attach the actual .xlsx Excel file to WhatsApp chat
            excel_url = "https://sofia-ai-agency.onrender.com/assets/catalogo_actualizado.xlsx"
            asyncio.create_task(whatsapp.send_whatsapp_document(
                to_phone=clean_phone,
                document_url=excel_url,
                filename="Lista_Precios_Distribuidora.xlsx",
                caption="📊 Lista de Precios Oficial Actualizada"
            ))

            return {
                "status": "success",
                "price_list_sent": True,
                "reply": price_list_reply,
                "excel_sent": True,
                "meeting_confirmed": False
            }

    # 3. Check if customer asks about a specific product's price
    if not is_non_distribuidora_demo and any(k in message.lower() for k in ["cuanto", "cuánto", "precio", "sale", "tenes", "tenés", "a cuanto", "a cuánto"]) and catalog_service.products:
        if not any(k in message.lower() for k in ["servicio", "software", "agencia", "sofia", "ia", "abono"]):
            found_prod = catalog_service.find_product_exact_or_best(message)
            if found_prod:
                stock_info = "tenemos stock disponible" if found_prod.in_stock else "actualmente figura sin stock"
                safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
                contact_str = f" {safe_name}" if safe_name else ""
                price_reply = (
                    f"¡Hola{contact_str}! El *{found_prod.name}* ({found_prod.presentation}) "
                    f"está a *{found_prod.formatted_price()}* y {stock_info}. "
                    f"¿Cuántas unidades te anoto para el próximo reparto?"
                )
                history.append({"sender": "ai", "text": price_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
                prospect.conversation_history = json.dumps(history, ensure_ascii=False)
                prospect.updated_at = datetime.now(timezone.utc)
                db.commit()

                await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=price_reply)
                return {
                    "status": "success",
                    "price_quote": True,
                    "reply": price_reply,
                    "meeting_confirmed": False
                }

    # 3.9 Check if lead in actualizador_pro wants to talk to Javier (Advisor Handoff)
    clean_lower = message.strip().lower()
    is_actualizador_lead = (
        (prospect.campaign or "") == "actualizador_pro"
        or is_actualizador_line
        or any(k in clean_lower for k in ["actualizador", "lista de precios", "listas"])
    )
    is_javier_advisor_request = (
        is_actualizador_lead
        and (
            any(k in clean_lower for k in [
                "javier", "hablar con javier", "quiero hablar con javier", "pasame con javier",
                "que me llame javier", "comunicar con javier", "llamar a javier", "charla con javier",
                "charlar con javier", "asesor", "hablar con un asesor", "hablar con el asesor",
                "hablar con alguien", "llamame", "llamenme", "quiero que me llamen", "que me llamen",
                "hablar por telefono", "hablar por teléfono", "llamada"
            ])
            or (clean_lower in ["si", "sí", "dale", "bueno", "dale si", "dale sí", "me gustaria", "me gustaría", "quiero", "dale dale"] and any("javier" in (msg.get("text") or "").lower() for msg in history[-2:]))
        )
    )

    if is_javier_advisor_request:
        advisor_reply = "¡No hay problema! Javier se va a comunicar a este número a la brevedad para asesorarte en detalle. O si preferís escribirle directamente ahora, su WhatsApp personal es +54 9 343 453-6447. ¡Muchas gracias!"
        history.append({"sender": "ai", "text": advisor_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.status = "meeting_scheduled"
        prospect.campaign = "actualizador_pro"
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        if settings.WHATSAPP_ALERT_PHONE:
            alert_msg = (
                f"🚨 *CLIENTE PIDE HABLAR CON JAVIER (Actualizador PRO)* 💼\n\n"
                f"• *Comercio:* {prospect.name}\n"
                f"• *Contacto:* {prospect.contact_name or 'Titular'}\n"
                f"• *Teléfono:* +{clean_phone}\n"
                f"• *Ciudad:* {prospect.city or 'S/D'}\n"
                f"• *Mensaje:* \"{message}\"\n\n"
                f"👉 Sofía ya le confirmó que te vas a comunicar a este número."
            )
            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=alert_msg))

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=advisor_reply)
        return {
            "status": "success",
            "action": "advisor_requested",
            "reply": advisor_reply,
            "meeting_confirmed": True
        }

    # 4. Check if lead is explicitly requesting the demo video (from template CTA)
    clean_lower = message.strip().lower()
    is_demo_intent = bool(re.search(
        r'\b(demo|demostraci[oó]n|video|el video|la demo|info|informaci[oó]n|actualizador|probar)\b',
        clean_lower
    )) or any(phrase in clean_lower for phrase in [
        "mandame el video", "mandá el video", "pasame el video", "pasanos el video",
        "mandame la demo", "pasame la demo", "ver demostración", "ver demostracion",
        "ver la demo", "quiero ver", "me pasas el video", "me pasás el video",
        "quiero la demo", "quiero ver la demo", "quiero más info", "quiero mas info",
        "ver cómo funciona", "ver como funciona", "sí, quiero probarla", "si, quiero probarla",
        "probar 7 días gratis", "probar 7 dias gratis", "probar gratis", "probarlo gratis",
        "probar el software", "probarlo", "quiero probar", "quiero probarlo",
        "contame más", "contame mas"
    ])

    if not is_non_distribuidora_demo and is_demo_intent:
        prospect.status = "demo_requested"
        safe_name = brain.sanitize_contact_first_name(prospect.contact_name)
        contact_str = f" {safe_name}" if safe_name else ""
        
        if (prospect.campaign or "") == "actualizador_pro" or any(k in clean_lower for k in ["actualizador", "quiero más info", "quiero mas info", "ver cómo funciona", "ver como funciona", "probar 7 días gratis", "probar 7 dias gratis", "probar gratis"]):
            saludo = f"¡Hola{contact_str}! " if safe_name else ""
            demo_reply = (
                f"{saludo}¡Perfecto!\n\n"
                f"Podés entrar a nuestra web y probar el sistema durante 7 días gratis, para que conozcas el sistema y puedas familiarizarte con las 4 pestañas del Actualizador PRO.\n\n"
                f"Podés descargarlo gratis para probarlo desde:\n"
                f"👉 https://sof-ia.site/actualizador\n\n"
                f"También podés entrar a nuestra página de Instagram para ver las demos:\n"
                f"👉 https://www.instagram.com/sof_ia.tech/\n\n"
                f"O también podés hablar directamente con Javier, nuestro asesor técnico.\n\n"
                f"Estamos más que convencidos de que es una solución muy útil para hacerte ahorrar tiempo y dinero."
            )
        elif (prospect.campaign or "air_control") == "air_control":
            city_str = (prospect.city or "").lower()
            is_parana = "paraná" in city_str or "parana" in city_str
            meeting_modality = (
                "Para ver el caso específico de tu complejo, Javier (nuestro desarrollador) puede acercarse directamente al alojamiento a hacerte una breve visita presencial de 10 minutos y mostrártelo funcionando en vivo."
                if is_parana else
                "Para ver los números específicos de tu complejo, Javier se conecta en una videollamada corta de 10 minutos para mostrártelo funcionando y pasarte la propuesta adaptada a tu cantidad de cabañas o habitaciones."
            )
            location_q = "¿Qué día y horario te quedaría cómodo charlar unos minutos con Javier?" if is_parana else "¿En qué localidad está tu complejo y qué día te vendría bien charlar 10 minutos con Javier?"
            demo_reply = (
                f"¡Dale{contact_str}, buenísimo! Te comparto acá el video demo de 2 minutos para que veas cómo funciona el sistema y cómo se instala en 15 minutos sin cables ni romper paredes:\n"
                f"👉 https://sofia-ai-agency.onrender.com/assets/demo_air_control.mp4\n\n"
                f"{meeting_modality}\n\n"
                f"{location_q} ¡Muchas gracias por escribirme!"
            )
        else:
            demo_reply = (
                f"¡Hola{contact_str}! Qué bueno que te interese ver cómo funciona Sofía. "
                f"En breve nuestro asesor te va a enviar el video demo para que veas el sistema en acción. "
                f"¡Muchas gracias por escribirme!"
            )
        history.append({"sender": "ai", "text": demo_reply, "timestamp": datetime.now(timezone.utc).isoformat()})
        prospect.conversation_history = json.dumps(history, ensure_ascii=False)
        prospect.updated_at = datetime.now(timezone.utc)
        db.commit()

        asyncio.create_task(whatsapp.notify_owner_demo_requested(
            client_name=prospect.name,
            contact_name=prospect.contact_name,
            phone=clean_phone,
            incoming_text=message
        ))

        await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=demo_reply)

        if (prospect.campaign or "air_control") == "air_control":
            video_url = "https://sofia-ai-agency.onrender.com/assets/demo_air_control.mp4"
            asyncio.create_task(whatsapp.send_whatsapp_video(
                to_phone=clean_phone,
                video_url=video_url,
                caption="🎥 Demostración Air Control PRO (2 min)"
            ))

        return {
            "status": "success",
            "demo_requested": True,
            "reply": demo_reply,
            "meeting_confirmed": False
        }

    # Generate response via AI Brain
    # If voice note was already transcribed into clear text, avoid re-sending heavy audio binary
    has_transcribed_speech = bool(message and not message.strip().startswith("("))
    effective_audio_b64 = None if has_transcribed_speech else audio_b64

    ai_response, is_meeting_confirmed, meeting_details = await brain.generate_ai_response(
        incoming_text=message.strip(),
        conversation_history=history,
        prospect_name=prospect.name,
        contact_name=prospect.contact_name,
        city=prospect.city,
        audio_data_b64=effective_audio_b64,
        audio_mime_type=audio_mime,
        campaign=prospect.campaign or "air_control",
        phone=clean_phone
    )

    # Append AI response to history
    history.append({
        "sender": "ai",
        "text": ai_response.strip(),
        "timestamp": datetime.now(timezone.utc).isoformat()
    })

    prospect.conversation_history = json.dumps(history, ensure_ascii=False)
    prospect.updated_at = datetime.now(timezone.utc)

    # 1. Live Demo Mirror Alert: If a live demo is currently active (#demo consultorio, etc.)
    # and the message is from the client (not Javier himself), notify Javier's phone immediately
    # so Javier can show the doctor/client the real-time notification on his own screen!
    from app.services.live_demo import live_demo_service
    active_demo = live_demo_service.get_active_demo()
    boss_phone = "".join(filter(str.isdigit, str(settings.WHATSAPP_ALERT_PHONE or "")))

    if active_demo and boss_phone and clean_phone != boss_phone:
        rubro_icons = {
            "consultorio": "🏥 CONSULTORIO MÉDICO",
            "veterinaria": "🐾 VETERINARIA & PET SHOP",
            "gym": "💪 GIMNASIO & PÁDEL",
            "taller": "🚗 TALLER MECÁNICO",
            "distribuidora": "📦 DISTRIBUIDORA"
        }
        rubro_label = rubro_icons.get(active_demo, active_demo.upper())
        last_msg_display = f"🎙️ Nota de voz ({meeting_details})" if (audio_b64 and meeting_details) else (f"🎙️ Nota de voz" if audio_b64 else message.strip())
        is_turn = bool(is_meeting_confirmed or any(k in message.lower() for k in ["turno", "agend", "consulta", "hora", "reserva", "clase", "vacuna", "service"]))
        is_high_intent = any(k in message.lower() for k in [
            "quiero contratar", "contratacion", "contratación", "hablar con javier",
            "hablar con una persona", "asesor", "humano", "llamenme", "llamame", "comprar"
        ])

        if is_turn:
            demo_alert_text = (
                f"🔔 *[NUEVO TURNO AGENDADO — {rubro_label}]*\n\n"
                f"👤 *Paciente / Cliente:* +{clean_phone}\n"
                f"⏰ *Horario / Detalle:* {meeting_details or message.strip()}\n"
                f"💬 *Mensaje recibido:* \"{last_msg_display}\"\n"
                f"🤖 *Respuesta de Sofía:* \"{ai_response.strip()}\"\n\n"
                f"✨ *Demostración en Vivo:* Así recibe el dueño del negocio la confirmación de cada turno en tiempo real."
            )
            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=boss_phone, text=demo_alert_text))
        elif is_high_intent:
            demo_alert_text = (
                f"🔥 *[LEAD CALIENTE / QUIERE CONTRATAR — {rubro_label}]*\n\n"
                f"👤 *Prospecto:* +{clean_phone}\n"
                f"💬 *Mensaje recibido:* \"{last_msg_display}\"\n"
                f"🤖 *Respuesta de Sofía:* \"{ai_response.strip()}\"\n\n"
                f"👉 *Acción sugerida:* Abrí el Dashboard de Sofía para responderle o llamalo ahora mismo."
            )
            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=boss_phone, text=demo_alert_text))
        elif live_demo_service.get_active_demo():
            # Solo enviamos espejo de charla continua si Javier activó manualmente una demo presencial 1-a-1 (#demo ...)
            demo_alert_text = (
                f"📱 *[DEMO PRESENCIAL 1-A-1 — {rubro_label}]*\n\n"
                f"👤 *Cliente:* +{clean_phone}\n"
                f"💬 *Mensaje:* \"{last_msg_display}\"\n"
                f"🤖 *Sofía respondió:* \"{ai_response.strip()}\""
            )
            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=boss_phone, text=demo_alert_text))
        # Nota: En campañas de Meta Ads, la charla continua no satura el celular de Javier.
        # Todo se visualiza y gestiona en tiempo real desde el Dashboard de Sofía.
    elif is_meeting_confirmed:
        prospect.status = "meeting_scheduled"
        prospect.meeting_details = meeting_details or message.strip()
        prospect.meeting_scheduled_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(prospect)

        logger.info(f"🎯 MEETING CONFIRMED with {prospect.name}! Details: {prospect.meeting_details} [campaign={prospect.campaign}]")
        last_msg_display = f"🎙️ Nota de voz ({meeting_details})" if audio_b64 and meeting_details else message.strip()
        asyncio.create_task(whatsapp.notify_javier_meeting_scheduled(
            prospect_name=prospect.name,
            contact_name=prospect.contact_name,
            phone=prospect.phone,
            city=prospect.city,
            meeting_details=prospect.meeting_details,
            last_message=last_msg_display,
            campaign=prospect.campaign or "ai_agency"
        ))
    elif any(k in clean_msg_lower for k in [
        "quiero contratar", "contratacion", "contratación", "obtener el servicio",
        "adquirir el servicio", "quiero el servicio", "como hacemos para arrancar",
        "cómo hacemos para arrancar", "como arrancamos", "cómo arrancamos",
        "espero que me contacten", "espero su contacto", "espero el contacto",
        "espero el llamado", "me gustaría el servicio", "me gustaria el servicio",
        "me gustaría obtener", "me gustaria obtener",
        "donde pago", "dónde pago", "link de pago", "cómo te pago", "como te pago"
    ]):
        prospect.status = "interested"
        db.commit()
        db.refresh(prospect)
        logger.info(f"🔥 HIGH-INTENT LEAD DETECTED: {prospect.name} (+{prospect.phone})! Message: {message.strip()}")
        last_msg_display = f"🎙️ Nota de voz" if audio_b64 else message.strip()
        wa_lead_alert = (
            f"🔥 *[LEAD CALIENTE — QUIERE CONTRATAR]* 🚀\n\n"
            f"🏢 *Empresa / Negocio:* {prospect.name or 'Prospecto Meta Ads'}\n"
            f"👤 *Contacto:* {prospect.contact_name or 'Interesado/a'}\n"
            f"📱 *Teléfono:* +{clean_phone}\n"
            f"💬 *Mensaje recibido:* \"{last_msg_display}\"\n"
            f"🤖 *Sofía respondió:* \"{ai_response.strip()}\"\n\n"
            f"👉 *Acción:* Entrá al WhatsApp o al Dashboard y contactalo ahora mismo para cerrar la propuesta."
        )
        if boss_phone:
            asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=boss_phone, text=wa_lead_alert))
    else:
        if prospect.status == "pending":
            prospect.status = "in_conversation"
        db.commit()
        db.refresh(prospect)

    # Send response back to prospect via WhatsApp
    await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=ai_response)

    # If incoming message was voice or from test phone, also send response as voice audio!
    if getattr(settings, "ENABLE_VOICE_RESPONSES", False) and (is_incoming_voice or clean_phone in ["5493434536447", "543434536447"]):
        try:
            from app.services.voice import text_to_speech_bytes
            audio_bytes = await text_to_speech_bytes(ai_response)
            if audio_bytes:
                await whatsapp.send_whatsapp_audio(to_phone=clean_phone, audio_bytes=audio_bytes)
                logger.info(f"🎙️ Sent voice response audio to {clean_phone}")
        except Exception as v_err:
            logger.error(f"Error generating or sending voice response: {v_err}")

    # Check if prospect requested proposal / catalog / PDF
    if brain.detect_catalog_request(message) or any(k in ai_response.lower() for k in ["adjuntar nuestra propuesta", "adjunto nuestra propuesta", "propuesta en pdf"]):
        base_url = settings.APP_BASE_URL.rstrip('/')
        if "127.0.0.1" in base_url or "localhost" in base_url:
            base_url = "https://sofia-ai-agency.onrender.com"
        pdf_url = f"{base_url}/assets/propuesta_sofia_ai_agency.pdf"
        
        logger.info(f"📄 Automatically dispatching corporate proposal PDF to {clean_phone}")
        asyncio.create_task(whatsapp.send_whatsapp_document(
            to_phone=clean_phone,
            document_url=pdf_url,
            filename="Propuesta_Comercial_Sofia_IA.pdf",
            caption="📄 Propuesta Comercial — Sofía AI Agency"
        ))

    return {
        "status": "success",
        "reply": ai_response,
        "meeting_confirmed": is_meeting_confirmed,
        "meeting_details": meeting_details
    }
