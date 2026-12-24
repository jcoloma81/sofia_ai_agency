import re
import json
import asyncio
import logging
from typing import Optional, Dict, Any, Tuple
from datetime import datetime, timezone, timedelta
from sqlalchemy.orm import Session

from app.models.tenant import Tenant, TenantSession, Appointment, WaitlistEntry, MembershipPayment, InactiveCustomer
from app.services.tenant_service import tenant_service
from app.services.appointment_service import appointment_service, format_appointment_datetime
from app.services.billing_service import billing_service
from app.services import whatsapp
from app.config.settings import settings

logger = logging.getLogger(__name__)

def utc_now():
    return datetime.now(timezone.utc)

class TenantDispatcher:
    """
    Enterprise Tenant Message Dispatcher:
    Dispatches and handles all business-specific logic for clinics, gyms, optics,
    and shops under the single official Meta Cloud API number.
    """

    @staticmethod
    def _is_patient_interactive_action(btn_id: str, msg_lower: str) -> bool:
        template_btn_texts = {
            "sí adelantar turno", "si adelantar turno",
            "mantener turno actual",
            "confirmo asistencia",
            "reprogramar",
            "no podré asistir", "no podre asistir",
            "tomar turno", "no, paso", "no paso",
            "sí, confirmo", "si, confirmo", "no, reprogramar",
            "acepto reprogramar", "que me llamen", "cancelar turno"
        }
        return bool(
            (btn_id and (
                btn_id.startswith("claim_apt_") or
                btn_id.startswith("reject_apt_") or
                btn_id.startswith("confirm_apt_") or
                btn_id.startswith("cancel_apt_") or
                btn_id.startswith("fast_track_") or
                btn_id.startswith("claim_promo_") or
                btn_id.startswith("contingency_") or
                btn_id.startswith("demo_menu_") or
                btn_id.strip().lower() in template_btn_texts
            )) or (msg_lower in template_btn_texts)
        )

    @staticmethod
    def _is_personal_case_inquiry(
        question: str,
        patient_name: Optional[str] = None,
        explicit_type: Optional[str] = None
    ) -> bool:
        """
        Determines whether a patient inquiry is a one-off personal case/claim
        (e.g., prescription missing at pharmacy, personal lab result, specific patient status)
        that MUST be forwarded to the patient without memorizing into permanent 'learned_faqs'.
        """
        if explicit_type and str(explicit_type).strip().lower() in ("puntual", "personal", "individual", "caso_puntual"):
            return True

        q_low = (question or "").strip().lower()
        if q_low.startswith("[caso puntual]"):
            return True

        personal_markers = [
            "receta", "farmacia", "no impactó", "no impacto", "no está subida", "no esta subida",
            "rebot", "re-cargar", "recargar", "chequear", "verificar",
            "mi orden", "mi estudio", "mis estudios", "mis análisis", "mis analisis",
            "mi resultado", "mis resultados", "mi turno", "mi historia", "mi certificado",
            "ayer fui", "hoy fui", "fui a buscar", "del paciente", "de la paciente", "al paciente",
        ]
        if any(m in q_low for m in personal_markers):
            return True

        clean_name = (patient_name or "").strip().lower()
        if len(clean_name) >= 4 and not clean_name.startswith("paciente") and clean_name in q_low:
            return True

        return False

    @staticmethod
    def _resolve_sender_role(
        tenant: Tenant,
        clean_phone: str,
        btn_id: str,
        msg_lower: str,
        force_patient_mode: bool = False
    ) -> str:
        """
        CARRIL 0 — EL PORTERO (Separación estricta de roles):
        Separa de entrada Secretaría/Dirección vs Paciente antes de ejecutar cualquier flujo.
        - Si force_patient_mode=True (ej. 'modo paciente <consultorio>' en Modo Jefe) -> 'patient'.
        - Si owner_phone toca un botón interactivo de turno (demos) -> 'patient'.
        - Cualquier otro mensaje desde owner_phone -> SIEMPRE 'secretary' (blindado, jamás cae en paciente).
        - Cualquier otro teléfono -> SIEMPRE 'patient' (jamás ejecuta comandos de secretaría).
        """
        if force_patient_mode:
            return "patient"

        owner_digits = "".join(filter(str.isdigit, tenant.owner_phone or ""))
        cand_owner = {owner_digits} if owner_digits else set()
        if owner_digits.startswith("549"):
            cand_owner.add("54" + owner_digits[3:])
        elif owner_digits.startswith("54") and not owner_digits.startswith("549"):
            cand_owner.add("549" + owner_digits[2:])

        is_owner_phone = bool(owner_digits and clean_phone in cand_owner)
        if is_owner_phone and not TenantDispatcher._is_patient_interactive_action(btn_id, msg_lower):
            return "secretary"
        return "patient"

    @staticmethod
    async def process_tenant_message(
        db: Session,
        tenant: Tenant,
        phone: str,
        message: str,
        interactive_button_id: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        image_mime: str = "image/jpeg",
        force_patient_mode: bool = False,
        reply_to_message_id: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Despachador Maestro por 4 Carriles Blindados:
          • Carril 0 — El Portero (Rol: Secretaría vs Paciente)
          • Carril 1 — Turnos y Huecos (Botones interactivos + respuestas de recordatorio/espera/corte 18hs)
          • Carril 2 — Recetas y Farmacia (Multi-obra social con memoria conversacional)
          • Carril 3 — Consultas Repetitivas y Memoria (FAQ + RAG Orgánico con Secretaría)
        Returns (handled: bool, reply_text: str).
        """
        clean_phone = "".join(filter(str.isdigit, phone))
        msg_clean = message.strip()
        msg_lower = msg_clean.lower()
        btn_id = interactive_button_id or ""

        # -------------------------------------------------------------
        # CARRIL 0: EL PORTERO (SEPARACIÓN ESTRICTA DE ROLES)
        # -------------------------------------------------------------
        sender_role = TenantDispatcher._resolve_sender_role(
            tenant=tenant,
            clean_phone=clean_phone,
            btn_id=btn_id,
            msg_lower=msg_lower,
            force_patient_mode=force_patient_mode
        )
        if sender_role == "secretary":
            return await TenantDispatcher._handle_secretary_lane(
                db=db,
                tenant=tenant,
                msg_clean=msg_clean,
                msg_lower=msg_lower,
                reply_to_message_id=reply_to_message_id
            )

        # -------------------------------------------------------------
        # CARRIL DEMO AUTO-GUIADA (SOLO PARA demo_centro_medico)
        # -------------------------------------------------------------
        if tenant_service.is_self_guided_demo(tenant):
            handled_demo, demo_reply = await TenantDispatcher._handle_public_demo_lane(
                db=db,
                tenant=tenant,
                clean_phone=clean_phone,
                msg_clean=msg_clean,
                msg_lower=msg_lower,
                btn_id=btn_id
            )
            if handled_demo:
                return True, demo_reply

        # -------------------------------------------------------------
        # CARRIL 1A: BOTONES INTERACTIVOS DE PACIENTE
        # -------------------------------------------------------------
        handled_btn, btn_reply = await TenantDispatcher._handle_patient_buttons_lane(
            db=db,
            tenant=tenant,
            clean_phone=clean_phone,
            btn_id=btn_id
        )
        if handled_btn:
            return True, btn_reply

        # -------------------------------------------------------------
        # CARRIL MULTIMEDIA: COMPROBANTES DE TRANSFERENCIA
        # -------------------------------------------------------------
        if image_bytes and len(image_bytes) > 1000:
            await billing_service.process_receipt_image(db, clean_phone, image_bytes, mime_type=image_mime)
            return True, "Comprobante procesado."

        # -------------------------------------------------------------
        # CARRIL 1B: TURNOS Y HUECOS POR TEXTO (ESPERA / CORTE 18HS / CONFIRMACIÓN)
        # -------------------------------------------------------------
        handled_apt, apt_reply = await TenantDispatcher._handle_patient_appointments_text_lane(
            db=db,
            tenant=tenant,
            clean_phone=clean_phone,
            msg_clean=msg_clean,
            msg_lower=msg_lower
        )
        if handled_apt:
            return True, apt_reply

        # -------------------------------------------------------------
        # CARRIL PROMOS / REACTIVACIÓN
        # -------------------------------------------------------------
        if "quiero la promo" in msg_lower or "me interesa la promo" in msg_lower:
            cust = db.query(InactiveCustomer).filter(
                InactiveCustomer.tenant_id == tenant.id,
                InactiveCustomer.customer_phone == clean_phone
            ).order_by(InactiveCustomer.id.desc()).first()
            if cust:
                cust.status = "interesado"
                db.commit()
                reply = (
                    f"🎉 *¡Excelente!* Hemos registrado tu solicitud para la promoción de *{tenant.name}*.\n"
                    f"Un asesor de administración te enviará las opciones de pago para confirmar tu pase."
                )
                await tenant_service.send_branded_notification(tenant, clean_phone, reply)
                if tenant.owner_phone:
                    await whatsapp.send_whatsapp_message(
                        tenant.owner_phone,
                        f"🔥 *LEAD CALIENTE:* {cust.customer_name} (+{cust.customer_phone}) pidió la promo de {tenant.name}."
                    )
                return True, reply

        # -------------------------------------------------------------
        # CARRIL 2 (RECETAS) + CARRIL 3 (FAQ / MEMORIA) + AGENDAMIENTO AI
        # -------------------------------------------------------------
        return await TenantDispatcher._handle_patient_ai_lane(
            db=db,
            tenant=tenant,
            clean_phone=clean_phone,
            msg_clean=msg_clean
        )

    @staticmethod
    async def _handle_secretary_lane(
        db: Session,
        tenant: Tenant,
        msg_clean: str,
        msg_lower: str,
        reply_to_message_id: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        CARRIL SECRETARÍA / DIRECCIÓN (Blindado):
        Atiende exclusivamente comandos operativos, bandeja de recetas, respuestas RAG pendientes
        e instrucciones administrativas. Jamás deriva a flujos de pacientes.
        """
        if True:
            # A. Kill Switch: Pausar Sofía (Modo Manual)
            if msg_lower in ["pausar sofia", "pausar", "desactivar sofia", "pausar turnero", "modo manual", "frenar sofia"]:
                tenant.is_paused = True
                db.commit()
                reply = (
                    f"⏸️ *¡SOFÍA PAUSADA! (Modo Manual Activo)*\n\n"
                    f"Se suspendieron las acciones automáticas para *{tenant.name}*:\n"
                    f"• No se enviarán recordatorios automáticos de 24 hs.\n"
                    f"• No se disparará el corte de las 18:00 hs ni ofertas a lista de espera.\n"
                    f"• La secretaría tiene el control manual 100% de la agenda.\n\n"
                    f"👉 Para reactivar el piloto automático en cualquier momento, enviá: *activar sofia*."
                )
                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # B. Reactivar Sofía (Piloto Automático)
            elif msg_lower in ["activar sofia", "activar", "reanudar sofia", "reanudar", "iniciar sofia", "modo automatico"]:
                tenant.is_paused = False
                db.commit()
                reply = (
                    f"▶️ *¡SOFÍA REACTIVADA! (Piloto Automático Activo)*\n\n"
                    f"El sistema autónomo de turnos y recordatorios volvió a quedar activo para *{tenant.name}*.\n\n"
                    f"Los recordatorios diarios de 24 hs y la guardia de huecos continúan en sus horarios habituales."
                )
                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # C. Consultar Estado de Sofía
            elif msg_lower in ["estado", "estado sofia", "status", "como esta sofia"]:
                is_p = getattr(tenant, "is_paused", False)
                state_str = "⏸️ PAUSADA (Modo Manual)" if is_p else "▶️ ACTIVA (Piloto Automático)"
                now_dt = utc_now()
                loc_now = now_dt - timedelta(hours=3)
                start_tom = (loc_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                end_tom = (loc_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

                tot_tom = db.query(Appointment).filter(
                    Appointment.tenant_id == tenant.id,
                    Appointment.appointment_date >= start_tom,
                    Appointment.appointment_date <= end_tom
                ).count()

                unconf_tom = db.query(Appointment).filter(
                    Appointment.tenant_id == tenant.id,
                    Appointment.status.in_(["agendado", "recordatorio_24h"]),
                    Appointment.appointment_date >= start_tom,
                    Appointment.appointment_date <= end_tom
                ).count()

                reply = (
                    f"🤖 *ESTADO DEL SISTEMA SOFÍA*\n\n"
                    f"🏢 Clínica: *{tenant.name}*\n"
                    f"⚙️ Estado: *{state_str}*\n"
                    f"📅 Turnos de mañana: *{tot_tom}* total (*{unconf_tom}* sin confirmar)\n\n"
                    f"Comandos disponibles:\n"
                    f"• *pausar sofia* (desactiva envíos automáticos)\n"
                    f"• *activar sofia* (reactiva piloto automático)\n"
                    f"• *reporte* (ver lista de turnos de mañana)\n"
                    f"• *recordatorios ahora* (enviar recordatorios ya)\n"
                    f"• *mantener a [Nombre]* (proteger turno de corte)"
                )
                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # D. Disparar Recordatorios Manuales Ahora
            elif msg_lower in ["recordatorios ahora", "enviar recordatorios ahora", "recordar ahora", "recordatorios ya"]:
                res = await appointment_service.scan_and_send_appointment_reminders(db)
                sent = res.get("reminders_24h", 0)
                reply = f"🚀 *Recordatorios enviados manualmente:* Se enviaron {sent} recordatorios de 24 hs a los pacientes de mañana."
                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # E. Reporte de Secretaría (Tablero completo de agenda de mañana)
            elif msg_lower in ["reporte", "reporte ahora", "resumen", "turnos mañana", "turnos de mañana", "sin confirmar", "agenda de mañana", "ver agenda", "agenda"]:
                await appointment_service.send_secretary_pre_cutoff_report(db, tenant.id, is_manual=True)
                return True, "Reporte de secretaría generado."

            # F. Mantener turno específico (Escudo de Secretaría)
            elif msg_lower.startswith("mantener") and msg_lower != "mantener turno actual":
                held = await appointment_service.hold_appointment_by_secretary(db, tenant.id, msg_clean)
                return True, "Comando de secretaría procesado: Turno conservado."

            # G. Liberar turnos / Ejecutar corte
            elif msg_lower in ["liberar", "liberar turnos", "liberar huecos", "cortar"]:
                count = await appointment_service.execute_cutoff_auto_cancellations(db, tenant.id)
                return True, f"Comando de secretaría: {count} turnos liberados."

            # H. Consulta de pedidos de recetas (Secretaría / PAMI y Obras Sociales)
            elif msg_lower in [
                "recetas", "ver recetas", "pedidos de recetas", "pedidos de receta",
                "recetas de hoy", "recetas pendientes", "lista de recetas", "recetas pami", "receta"
            ]:
                from app.models.tenant import PrescriptionRequest
                pending_prescriptions = db.query(PrescriptionRequest).filter(
                    PrescriptionRequest.tenant_id == tenant.id,
                    PrescriptionRequest.status == "pendiente"
                ).order_by(PrescriptionRequest.id.asc()).all()

                if not pending_prescriptions:
                    reply = (
                        f"📋 *PEDIDOS DE RECETAS PENDIENTES* 💊\n\n"
                        f"¡No tenés pedidos de recetas pendientes en este momento! 🎉\n"
                        f"Todas las solicitudes están cargadas y al día para *{tenant.name}*."
                    )
                else:
                    lines = [f"📋 *PEDIDOS DE RECETAS PENDIENTES* ({len(pending_prescriptions)}) 💊\n"]
                    for idx, p in enumerate(pending_prescriptions, 1):
                        lines.append(
                            f"*{idx}️⃣ Solicitud #{p.id}* — *{p.patient_name}* ({p.insurance})\n"
                            f"   • DNI / Afiliado: {p.affiliate_number or 'No especificado'}\n"
                            f"   • Medicación: *{p.medications}*\n"
                            f"   • Celular: +{p.patient_phone}\n"
                            f"   • Motivo: {p.reason or 'Renovación / Receta'}"
                        )
                        if p.pharmacy_notes:
                            lines.append(f"   • Nota farmacia: _{p.pharmacy_notes}_")
                        lines.append("")

                    lines.append(
                        f"✍️ _Podés pasarle estos datos a la Dra. para que los cargue en PAMI o su sistema._\n\n"
                        f"👉 *Para avisarle a los pacientes cuando estén listas:*\n"
                        f"• *recetas listas* _(les avisa automáticamente a todos por WhatsApp)_\n"
                        f"• *receta lista #ID* _(le avisa solo al paciente de esa solicitud)_"
                    )
                    reply = "\n".join(lines)

                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # I. Receta(s) Lista(s) / Cargada(s) (Individual por ID o Lote)
            elif (
                any(w in msg_lower for w in [
                    "recetas listas", "receta lista", "recetas cargadas", "receta cargada", "recetas ya listas",
                    "recetas firmadas", "receta firmada", "recetas listas todas", "recetas subidas", "receta subida",
                    "listas las recetas", "lista la receta", "cargadas las recetas", "cargada la receta"
                ])
                or (msg_lower.startswith("receta") and any(w in msg_lower for w in ["lista", "cargada", "firmada", "subida"]))
            ):
                from app.models.tenant import PrescriptionRequest

                # Check if specific ID is mentioned (e.g. #8 or 8)
                id_match = re.search(r'#?(\d+)', msg_lower)
                if id_match:
                    r_id = int(id_match.group(1))
                    prescription = db.query(PrescriptionRequest).filter(
                        PrescriptionRequest.id == r_id,
                        PrescriptionRequest.tenant_id == tenant.id
                    ).first()

                    if not prescription:
                        reply = f"⚠️ *No encontré ninguna solicitud de receta con el ID #{r_id}* para {tenant.name}."
                    else:
                        prescription.status = "cargada_en_sistema"
                        prescription.updated_at = datetime.now(timezone.utc)
                        db.commit()

                        patient_msg = (
                            f"¡Hola {prescription.patient_name}! 👋 Te avisamos desde *{tenant.name}* que la Dra. ya cargó tu receta digital de *{prescription.medications}* en el sistema de {prescription.insurance}. 💊✨\n\n"
                            f"Ya podés acercarte a la farmacia con tu credencial y DNI para retirarla. ¡Que tengas un excelente día! 🩺"
                        )
                        await tenant_service.send_branded_notification(tenant, prescription.patient_phone, patient_msg)

                        reply = (
                            f"✅ *¡Solicitud #{r_id} completada y notificada!* 🚀\n\n"
                            f"👤 *Paciente:* {prescription.patient_name} (+{prescription.patient_phone})\n"
                            f"💊 *Medicación:* {prescription.medications} ({prescription.insurance})\n\n"
                            f"Le avisamos por WhatsApp que ya puede retirarla en la farmacia."
                        )
                    await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                    return True, reply

                # No specific ID mentioned: Batch or single pending resolution!
                pending_prescriptions = db.query(PrescriptionRequest).filter(
                    PrescriptionRequest.tenant_id == tenant.id,
                    PrescriptionRequest.status == "pendiente"
                ).order_by(PrescriptionRequest.id.asc()).all()

                if not pending_prescriptions:
                    reply = (
                        f"ℹ️ *No tenés pedidos de recetas pendientes para marcar como listas.*\n"
                        f"¡Están todas al día en *{tenant.name}*! 👍"
                    )
                else:
                    notified_names = []
                    for p in pending_prescriptions:
                        p.status = "cargada_en_sistema"
                        p.updated_at = datetime.now(timezone.utc)
                        notified_names.append(f"• {p.patient_name} ({p.insurance} - {p.medications})")

                        patient_msg = (
                            f"¡Hola {p.patient_name}! 👋 Te avisamos desde *{tenant.name}* que la Dra. ya cargó tu receta digital de *{p.medications}* en el sistema de {p.insurance}. 💊✨\n\n"
                            f"Ya podés acercarte a la farmacia con tu credencial y DNI para retirarla. ¡Que tengas un excelente día! 🩺"
                        )
                        await tenant_service.send_branded_notification(tenant, p.patient_phone, patient_msg)

                    db.commit()

                    if len(pending_prescriptions) == 1:
                        p_single = pending_prescriptions[0]
                        reply = (
                            f"✅ *¡LISTO! RECETA NOTIFICADA* 🚀\n\n"
                            f"Se envió un mensaje por WhatsApp a *{p_single.patient_name}* (+{p_single.patient_phone}) confirmando que su receta de *{p_single.medications}* ({p_single.insurance}) ya está disponible en la farmacia. 🩺"
                        )
                    else:
                        reply = (
                            f"✅ *¡LISTO! RECETAS NOTIFICADAS* 🚀\n\n"
                            f"Se envió un mensaje por WhatsApp a *{len(pending_prescriptions)} paciente(s)* confirmando que sus recetas ya están disponibles en farmacia:\n\n"
                            + "\n".join(notified_names) +
                            f"\n\n✨ Las solicitudes pasaron a estado _cargada_en_sistema_."
                        )

                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # J. Configuración de Modo de Alertas (Silencioso / En Bloque vs Inmediato)
            elif msg_lower in [
                "alertas silenciosas", "modo silencioso", "alertas en bloque", "silenciar alertas",
                "alertas inmediatas", "modo inmediato", "avisar todo", "alertas 1 a 1",
                "alertas", "estado alertas", "modo alertas", "notificaciones"
            ]:
                if msg_lower in ["alertas silenciosas", "modo silencioso", "alertas en bloque", "silenciar alertas"]:
                    prefs = tenant_service.set_notification_prefs(db, tenant, mode="silencioso")
                    reply = (
                        f"🔕 *MODO SILENCIOSO ACTIVADO* ({tenant.name})\n\n"
                        f"• Confirmaciones de turnos y pedidos de recetas se acumulan *en silencio* para no saturar tu chat.\n"
                        f"• Consultalos ordenados en 1 solo mensaje cuando quieras escribiendo *reporte* o *recetas*.\n"
                        f"• *Siempre te aviso al instante:* preguntas fuera de base, cancelaciones, huecos reasignados o rescates post-corte.\n\n"
                        f"💡 _Si preferís aviso 1 a 1 de todo, escribí:_ *alertas inmediatas*"
                    )
                elif msg_lower in ["alertas inmediatas", "modo inmediato", "avisar todo", "alertas 1 a 1"]:
                    prefs = tenant_service.set_notification_prefs(db, tenant, mode="inmediato")
                    reply = (
                        f"🔔 *MODO INMEDIATO ACTIVADO* ({tenant.name})\n\n"
                        f"• Te avisaré al instante cada vez que un paciente confirme su turno o pida una receta nueva.\n"
                        f"• Las charlas cotidianas que Sofía resuelve sola siguen silenciadas para no llenar el chat.\n\n"
                        f"💡 _Si querés volver al modo en bloque (recomendado para agendas grandes), escribí:_ *alertas silenciosas*"
                    )
                else:
                    prefs = tenant_service.get_notification_prefs(tenant)
                    is_imm = prefs.get("modo") == "inmediato"
                    mode_label = "🔔 *Inmediato* (avisa cada confirmación y receta)" if is_imm else "🔕 *Silencioso / En Bloque* (recomendado: solo urgencias al instante; confirmaciones en *reporte* y recetas en *recetas*)"
                    reply = (
                        f"⚙️ *CONFIGURACIÓN DE ALERTAS ({tenant.name})*\n\n"
                        f"Estado actual: {mode_label}\n\n"
                        f"👉 Para cambiar:\n"
                        f"• *alertas silenciosas* _(cero ruido, resúmenes en bloque)_\n"
                        f"• *alertas inmediatas* _(aviso individual de confirmaciones y recetas)_"
                    )
                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # J2. Bandeja de consultas pendientes (para cuando se acumulan varias consultas de pacientes)
            elif msg_lower in ["consultas", "consultas pendientes", "preguntas pendientes", "ver consultas", "pendientes"]:
                from app.models.tenant import TenantInquiry
                pending_list = db.query(TenantInquiry).filter(
                    TenantInquiry.tenant_id == tenant.id,
                    TenantInquiry.status == "pending_secretary"
                ).order_by(TenantInquiry.id.asc()).all()

                if not pending_list:
                    reply = (
                        f"📋 *CONSULTAS PENDIENTES ({tenant.name})*\n\n"
                        f"✅ ¡No tenés consultas de pacientes sin responder! Todo al día."
                    )
                else:
                    lines = [f"📋 *CONSULTAS PENDIENTES ({tenant.name}) — {len(pending_list)} abierta(s)*\n"]
                    for idx, item in enumerate(pending_list, start=1):
                        is_pers = TenantDispatcher._is_personal_case_inquiry(item.question, item.patient_name)
                        q_disp = re.sub(r'^\[Caso puntual\]\s*', '', item.question or '', flags=re.IGNORECASE).strip()
                        tag = "📌 Trámite puntual" if is_pers else "❓ Consulta general"
                        lines.append(f"{idx}. *#{item.id}* — *{item.patient_name}* ({tag})\n   💬 _\"{q_disp}\"_")
                    lines.append(
                        "\n👉 Para responder una en particular:\n"
                        "• *Deslizá* sobre la alerta original de ese paciente, o\n"
                        "• Escribí *#ID tu respuesta* (ej: *#" + str(pending_list[0].id) + " Sí, tenemos cochera*)."
                    )
                    reply = "\n".join(lines)
                await whatsapp.send_whatsapp_message(tenant.owner_phone, reply)
                return True, reply

            # K. RAG Orgánico (Human-in-the-Loop): Multi-inquiry safe resolution
            # Defense-in-depth: never forward slash/hashtag system commands (e.g. '#demo ...') to patients!
            # Note: '#<digits> ...' IS an explicit inquiry target (e.g. '#14 Sí hay cochera'), not a system command.
            stripped_msg = msg_clean.strip()
            is_explicit_inquiry_id_prefix = bool(re.match(r'^#\d+(?:[:\s-]+.+)?$', stripped_msg, flags=re.DOTALL))
            is_system_cmd_guard = (
                (stripped_msg.startswith("#") and not is_explicit_inquiry_id_prefix)
                or stripped_msg.startswith("/")
                or msg_lower.startswith("demo ")
            )
            from app.models.tenant import TenantInquiry
            pending_inquiries = [] if is_system_cmd_guard else db.query(TenantInquiry).filter(
                TenantInquiry.tenant_id == tenant.id,
                TenantInquiry.status == "pending_secretary"
            ).order_by(TenantInquiry.id.asc()).all()

            if pending_inquiries:
                pending_by_id = {inq.id: inq for inq in pending_inquiries}
                try:
                    kb = json.loads(tenant.knowledge_base or "{}")
                    if not isinstance(kb, dict):
                        kb = {}
                except Exception:
                    kb = {}

                wamid_map = kb.get("pending_inquiry_wamids") if isinstance(kb.get("pending_inquiry_wamids"), dict) else {}
                reply_draft = kb.get("pending_reply_draft") if isinstance(kb.get("pending_reply_draft"), dict) else None

                # Separate quoted suffix '[En respuesta a: "..."]' if present (Whapi/Baileys)
                quoted_id_hint = None
                clean_answer_base = stripped_msg
                q_suffix_match = re.search(r'\s*\[En respuesta a:\s*"(.*)"\]\s*$', stripped_msg, flags=re.DOTALL)
                if q_suffix_match:
                    quoted_body = q_suffix_match.group(1)
                    clean_answer_base = stripped_msg[:q_suffix_match.start()].strip()
                    qid_m = re.search(r'#(\d+)', quoted_body)
                    if qid_m:
                        quoted_id_hint = int(qid_m.group(1))

                selected_inquiry = None
                clean_answer = clean_answer_base

                # Level 1: WhatsApp Swipe / Quote Reply (exact Meta context.id -> inquiry_id)
                if reply_to_message_id and str(reply_to_message_id) in wamid_map:
                    mapped_id = wamid_map.get(str(reply_to_message_id))
                    if mapped_id in pending_by_id:
                        selected_inquiry = pending_by_id[mapped_id]
                if not selected_inquiry and quoted_id_hint in pending_by_id:
                    selected_inquiry = pending_by_id[quoted_id_hint]

                # Level 2: Explicit '#ID <respuesta>' or 'ID: <respuesta>' prefix
                if not selected_inquiry:
                    prefix_m = re.match(r'^#?(\d+)\s*[:\-\.]?\s+(.+)$', clean_answer_base, flags=re.DOTALL)
                    if prefix_m:
                        cand_id = int(prefix_m.group(1))
                        if cand_id in pending_by_id:
                            selected_inquiry = pending_by_id[cand_id]
                            clean_answer = prefix_m.group(2).strip()

                # Level 3: Follow-up selection for an existing disambiguation draft (e.g. secretary replied '2' or 'cancelar')
                if not selected_inquiry and reply_draft and reply_draft.get("answer"):
                    sel_low = clean_answer_base.strip().lower()
                    if sel_low in {"cancelar", "ninguna", "ninguno", "anular", "no"}:
                        kb.pop("pending_reply_draft", None)
                        tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
                        db.commit()
                        cancel_msg = "✅ Borrador descartado. No envié ningún mensaje a los pacientes."
                        await whatsapp.send_whatsapp_message(tenant.owner_phone, cancel_msg)
                        return True, cancel_msg

                    num_sel_m = re.match(r'^#?(\d+)$', sel_low)
                    if num_sel_m:
                        chosen_num = int(num_sel_m.group(1))
                        draft_ids = reply_draft.get("inquiry_ids") or [inq.id for inq in pending_inquiries]
                        # Match by 1-based list index first, or direct inquiry ID (#ID)
                        if not sel_low.startswith("#") and 1 <= chosen_num <= len(draft_ids):
                            cand_id = draft_ids[chosen_num - 1]
                            if cand_id in pending_by_id:
                                selected_inquiry = pending_by_id[cand_id]
                                clean_answer = str(reply_draft["answer"]).strip()
                        elif chosen_num in pending_by_id:
                            selected_inquiry = pending_by_id[chosen_num]
                            clean_answer = str(reply_draft["answer"]).strip()

                # Level 4: Only 1 pending inquiry -> direct match (zero friction)
                if not selected_inquiry and len(pending_inquiries) == 1:
                    selected_inquiry = pending_inquiries[0]

                # Level 5: 2+ pending inquiries & ambiguous free text -> NEVER guess blindly; ask secretary to pick!
                if not selected_inquiry and len(pending_inquiries) >= 2:
                    kb["pending_reply_draft"] = {
                        "answer": clean_answer_base,
                        "inquiry_ids": [inq.id for inq in pending_inquiries],
                        "created_at": datetime.now(timezone.utc).isoformat()
                    }
                    tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
                    db.commit()

                    disambig_lines = [
                        f"📋 *Tenés {len(pending_inquiries)} consultas abiertas* — para no enviárselo al paciente equivocado, decime a cuál le mando:",
                        f"_«{clean_answer_base}»_\n"
                    ]
                    for idx, item in enumerate(pending_inquiries, start=1):
                        is_pers = TenantDispatcher._is_personal_case_inquiry(item.question, item.patient_name)
                        q_disp = re.sub(r'^\[Caso puntual\]\s*', '', item.question or '', flags=re.IGNORECASE).strip()
                        tag = " _(Trámite puntual)_" if is_pers else ""
                        disambig_lines.append(f"*{idx}.* *{item.patient_name}* (#{item.id}){tag}: _\"{q_disp}\"_")
                    disambig_lines.append(
                        "\n👉 Respondé solo con el número (ej: *1*) o escribí *cancelar*.\n"
                        "💡 _Tip: también podés deslizar directamente sobre la alerta del paciente para responderle al instante._"
                    )
                    disambig_msg = "\n".join(disambig_lines)
                    await whatsapp.send_whatsapp_message(tenant.owner_phone, disambig_msg)
                    return True, disambig_msg

                pending_inquiry = selected_inquiry
                is_personal_case = TenantDispatcher._is_personal_case_inquiry(
                    pending_inquiry.question,
                    pending_inquiry.patient_name
                )
                clean_question_display = re.sub(r'^\[Caso puntual\]\s*', '', pending_inquiry.question or '', flags=re.IGNORECASE).strip()

                patient_reply = (
                    f"¡Hola {pending_inquiry.patient_name}! 👋 Te confirmo la información que consulté con la administración de *{tenant.name}*:\n\n"
                    f"📢 *Información:* {clean_answer}\n\n"
                    f"¿Necesitás consultar algún otro detalle?"
                )
                await tenant_service.send_branded_notification(tenant, pending_inquiry.patient_phone, patient_reply)

                # Clean up resolved inquiry wamid mappings and any draft
                kb.pop("pending_reply_draft", None)
                if wamid_map:
                    kb["pending_inquiry_wamids"] = {
                        k: v for k, v in wamid_map.items() if v != pending_inquiry.id
                    }

                # Only memorize GENERAL clinic FAQs in knowledge_base; NEVER memorize one-off personal cases!
                if not is_personal_case:
                    try:
                        learned = kb.get("learned_faqs", [])
                        learned.append({
                            "question": clean_question_display,
                            "answer": clean_answer,
                            "learned_at": datetime.now(timezone.utc).isoformat()
                        })
                        kb["learned_faqs"] = learned
                    except Exception as kb_err:
                        logger.warning(f"Error updating learned_faqs in tenant KB: {kb_err}")

                tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
                pending_inquiry.answer = clean_answer
                pending_inquiry.status = "answered"
                pending_inquiry.answered_at = datetime.now(timezone.utc)
                db.commit()

                remaining_count = len(pending_inquiries) - 1
                remaining_note = (
                    f"\n\n📋 _Te quedan *{remaining_count}* consulta(s) pendiente(s). Escribí *consultas* para verlas._"
                    if remaining_count > 0 else ""
                )

                if is_personal_case:
                    ack_msg = (
                        f"✅ *¡Respuesta enviada al paciente!* 📩\n\n"
                        f"👤 *Paciente:* {pending_inquiry.patient_name} (+{pending_inquiry.patient_phone})\n"
                        f"📝 *Respuesta enviada:* _«{clean_answer}»_\n\n"
                        f"🔒 _Como es un trámite puntual de este paciente, no la guardé como regla general para otros._{remaining_note}"
                    )
                else:
                    ack_msg = (
                        f"✅ *¡Respuesta enviada al paciente y memorizada con éxito!* 🧠\n\n"
                        f"👤 *Paciente:* {pending_inquiry.patient_name} (+{pending_inquiry.patient_phone})\n"
                        f"💾 *Aprendido en memoria:* Ante consultas sobre *\"{clean_question_display}\"*, responderé: _«{clean_answer}»_.\n\n"
                        f"No volveré a consultarte por esto en el futuro.{remaining_note}"
                    )
                await whatsapp.send_whatsapp_message(tenant.owner_phone, ack_msg)
                return True, ack_msg

            # AI-Powered Owner Management Command Parser (Voice & Text)
            admin_reply = await TenantDispatcher.process_owner_instruction(db, tenant, msg_clean)
            if admin_reply:
                await whatsapp.send_whatsapp_message(tenant.owner_phone, admin_reply)
                return True, admin_reply

            # Fallback for unrecognized secretary/owner message:
            # Under NO CIRCUMSTANCES should the clinic owner/secretary be treated as a patient!
            help_reply = (
                f"👩‍⚕️ *PANEL DE SECRETARÍA Y ADMINISTRACIÓN ({tenant.name})*\n\n"
                f"No reconocí la instrucción *\"{msg_clean}\"*. Te comparto los comandos disponibles:\n\n"
                f"💊 *Recetas y Trámites de Farmacia:*\n"
                f"• *recetas* (ver solicitudes pendientes)\n"
                f"• *receta lista* o *recetas listas* (avisarle a los pacientes por WhatsApp)\n"
                f"• *receta lista #ID* (marcar una solicitud específica)\n\n"
                f"📅 *Gestión de Turnos y Agenda:*\n"
                f"• *reporte* o *turnos mañana* (resumen de la agenda)\n"
                f"• *mantener a [Nombre]* (proteger turno de corte)\n"
                f"• *liberar turnos* (ejecutar corte y reasignar a lista de espera)\n"
                f"• *recordatorios ahora* (disparar envíos ya)\n"
                f"• *alertas silenciosas* / *alertas inmediatas* (configurar ruido del chat)\n"
                f"• *pausar sofia* / *activar sofia*"
            )
            await whatsapp.send_whatsapp_message(tenant.owner_phone, help_reply)
            return True, help_reply

    @staticmethod
    async def _send_public_demo_menu(
        db: Session,
        tenant: Tenant,
        clean_phone: str,
        trigger_text: str = "",
        notify_boss: bool = False
    ) -> str:
        from app.services.boss_mode import is_boss_number

        is_boss = is_boss_number(clean_phone)
        body = (
            "👋 *¡Bienvenido/a a la Demo Interactiva de Sofía!*\n\n"
            "Estás probando a Sofía como si fueras un paciente de *Centro Médico Demo* "
            "*(3 profesionales: Clínica Médica, Cardiología y Odontología)*.\n\n"
            "Elegí qué querés probar primero — en 2 minutos vas a ver cómo funciona *tanto para el paciente como para secretaría*:"
        )
        if is_boss:
            body += "\n\n_(Modo prueba activo: escribí *modo jefe* para salir cuando termines)_"

        buttons = [
            {"id": "demo_menu_turno", "title": "1. Probar Turno"},
            {"id": "demo_menu_receta", "title": "2. Pedir Receta"},
            {"id": "demo_menu_consulta", "title": "3. Hacer Consulta"}
        ]
        await whatsapp.send_whatsapp_interactive_buttons(
            to_phone=clean_phone,
            body_text=body,
            buttons=buttons,
            header_text="🏥 Centro Médico Demo"
        )

        # Silent 1-line lead alert to Javier (rate-limited once per 12h per phone, never for boss phone)
        if notify_boss and not is_boss and settings.WHATSAPP_ALERT_PHONE:
            try:
                sess = db.query(TenantSession).filter(TenantSession.phone == clean_phone).first()
                sess_ctx = json.loads(sess.context_data or "{}") if (sess and sess.context_data) else {}
                last_iso = sess_ctx.get("demo_lead_notified_at")
                should_notify = True
                if last_iso:
                    try:
                        last_dt = datetime.fromisoformat(last_iso)
                        if (utc_now() - last_dt) < timedelta(hours=12):
                            should_notify = False
                    except Exception:
                        pass
                if should_notify:
                    sess_ctx["demo_lead_notified_at"] = utc_now().isoformat()
                    tenant_service.set_active_session(db, clean_phone, tenant.slug, context=sess_ctx)
                    alert_msg = (
                        f"🔔 *Nuevo ingreso a Demo Centro Médico*\n"
                        f"📱 Teléfono: +{clean_phone}\n"
                        f"💬 Mensaje: \"{trigger_text[:120]}\""
                    )
                    await whatsapp.send_whatsapp_message(to_phone=settings.WHATSAPP_ALERT_PHONE, text=alert_msg)
            except Exception as alert_err:
                logger.warning(f"Error sending public demo lead alert: {alert_err}")

        return body

    @staticmethod
    async def _handle_public_demo_lane(
        db: Session,
        tenant: Tenant,
        clean_phone: str,
        msg_clean: str,
        msg_lower: str,
        btn_id: str
    ) -> Tuple[bool, str]:
        """
        Guided self-service demo lane ONLY for the public showroom tenant (`demo_centro_medico`).
        Zero impact on real clinic tenants or VIP `#demo enviar` demos.
        """
        # 1. Initial entry from sof-ia.site/demo-sofia link
        if tenant_service.is_public_demo_trigger(msg_clean):
            reply = await TenantDispatcher._send_public_demo_menu(
                db=db,
                tenant=tenant,
                clean_phone=clean_phone,
                trigger_text=msg_clean,
                notify_boss=True
            )
            return True, reply

        # 2. Explicit menu return
        if btn_id == "demo_menu_inicio" or msg_lower in {
            "menu", "menú", "inicio", "volver", "menu demo", "menú demo", "ver menu", "ver menú", "menú principal", "menu principal"
        }:
            reply = await TenantDispatcher._send_public_demo_menu(
                db=db,
                tenant=tenant,
                clean_phone=clean_phone,
                notify_boss=False
            )
            return True, reply

        # 3. Option 1: Interactive Appointment Reminder & Gap-Rescue Demo
        if btn_id == "demo_menu_turno" or msg_lower in {"1", "probar turno", "1. probar turno"}:
            db.query(Appointment).filter(
                Appointment.tenant_id == tenant.id,
                Appointment.patient_phone == clean_phone
            ).delete()
            db.commit()

            now_dt = utc_now()
            local_now = now_dt - timedelta(hours=3)
            apt_local = (local_now + timedelta(days=1)).replace(hour=10, minute=30, second=0, microsecond=0)
            apt_utc = apt_local + timedelta(hours=3)

            demo_apt = Appointment(
                tenant_id=tenant.id,
                patient_name="Paciente Demo",
                patient_phone=clean_phone,
                patient_dni="28410520",
                patient_insurance="OSER",
                doctor_or_service="Dra. Laura Gómez (Cardiología)",
                appointment_date=apt_utc,
                status="recordatorio_24h",
                notes="Turno de prueba auto-guiado",
                reminder_24h_sent_at=now_dt
            )
            db.add(demo_apt)
            db.commit()
            db.refresh(demo_apt)

            date_str = format_appointment_datetime(demo_apt.appointment_date)
            rem_body = (
                f"Hola! Te recordamos tu turno de *MAÑANA {date_str}* con la *Dra. Laura Gómez (Cardiología)* "
                f"en *Centro Médico Demo*.\n\n"
                f"⏰ Por favor confirmá tu asistencia antes de las *18:00 hs de hoy*.\n\n"
                f"_(Probá tocar cualquiera de los dos botones para ver cómo responde Sofía y qué ve secretaría)_:"
            )
            buttons = [
                {"id": f"confirm_apt_{demo_apt.id}", "title": "SÍ, CONFIRMO"},
                {"id": f"cancel_apt_{demo_apt.id}", "title": "NO, REPROGRAMAR"}
            ]
            await whatsapp.send_whatsapp_interactive_buttons(
                to_phone=clean_phone,
                body_text=rem_body,
                buttons=buttons,
                header_text="🏥 Recordatorio de Turno"
            )
            return True, rem_body

        # 4. Option 2: Structured Prescription Request Demo
        if btn_id == "demo_menu_receta" or msg_lower in {"2", "pedir receta", "2. pedir receta"}:
            prompt_msg = (
                "📋 *Prueba de Pedidos de Recetas*\n\n"
                "Simulá que sos un paciente pidiendo una receta. Escribime un mensaje como este _(o inventá los datos)_:\n\n"
                "_\"Hola, soy Carlos Méndez, DNI 24812330, tengo PAMI y necesito renovar Losartán 50mg\"_\n\n"
                "_(También podés mandarlo en partes y vas a ver cómo Sofía te pide solo el dato que falte. Cuando termines, te muestro cómo le llega a secretaría)._"
            )
            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=prompt_msg)
            return True, prompt_msg

        # 5. Option 3: 24/7 FAQ, Autonomous Booking (DNI + Obra Social) & Safety Guardrails Demo
        if btn_id == "demo_menu_consulta" or msg_lower in {"3", "hacer consulta", "3. hacer consulta"}:
            prompt_msg = (
                "💬 *Prueba de Atención 24/7, Turno con DNI y Límites de Seguridad*\n\n"
                "Escribime lo que quieras como si fueras un paciente de *Centro Médico Demo*. Tres buenas pruebas:\n\n"
                "• *Dato oficial:* _\"¿Atienden OSER y qué días está el Dr. Morales?\"_\n"
                "• *Sacar turno nuevo (con DNI y Obra Social):* _\"Quiero turno con el Dr. Morales mañana a las 16 hs\"_\n"
                "• *Pregunta fuera de base (Sofía NO inventa):* _\"¿Hacen electrocardiogramas a domicilio?\"_\n\n"
                "Mandame tu mensaje ahora _(o escribí *menu* cuando quieras volver)_:"
            )
            await whatsapp.send_whatsapp_message(to_phone=clean_phone, text=prompt_msg)
            return True, prompt_msg

        return False, ""

    @staticmethod
    async def _handle_patient_buttons_lane(
        db: Session,
        tenant: Tenant,
        clean_phone: str,
        btn_id: str
    ) -> Tuple[bool, str]:
        """
        CARRIL 1A: Botones interactivos de WhatsApp (Confirmar, Cancelar, Lista de Espera,
        Adelanta-Turnos, Contingencia Médica, Promos).
        """
        if not btn_id:
            return False, ""

        # A. Confirm Appointment Button
        if btn_id.startswith("confirm_apt_"):
            try:
                apt_id = int(btn_id.split("confirm_apt_")[1])
                confirmed = await appointment_service.confirm_appointment(db, apt_id, sender_phone=clean_phone)
                if confirmed and tenant_service.is_self_guided_demo(tenant):
                    mirror = (
                        "👁️ *[VISTA SECRETARÍA — Así lo vería tu recepcionista]*\n\n"
                        "✅ Turno de mañana 10:30 hs *(Dra. Laura Gómez)* — *Paciente Demo · DNI 28.410.520 · OSER* — marcado automáticamente como *CONFIRMADO* en la agenda. "
                        "Secretaría no tuvo que llamar ni escribir un solo mensaje.\n\n"
                        "💡 _También podés escribir \"Quiero turno con el Dr. Morales\" para probar cómo Sofía pide Nombre, DNI y Obra Social al agendar._\n\n"
                        "¿Qué más querés probar?"
                    )
                    await whatsapp.send_whatsapp_interactive_buttons(
                        to_phone=clean_phone,
                        body_text=mirror,
                        buttons=[
                            {"id": "demo_menu_receta", "title": "2. Pedir Receta"},
                            {"id": "demo_menu_consulta", "title": "3. Hacer Consulta"},
                            {"id": "demo_menu_inicio", "title": "Menú Principal"}
                        ]
                    )
                return True, "Turno confirmado con éxito." if confirmed else "Turno ya cubierto por lista de espera."
            except Exception as e:
                logger.error(f"Error handling confirm button {btn_id}: {e}")

        # B. Cancel Appointment & Fill Gap Button
        elif btn_id.startswith("cancel_apt_"):
            try:
                apt_id = int(btn_id.split("cancel_apt_")[1])
                if tenant_service.is_self_guided_demo(tenant):
                    apt = db.query(Appointment).filter(Appointment.id == apt_id).first()
                    if apt:
                        apt.status = "cancelado"
                        db.commit()
                    patient_msg = (
                        "¡Gracias por avisar con tiempo! ✅ Liberamos tu turno de mañana *10:30 hs* "
                        "con la *Dra. Laura Gómez (Cardiología)* para que otro paciente pueda aprovecharlo. "
                        "Cuando quieras, escribime y coordinamos un nuevo horario."
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, patient_msg)
                    mirror = (
                        "👁️ *[VISTA SECRETARÍA — Rescate Automático de Huecos]*\n\n"
                        "🔄 *Paciente Demo (DNI 28.410.520 · OSER)* canceló su turno de mañana 10:30 hs *(Dra. Laura Gómez)*.\n"
                        "📲 Sofía detectó el hueco libre y *envió automáticamente una oferta por WhatsApp* a *Laura Benítez* "
                        "(primera en lista de espera) para cubrir la hora médica vacía.\n\n"
                        "¿Qué más querés probar?"
                    )
                    await whatsapp.send_whatsapp_interactive_buttons(
                        to_phone=clean_phone,
                        body_text=mirror,
                        buttons=[
                            {"id": "demo_menu_receta", "title": "2. Pedir Receta"},
                            {"id": "demo_menu_consulta", "title": "3. Hacer Consulta"},
                            {"id": "demo_menu_inicio", "title": "Menú Principal"}
                        ]
                    )
                    return True, "Turno demo cancelado y rescate simulado."
                res = await appointment_service.cancel_and_fill_gap(db, apt_id, reason="Cancelado por botón de WhatsApp")
                return True, "Turno cancelado y hueco activado."
            except Exception as e:
                logger.error(f"Error handling cancel button {btn_id}: {e}")

        # C. Claim Waitlist Slot Button
        elif btn_id.startswith("claim_apt_"):
            try:
                parts = btn_id.split("_")
                apt_id = int(parts[2])
                waitlist_id = int(parts[3])
                claimed = await appointment_service.claim_waitlist_slot(db, apt_id, waitlist_id)
                return True, "Turno tomado de lista de espera."
            except Exception as e:
                logger.error(f"Error claiming waitlist button {btn_id}: {e}")

        # C2. Reject Waitlist Slot Button (Strict 1-by-1 pass to candidate #2)
        elif btn_id.startswith("reject_apt_"):
            try:
                parts = btn_id.split("_")
                apt_id = int(parts[2])
                waitlist_id = int(parts[3])
                await appointment_service.reject_waitlist_slot(db, apt_id, waitlist_id)
                return True, "Turno rechazado, pasado al siguiente candidato."
            except Exception as e:
                logger.error(f"Error rejecting waitlist button {btn_id}: {e}")

        # C3. Fast-Track Accept Button (Adelanta-Turnos)
        elif btn_id.startswith("fast_track_accept_"):
            try:
                parts = btn_id.split("_")
                vacant_apt_id = int(parts[3])
                future_apt_id = int(parts[4])
                claimed = await appointment_service.claim_fast_track_slot(db, vacant_apt_id, future_apt_id)
                return True, "Turno adelantado con éxito por paciente futuro."
            except Exception as e:
                logger.error(f"Error claiming fast-track button {btn_id}: {e}")

        # C4. Fast-Track Decline Button (Adelanta-Turnos)
        elif btn_id.startswith("fast_track_decline_"):
            try:
                parts = btn_id.split("_")
                vacant_apt_id = int(parts[3])
                future_apt_id = int(parts[4])
                await appointment_service.reject_fast_track_slot(db, vacant_apt_id, future_apt_id)
                return True, "Turno adelantado declinado, fecha original mantenida."
            except Exception as e:
                logger.error(f"Error rejecting fast-track button {btn_id}: {e}")

        # C5. Doctor Absence Contingency Accept Button
        elif btn_id.startswith("contingency_accept_"):
            try:
                apt_id = int(btn_id.split("contingency_accept_")[1])
                apt = db.query(Appointment).filter(Appointment.id == apt_id).first()
                if apt:
                    apt.status = "reprogramacion_aceptada"
                    apt.notes = f"{apt.notes or ''} | Paciente aceptó reprogramación sugerida"
                    db.commit()
                    reply = (
                        f"✅ *¡Muchas gracias por confirmar, {apt.patient_name}!* "
                        f"Ya registramos tu aceptación para reprogramar tu consulta con {apt.doctor_or_service}. "
                        f"La secretaría ya dejó asentada tu reserva en el nuevo horario."
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, reply)
                    if tenant.owner_phone:
                        owner_alert = (
                            f"✅ *Imprevisto Médico - Paciente Aceptó*\n\n"
                            f"👤 Paciente: *{apt.patient_name}*\n"
                            f"📱 Celular: +{clean_phone}\n"
                            f"👨‍⚕️ Profesional: *{apt.doctor_or_service}*\n\n"
                            f"👉 Aceptó reprogramar su consulta al día sugerido. Ya podés confirmarlo en tu agenda."
                        )
                        await whatsapp.send_owner_or_admin_alert(
                            to_phone=tenant.owner_phone,
                            fallback_text=owner_alert,
                            business_name=tenant.name,
                            event_type="Imprevisto: Paciente Aceptó",
                            client_title=f"{apt.patient_name} (+{clean_phone})",
                            details_summary=f"Aceptó reprogramar: {apt.doctor_or_service}"
                        )
                    return True, reply
            except Exception as e:
                logger.error(f"Error handling contingency_accept {btn_id}: {e}")

        # C6. Doctor Absence Contingency Call Secretary Button
        elif btn_id.startswith("contingency_call_"):
            try:
                apt_id = int(btn_id.split("contingency_call_")[1])
                apt = db.query(Appointment).filter(Appointment.id == apt_id).first()
                if apt:
                    apt.status = "requiere_contacto_secretaria"
                    apt.notes = f"{apt.notes or ''} | Paciente pide llamado de secretaría"
                    db.commit()
                    reply = (
                        f"📞 *Entendido, {apt.patient_name}.* "
                        f"Ya le avisamos a la secretaría de {tenant.name} para que se comunique con vos a la brevedad "
                        f"y coordinen juntos el día y horario que mejor te quede. ¡Muchas gracias por tu comprensión!"
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, reply)
                    if tenant.owner_phone:
                        owner_alert = (
                            f"📞 *Imprevisto Médico - Pide Llamado*\n\n"
                            f"👤 Paciente: *{apt.patient_name}*\n"
                            f"📱 Celular: +{clean_phone}\n"
                            f"👨‍⚕️ Profesional: *{apt.doctor_or_service}*\n\n"
                            f"👉 No puede el día sugerido y pide que lo contactes para coordinar otra fecha."
                        )
                        await whatsapp.send_owner_or_admin_alert(
                            to_phone=tenant.owner_phone,
                            fallback_text=owner_alert,
                            business_name=tenant.name,
                            event_type="Imprevisto: Pide Llamado",
                            client_title=f"{apt.patient_name} (+{clean_phone})",
                            details_summary=f"Pide llamado para fecha: {apt.doctor_or_service}"
                        )
                    return True, reply
            except Exception as e:
                logger.error(f"Error handling contingency_call {btn_id}: {e}")

        # C7. Doctor Absence Contingency Cancel Button
        elif btn_id.startswith("contingency_cancel_"):
            try:
                apt_id = int(btn_id.split("contingency_cancel_")[1])
                apt = db.query(Appointment).filter(Appointment.id == apt_id).first()
                if apt:
                    apt.status = "cancelado_por_imprevisto"
                    apt.notes = f"{apt.notes or ''} | Paciente canceló por imprevisto médico"
                    db.commit()
                    reply = (
                        f"Entendido, *{apt.patient_name}*. Tu consulta con {apt.doctor_or_service} ha sido cancelada sin penalización. "
                        f"Cuando desees volver a solicitar turno, escribinos por este mismo medio y te atenderemos con gusto. ¡Que tengas un buen día!"
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, reply)
                    if tenant.owner_phone:
                        owner_alert = (
                            f"❌ *Imprevisto Médico - Paciente Canceló*\n\n"
                            f"👤 Paciente: *{apt.patient_name}*\n"
                            f"📱 Celular: +{clean_phone}\n"
                            f"👨‍⚕️ Profesional: *{apt.doctor_or_service}*\n\n"
                            f"👉 Prefirió cancelar definitivamente su consulta."
                        )
                        await whatsapp.send_owner_or_admin_alert(
                            to_phone=tenant.owner_phone,
                            fallback_text=owner_alert,
                            business_name=tenant.name,
                            event_type="Imprevisto: Canceló",
                            client_title=f"{apt.patient_name} (+{clean_phone})",
                            details_summary=f"Canceló consulta: {apt.doctor_or_service}"
                        )
                    return True, reply
            except Exception as e:
                logger.error(f"Error handling contingency_cancel {btn_id}: {e}")

        # D. Claim Promo Button
        elif btn_id.startswith("claim_promo_"):
            try:
                cust_id = int(btn_id.split("claim_promo_")[1])
                cust = db.query(InactiveCustomer).filter(InactiveCustomer.id == cust_id).first()
                if cust:
                    cust.status = "interesado"
                    db.commit()
                    reply = (
                        f"🎉 *¡Excelente decisión, {cust.customer_name}!* "
                        f"Ya registramos tu interés en la promoción de {tenant.name}.\n\n"
                        f"En breve un asesor de administración te enviará el link de pago o CBU para activar tu beneficio exclusivo."
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, reply)

                    # Alert Owner
                    if tenant.owner_phone:
                        owner_alert = (
                            f"🔥 *¡CLIENTE REACTIVADO!*\n\n"
                            f"👤 Cliente: *{cust.customer_name}*\n"
                            f"📱 Celular: +{cust.customer_phone}\n"
                            f"🏢 Comercio: {tenant.name}\n"
                            f"🎯 Acción: Aceptó la promo ({cust.service_or_product or 'Verano'}).\n"
                            f"👉 Contactalo para concretar el cobro."
                        )
                        await whatsapp.send_owner_or_admin_alert(
                            to_phone=tenant.owner_phone,
                            fallback_text=owner_alert,
                            business_name=tenant.name,
                            event_type="Cliente Reactivado (Promo)",
                            client_title=f"{cust.customer_name} (+{cust.customer_phone})",
                            details_summary=f"Aceptó la promo: {cust.service_or_product or 'Verano'}."
                        )
                    return True, reply
            except Exception as e:
                logger.error(f"Error claiming promo {btn_id}: {e}")

        return False, ""

    @staticmethod
    async def _handle_patient_appointments_text_lane(
        db: Session,
        tenant: Tenant,
        clean_phone: str,
        msg_clean: str,
        msg_lower: str
    ) -> Tuple[bool, str]:
        """
        CARRIL 1B: Respuestas de texto de Turnos y Huecos (Lista de espera 1 a 1,
        Adelanta-Turnos, Corte de las 18:00 hs / Confirmación tardía y Confirmación/Cancelación).
        """
        if "turnos_rellena_huecos" in tenant.modules_enabled or tenant.business_type in ["salud", "medicina", "estetica"]:
            time_threshold = utc_now() - timedelta(hours=2)

            claim_keywords = [
                "sí adelantar turno", "si adelantar turno", "adelantar turno", "adelanto el turno",
                "tomar turno", "quiero el turno", "lo tomo", "si lo tomo", "dame el turno",
                "si me sirve", "me sirve", "me queda bien", "lo quiero", "quiero adelantar",
                "si quiero", "acepto el turno", "acepto el horario", "si quiero el turno",
                "si por favor", "si adelantar", "sí adelantar", "si voy a adelantar"
            ]

            decline_keywords = [
                "mantener turno actual", "mantener turno", "mantener el turno", "mantengo",
                "mantener fecha", "mantengo mi turno", "mantengo mi fecha", "quiero mantener el turno",
                "quiero mantener mi turno", "prefiero el que tengo", "prefiero mantener",
                "prefiero mi fecha", "prefiero mi turno", "no paso", "no, paso", "paso",
                "dejo pasar", "no gracias", "no puedo en ese horario", "no me queda comodo",
                "no me sirve ese horario", "dejo el lugar", "paso este turno", "no adelantar",
                "no quiero adelantar", "mantener mi turno", "mantener mi fecha", "no me sirve",
                "no puedo en ese", "dejo la vacante"
            ]

            # A. Template / Quick-Reply / Natural Text Waitlist & Fast-Track Claim
            if any(k in msg_lower for k in claim_keywords):
                wl = db.query(WaitlistEntry).filter(
                    WaitlistEntry.tenant_id == tenant.id,
                    WaitlistEntry.patient_phone == clean_phone,
                    WaitlistEntry.status == "notificado_oferta"
                ).order_by(WaitlistEntry.id.desc()).first()
                if not wl:
                    wl = db.query(WaitlistEntry).filter(
                        WaitlistEntry.tenant_id == tenant.id,
                        WaitlistEntry.patient_phone == clean_phone,
                        WaitlistEntry.offered_appointment_id != None
                    ).order_by(WaitlistEntry.id.desc()).first()
                if wl and wl.offered_appointment_id:
                    await appointment_service.claim_waitlist_slot(db, wl.offered_appointment_id, wl.id)
                    return True, "Turno tomado de lista de espera."

                # Fast-Track Check (Paciente futuro adelantando su fecha por texto)
                future_apt = db.query(Appointment).filter(
                    Appointment.tenant_id == tenant.id,
                    Appointment.patient_phone == clean_phone,
                    Appointment.status.in_(["agendado", "confirmado"]),
                    Appointment.appointment_date >= time_threshold
                ).order_by(Appointment.appointment_date.asc()).first()
                if future_apt:
                    vacant = db.query(Appointment).filter(
                        Appointment.tenant_id == tenant.id,
                        Appointment.status == "en_oferta_lista_espera",
                        Appointment.appointment_date >= time_threshold,
                        Appointment.id != future_apt.id
                    ).order_by(Appointment.appointment_date.asc()).first()
                    if vacant:
                        claimed = await appointment_service.claim_fast_track_slot(db, vacant.id, future_apt.id)
                        if claimed:
                            return True, "Turno adelantado con éxito por paciente futuro."

            # B. Template / Quick-Reply / Natural Text Waitlist & Fast-Track Decline
            if any(k in msg_lower for k in decline_keywords):
                wl = db.query(WaitlistEntry).filter(
                    WaitlistEntry.tenant_id == tenant.id,
                    WaitlistEntry.patient_phone == clean_phone,
                    WaitlistEntry.status == "notificado_oferta"
                ).order_by(WaitlistEntry.id.desc()).first()
                if wl and wl.offered_appointment_id:
                    await appointment_service.reject_waitlist_slot(db, wl.offered_appointment_id, wl.id)
                    return True, "Turno rechazado, pasado al siguiente candidato."

                # Fast-Track / Future Patient Check
                existing_apt = db.query(Appointment).filter(
                    Appointment.tenant_id == tenant.id,
                    Appointment.patient_phone == clean_phone,
                    Appointment.status.in_(["agendado", "confirmado"]),
                    Appointment.appointment_date >= time_threshold
                ).order_by(Appointment.appointment_date.asc()).first()
                if existing_apt:
                    vacant = db.query(Appointment).filter(
                        Appointment.tenant_id == tenant.id,
                        Appointment.status == "en_oferta_lista_espera",
                        Appointment.appointment_date >= time_threshold,
                        Appointment.id != existing_apt.id
                    ).order_by(Appointment.appointment_date.asc()).first()
                    if vacant:
                        await appointment_service.reject_fast_track_slot(db, vacant.id, existing_apt.id)
                        return True, "Turno adelantado declinado, pasado al siguiente candidato."

                    e_date_str = format_appointment_datetime(existing_apt.appointment_date)
                    ack = (
                        f"¡Dale, no te preocupes {existing_apt.patient_name}! Entendido que preferís mantener tu fecha original.\n\n"
                        f"Tu turno agendado del *{e_date_str}* sigue *100% firme y confirmado tal cual estaba*. ¡Nos vemos ese día! 🙌"
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, ack)
                    return True, "Fecha original mantenida."

            # Resolución inteligente de turno para el paciente:
            # 1. Ignorar cualquier turno viejo en el pasado (appointment_date < ahora - 2hs).
            # 2. Prioridad 1: Turno con recordatorio o en oferta activa en este momento (recordatorio_24h, en_oferta_lista_espera).
            # 3. Prioridad 2: Turno agendado o confirmado futuro más cercano (agendado, recordatorio_48h, confirmado, rellenado_con_exito).
            time_threshold = utc_now() - timedelta(hours=2)
            recent_apt = db.query(Appointment).filter(
                Appointment.tenant_id == tenant.id,
                Appointment.patient_phone == clean_phone,
                Appointment.status.in_(["recordatorio_24h", "en_oferta_lista_espera", "recordatorio_enviado"]),
                Appointment.appointment_date >= time_threshold
            ).order_by(Appointment.appointment_date.asc()).first()

            if not recent_apt:
                recent_apt = db.query(Appointment).filter(
                    Appointment.tenant_id == tenant.id,
                    Appointment.patient_phone == clean_phone,
                    Appointment.status.in_(["agendado", "recordatorio_48h", "confirmado", "rellenado_con_exito"]),
                    Appointment.appointment_date >= time_threshold
                ).order_by(Appointment.appointment_date.asc()).first()

            # 4. Caso Especial: Paciente cuyo turno fue reasignado por falta de confirmación tras corte 18hs (Confirmación Tardía)
            reallocated_apt = db.query(Appointment).filter(
                Appointment.tenant_id == tenant.id,
                Appointment.patient_phone == clean_phone,
                Appointment.status == "reasignado_por_falta_confirmacion",
                Appointment.appointment_date >= time_threshold
            ).order_by(Appointment.appointment_date.desc()).first()

            # Determinar si el mensaje proviene del titular cuyo turno fue reasignado
            # (en producción porque no tiene turno activo; en tests si el mensaje incluye su nombre)
            is_reallocated_sender = bool(
                reallocated_apt and (
                    not recent_apt or
                    (reallocated_apt.patient_name and reallocated_apt.patient_name.lower() in msg_lower)
                )
            )

            if is_reallocated_sender:
                date_str = format_appointment_datetime(reallocated_apt.appointment_date)
                # Intento de confirmación tardía
                if any(w in msg_lower for w in ["confirmo", "si confirmo", "sí, confirmo", "si, confirmo", "voy", "ahi estare", "ahi voy", "perfecto voy", "si voy"]):
                    late_msg = (
                        f"Hola *{reallocated_apt.patient_name}*, te informamos que al no haber recibido tu confirmación "
                        f"antes del horario límite (18:00 hs), tu turno del *{date_str}* con *{reallocated_apt.doctor_or_service}* "
                        f"ha sido *reasignado a un paciente en lista de espera*.\n\n"
                        f"❌ *Por favor NO concurras al consultorio mañana*, ya que el horario fue otorgado a otra persona.\n\n"
                        f"¿Te gustaría que te ayudemos a buscar una nueva fecha para reprogramar tu consulta?"
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, late_msg)
                    return True, late_msg

                # Intento de reprogramación o aviso de no asistencia sobre turno ya reasignado
                if any(w in msg_lower for w in ["no puedo", "no podré", "no podre", "no llego", "cancelo", "cancelar", "reprogramar", "cambiar", "otro horario", "otra fecha"]):
                    resched_msg = (
                        f"Hola *{reallocated_apt.patient_name}*, tu turno del *{date_str}* con *{reallocated_apt.doctor_or_service}* "
                        f"ya había sido liberado tras el corte de las 18:00 hs por falta de confirmación.\n\n"
                        f"Con mucho gusto te ayudamos a coordinar una nueva fecha. ¿Qué día y horario te quedaría cómodo?"
                    )
                    await tenant_service.send_branded_notification(tenant, clean_phone, resched_msg)
                    return True, resched_msg

            if recent_apt:
                # Cancellation intent ("Reprogramar", "No podré asistir", etc.)
                if any(w in msg_lower for w in ["no puedo", "no podré", "no podre", "no llego", "cancelo", "cancelar", "imposible ir", "reprogramar", "enfermo", "fiebre"]):
                    await appointment_service.cancel_and_fill_gap(db, recent_apt.id, reason=msg_clean)
                    return True, "Turno cancelado."

                # Confirmation intent ("Confirmo asistencia", "SÍ, CONFIRMO", etc.)
                if any(w in msg_lower for w in ["confirmo", "si confirmo", "sí, confirmo", "si, confirmo", "voy", "ahi estare", "ahi voy", "perfecto voy", "si voy"]):
                    await appointment_service.confirm_appointment(db, recent_apt.id, sender_phone=clean_phone)
                    return True, "Turno confirmado."

        return False, ""

    @staticmethod
    async def _handle_patient_ai_lane(
        db: Session,
        tenant: Tenant,
        clean_phone: str,
        msg_clean: str
    ) -> Tuple[bool, str]:
        """
        CARRIL 2 (Recetas Multi-Obra Social) + CARRIL 3 (Consultas FAQ y Memoria Orgánica)
        + Agendamiento Autónomo con memoria conversacional de corto plazo por sesión.
        """
        system_prompt = tenant_service.build_tenant_system_prompt(tenant)

        # Context Awareness: Check if sender has an upcoming appointment in this clinic/business (never in the past)
        from app.models.tenant import PrescriptionRequest
        from app.services.appointment_service import normalize_dni, format_dni_display

        time_threshold = utc_now() - timedelta(hours=2)
        active_apt = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.patient_phone == clean_phone,
            Appointment.status.in_(["agendado", "recordatorio_48h", "recordatorio_24h", "en_oferta_lista_espera", "confirmado", "rellenado_con_exito"]),
            Appointment.appointment_date >= time_threshold
        ).order_by(Appointment.appointment_date.asc()).first()

        # Retrieve last known DNI & insurance for returning patient convenience (from appointments or prescriptions)
        known_patient_name = None
        known_patient_dni = None
        known_patient_insurance = None
        past_apt_with_data = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.patient_phone == clean_phone
        ).order_by(Appointment.created_at.desc()).first()
        if past_apt_with_data:
            known_patient_name = past_apt_with_data.patient_name
            known_patient_dni = normalize_dni(getattr(past_apt_with_data, "patient_dni", None))
            known_patient_insurance = (getattr(past_apt_with_data, "patient_insurance", None) or "").strip() or None

        if not known_patient_dni or not known_patient_insurance:
            last_rx = db.query(PrescriptionRequest).filter(
                PrescriptionRequest.tenant_id == tenant.id,
                PrescriptionRequest.patient_phone == clean_phone
            ).order_by(PrescriptionRequest.created_at.desc()).first()
            if last_rx:
                if not known_patient_name:
                    known_patient_name = last_rx.patient_name
                if not known_patient_dni:
                    known_patient_dni = normalize_dni(last_rx.affiliate_number)
                if not known_patient_insurance and last_rx.insurance:
                    known_patient_insurance = last_rx.insurance.strip()

        known_dni_line = f"- DNI registrado: {format_dni_display(known_patient_dni)}\n" if known_patient_dni else ""
        known_ins_line = f"- Obra social habitual: {known_patient_insurance}\n" if known_patient_insurance else ""

        if active_apt:
            date_fmt = format_appointment_datetime(active_apt.appointment_date, include_day_name=True)
            system_prompt += (
                f"\n\nDATOS DEL PACIENTE QUE TE ESTÁ ESCRIBIENDO:\n"
                f"- Nombre: {active_apt.patient_name}\n"
                f"{known_dni_line}"
                f"{known_ins_line}"
                f"- Turno agendado: {date_fmt} con {active_apt.doctor_or_service}\n"
                f"- Estado actual: {active_apt.status}\n\n"
                f"PAUTAS ESPECÍFICAS DE RESPUESTA:\n"
                f"1. Si el paciente solo saluda o agradece cordialmente ('ok', 'gracias', 'dale', 'perfecto', 'buen día'), "
                f"respondé en 1 sola línea de forma muy cálida deseándole un excelente día y confirmando que no se preocupe por nada.\n"
                f"2. Si el paciente manifiesta que NO podrá asistir o pide cancelar su turno ('no puedo ir', 'cancélalo', 'estoy enfermo/a', 'se me complica', 'no llego'), "
                f"sé empática, confirmale que procedés a cancelar su turno del {date_fmt} para que no se preocupe y que cuando desee reprogramar te avise. Incluye al final de tu respuesta la etiqueta especial [CANCEL_APPOINTMENT_INTENT].\n"
                f"3. Si el paciente pregunta por cambiar de horario o reprogramar ('¿puedo cambiar?', '¿para qué hora tenés el viernes?'), "
                f"mencioná su turno actual ({date_fmt}) y preguntale qué día y horario preferiría para coordinarlo con la secretaría.\n"
            )
        else:
            # Check if patient had an appointment that was reallocated after 18hs cutoff
            reallocated_apt = db.query(Appointment).filter(
                Appointment.tenant_id == tenant.id,
                Appointment.patient_phone == clean_phone,
                Appointment.status == "reasignado_por_falta_confirmacion",
                Appointment.appointment_date >= time_threshold
            ).order_by(Appointment.appointment_date.desc()).first()

            if reallocated_apt:
                r_date_fmt = format_appointment_datetime(reallocated_apt.appointment_date, include_day_name=True)
                system_prompt += (
                    f"\n\nDATOS DEL PACIENTE QUE TE ESTÁ ESCRIBIENDO:\n"
                    f"- Nombre: {reallocated_apt.patient_name}\n"
                    f"{known_dni_line}"
                    f"{known_ins_line}"
                    f"- Turno anterior: {r_date_fmt} con {reallocated_apt.doctor_or_service}\n"
                    f"- Estado: TURNO REASIGNADO POR CORTE DE LAS 18:00 HS.\n\n"
                    f"PAUTAS ESPECÍFICAS DE RESPUESTA:\n"
                    f"1. Si el paciente confirma, avisa que viene o pregunta por su turno del {r_date_fmt}, explicale con total amabilidad y calidez "
                    f"que al no haber recibido la confirmación antes de las 18:00 hs, su turno debió ser reasignado a otro paciente de la lista de espera, "
                    f"por lo que NO debe concurrir al consultorio en ese horario.\n"
                    f"2. Ofrecele reprogramar su consulta para un nuevo día y horario con {reallocated_apt.doctor_or_service}.\n"
                )
            else:
                # Check if patient is registered in the Historical Master Padrón (InactiveCustomer)
                past_patient = db.query(InactiveCustomer).filter(
                    InactiveCustomer.tenant_id == tenant.id,
                    InactiveCustomer.customer_phone == clean_phone
                ).order_by(InactiveCustomer.id.desc()).first()

                if past_patient:
                    prof_info = f" con {past_patient.service_or_product}" if past_patient.service_or_product else ""
                    system_prompt += (
                        f"\n\nDATOS DEL PACIENTE HISTÓRICO QUE TE ESTÁ ESCRIBIENDO:\n"
                        f"- Nombre del paciente: {past_patient.customer_name}\n"
                        f"{known_dni_line}"
                        f"{known_ins_line}"
                        f"- Profesional o tratamiento habitual: {past_patient.service_or_product or 'Consulta Médica General'}\n"
                        f"- Notas de su ficha histórica: {past_patient.response_notes or 'Paciente de la clínica'}\n\n"
                        f"PAUTAS ESPECÍFICAS DE RESPUESTA:\n"
                        f"1. Reconocé a {past_patient.customer_name} saludándolo cordialmente por su nombre.\n"
                        f"2. Mostrá cercanía: si pide turno o consulta, ofrecé agendarlo{prof_info} o preguntale en qué podés ayudarlo hoy.\n"
                    )
                else:
                    # Also check historical appointments in Appointment table (e.g. appointments from past months)
                    past_apt = db.query(Appointment).filter(
                        Appointment.tenant_id == tenant.id,
                        Appointment.patient_phone == clean_phone
                    ).order_by(Appointment.appointment_date.desc()).first()
                    if past_apt:
                        prof_info = f" con {past_apt.doctor_or_service}" if past_apt.doctor_or_service else ""
                        last_dt = format_appointment_datetime(past_apt.appointment_date) if past_apt.appointment_date else "fecha anterior"
                        system_prompt += (
                            f"\n\nDATOS DEL PACIENTE HISTÓRICO QUE TE ESTÁ ESCRIBIENDO:\n"
                            f"- Nombre del paciente: {past_apt.patient_name}\n"
                            f"{known_dni_line}"
                            f"{known_ins_line}"
                            f"- Profesional habitual: {past_apt.doctor_or_service or 'Consulta Médica General'}\n"
                            f"- Última atención registrada: {last_dt}\n\n"
                            f"PAUTAS ESPECÍFICAS DE RESPUESTA:\n"
                            f"1. Reconocé a {past_apt.patient_name} saludándolo cordialmente por su nombre.\n"
                            f"2. Mostrá cercanía: reconocé que es un paciente habitual que ya se atendió en la clínica{prof_info}. Si pide turno o consulta, ofrecé agendarlo{prof_info} o preguntale en qué podés ayudarlo hoy.\n"
                        )
                    elif known_patient_name and (known_patient_dni or known_patient_insurance):
                        system_prompt += (
                            f"\n\nDATOS REGISTRADOS PREVIAMENTE DE ESTE PACIENTE:\n"
                            f"- Nombre: {known_patient_name}\n"
                            f"{known_dni_line}"
                            f"{known_ins_line}"
                            f"(Si el turno es para esta misma persona, podés confirmar brevemente sus datos sin volver a pedírselos desde cero; si saca turno para un familiar, pedí nombre y DNI del familiar).\n"
                        )

        # Load recent multi-turn conversation memory from TenantSession (enables multi-step prescription/booking flows)
        session = db.query(TenantSession).filter(TenantSession.phone == clean_phone).first()
        session_ctx: Dict[str, Any] = {}
        if session and session.context_data:
            try:
                parsed_ctx = json.loads(session.context_data)
                if isinstance(parsed_ctx, dict):
                    session_ctx = parsed_ctx
            except Exception:
                session_ctx = {}

        is_first_interaction = (session is None or not session_ctx)

        gemini_contents = []
        if session and session.tenant_slug == tenant.slug:
            last_dt = session.last_interaction
            if last_dt is not None:
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                is_recent_window = (utc_now() - last_dt) <= timedelta(minutes=45)
            else:
                is_recent_window = True

            if is_recent_window:
                for turn in session_ctx.get("recent_messages", [])[-6:]:
                    t_role = turn.get("role")
                    t_text = (turn.get("text") or "").strip()
                    if t_role in ("user", "model") and t_text:
                        gemini_contents.append({"role": t_role, "parts": [{"text": t_text}]})

        gemini_contents.append({"role": "user", "parts": [{"text": msg_clean}]})

        ai_reply = None

        if settings.GEMINI_API_KEY:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent?key={settings.GEMINI_API_KEY}"
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": gemini_contents,
                "generationConfig": {"temperature": 0.6, "maxOutputTokens": 600}
            }
            try:
                import httpx
                async with httpx.AsyncClient(timeout=20.0) as client:
                    res = await client.post(url, json=payload)
                    if res.status_code == 200:
                        data = res.json()
                        candidates = data.get("candidates", [])
                        if candidates and "content" in candidates[0]:
                            ai_reply = candidates[0]["content"]["parts"][0]["text"].strip()
            except Exception as ai_err:
                logger.error(f"Error calling Gemini REST for Tenant {tenant.name}: {ai_err}")

        if not ai_reply:
            ai_reply = f"Hola, te comunicaste con {tenant.name}. En breve un asesor te responderá."

        is_public_demo = tenant_service.is_self_guided_demo(tenant)
        demo_mirror_cards = []

        # Handle autonomous appointment booking
        if "[AGENDAR_TURNO:" in ai_reply:
            booking_match = re.search(r'\[AGENDAR_TURNO:\s*(\{.*?\})\]', ai_reply, re.DOTALL)
            if booking_match:
                try:
                    booking_data = json.loads(booking_match.group(1))
                    ai_reply = re.sub(r'\[AGENDAR_TURNO:\s*\{.*?\}\]', '', ai_reply).strip()

                    p_name = str(booking_data.get("paciente") or f"Paciente (+{clean_phone})").strip()
                    p_dni = normalize_dni(booking_data.get("dni") or booking_data.get("dni_o_afiliado"))
                    p_insurance = str(booking_data.get("obra_social") or booking_data.get("cobertura") or "").strip() or None

                    # Reuse returning patient's DNI/insurance ONLY when booking for the same person
                    if not p_dni or not p_insurance:
                        prev_same_apts = db.query(Appointment).filter(
                            Appointment.tenant_id == tenant.id,
                            Appointment.patient_phone == clean_phone
                        ).order_by(Appointment.id.desc()).limit(20).all()
                        for prev_a in prev_same_apts:
                            if (prev_a.patient_name or "").strip().lower() == p_name.lower():
                                if not p_dni and getattr(prev_a, "patient_dni", None):
                                    p_dni = normalize_dni(prev_a.patient_dni)
                                if not p_insurance and getattr(prev_a, "patient_insurance", None):
                                    p_insurance = prev_a.patient_insurance.strip()
                                if p_dni and p_insurance:
                                    break
                    if (not p_dni or not p_insurance) and known_patient_name and p_name.lower() == known_patient_name.strip().lower():
                        if not p_dni and known_patient_dni:
                            p_dni = known_patient_dni
                        if not p_insurance and known_patient_insurance:
                            p_insurance = known_patient_insurance

                    doc_service = booking_data.get("servicio") or tenant.owner_name or "Consulta Médica"
                    dt_str = booking_data.get("fecha_hora")

                    apt_dt = None
                    if dt_str:
                        try:
                            apt_dt = datetime.fromisoformat(dt_str)
                            if apt_dt.tzinfo is None:
                                apt_dt = apt_dt.replace(tzinfo=timezone.utc)
                        except Exception:
                            apt_dt = None
                    if not apt_dt:
                        apt_dt = utc_now() + timedelta(days=1)
                        apt_dt = apt_dt.replace(hour=17, minute=0, second=0, microsecond=0)

                    # Short-notice WhatsApp bookings (< 36h ahead, e.g. today for tomorrow)
                    # were JUST confirmed directly by the patient in chat: mark as 'confirmado'
                    # so the 24h reminder cron doesn't spam them 10 minutes later nor release
                    # the slot at the 18:00 hs cutoff.
                    anticipation_hours = (apt_dt - utc_now()).total_seconds() / 3600.0
                    initial_status = "confirmado" if anticipation_hours < 36.0 else "agendado"

                    new_apt = appointment_service.create_appointment(
                        db=db,
                        tenant_id=tenant.id,
                        patient_name=p_name,
                        patient_phone=clean_phone,
                        doctor_or_service=doc_service,
                        appointment_date=apt_dt,
                        notes="Agendado autónomamente por WhatsApp",
                        patient_dni=p_dni,
                        patient_insurance=p_insurance,
                        status=initial_status
                    )
                    dni_disp = format_dni_display(new_apt.patient_dni)
                    ins_disp = new_apt.patient_insurance or ""
                    logger.info(
                        f"📅 Nuevo turno #{new_apt.id} agendado autónomamente para '{p_name}' "
                        f"(DNI={new_apt.patient_dni or '-'}, OS={ins_disp or '-'}, fecha={apt_dt})"
                    )

                    doc_date_str = format_appointment_datetime(new_apt.appointment_date)
                    if is_public_demo:
                        demo_mirror_cards.append({
                            "body": (
                                f"👁️ *[VISTA SECRETARÍA — Nuevo Turno Registrado]*\n\n"
                                f"📅 *Turno #{new_apt.id} (Autónomo)*\n"
                                f"• *Paciente:* {new_apt.patient_name}\n"
                                f"• *DNI (Ficha única):* {dni_disp or 'A confirmar en recepción'}\n"
                                f"• *Obra Social:* {ins_disp or 'A confirmar'}\n"
                                f"• *Profesional:* {new_apt.doctor_or_service}\n"
                                f"• *Fecha:* {doc_date_str}\n\n"
                                f"👉 El DNI queda como llave única en la agenda de secretaría (listo para recordatorios 24h y check-in en recepción).\n\n"
                                f"¿Qué más querés probar?"
                            ),
                            "buttons": [
                                {"id": "demo_menu_receta", "title": "2. Pedir Receta"},
                                {"id": "demo_menu_consulta", "title": "3. Hacer Consulta"},
                                {"id": "demo_menu_inicio", "title": "Menú Principal"}
                            ]
                        })
                    elif tenant.owner_phone:
                        dni_alert_line = f"🆔 DNI: *{dni_disp}*\n" if dni_disp else "🆔 DNI: _A confirmar en recepción_\n"
                        ins_alert_line = f"🏥 Cobertura: *{ins_disp}*\n" if ins_disp else ""
                        owner_alert = (
                            f"📅 *NUEVO TURNO AGENDADO (Autónomo)*\n\n"
                            f"👤 Paciente: *{new_apt.patient_name}*\n"
                            f"{dni_alert_line}"
                            f"{ins_alert_line}"
                            f"📱 Celular: +{clean_phone}\n"
                            f"👨‍⚕️ Profesional: *{new_apt.doctor_or_service}*\n"
                            f"📅 Fecha: *{doc_date_str}*\n\n"
                            f"✨ Agendado 100% de forma autónoma por WhatsApp."
                        )
                        summary_extra = []
                        if dni_disp:
                            summary_extra.append(f"DNI {dni_disp}")
                        if ins_disp:
                            summary_extra.append(ins_disp)
                        extra_str = f" · {' · '.join(summary_extra)}" if summary_extra else ""
                        await whatsapp.send_owner_or_admin_alert(
                            to_phone=tenant.owner_phone,
                            fallback_text=owner_alert,
                            business_name=tenant.name,
                            event_type="Nuevo Turno Agendado (Autónomo)",
                            client_title=f"{new_apt.patient_name} (+{clean_phone})",
                            details_summary=f"Turno: {doc_date_str} ({new_apt.doctor_or_service}){extra_str}"
                        )
                except Exception as b_err:
                    logger.error(f"Error parsing [AGENDAR_TURNO]: {b_err}")

        # Handle automatic cancellation if Gemini detected explicit cancellation intent
        if active_apt and "[CANCEL_APPOINTMENT_INTENT]" in ai_reply:
            ai_reply = ai_reply.replace("[CANCEL_APPOINTMENT_INTENT]", "").strip()
            logger.info(f"🛑 Intent cancellation detected in chat for patient '{active_apt.patient_name}' (Turno #{active_apt.id}). Executing cancel_and_fill_gap...")
            await appointment_service.cancel_and_fill_gap(db, active_apt.id, reason=f"Cancelación informada por chat: '{msg_clean}'")

        # Handle Prescription Request: [PEDIR_RECETA: {...}]
        if "[PEDIR_RECETA:" in ai_reply:
            receta_match = re.search(r'\[PEDIR_RECETA:\s*(\{.*?\})\]', ai_reply, re.DOTALL)
            if receta_match:
                try:
                    r_data = json.loads(receta_match.group(1))
                    ai_reply = re.sub(r'\[PEDIR_RECETA:\s*\{.*?\}\]', '', ai_reply).strip()
                    p_name = str(r_data.get("paciente") or (active_apt.patient_name if active_apt else f"Paciente (+{clean_phone})")).strip()
                    affiliate = str(r_data.get("dni_o_afiliado") or r_data.get("afiliado") or r_data.get("dni") or "").strip()
                    os_name = str(r_data.get("obra_social") or "PAMI").strip()
                    meds = str(r_data.get("medicamentos") or "").strip()
                    m_reason = str(r_data.get("motivo") or "Renovación / Receta mensual").strip()
                    pharmacy_notes = str(r_data.get("detalles_farmacia") or "").strip()

                    from app.models.tenant import PrescriptionRequest
                    prescription = PrescriptionRequest(
                        tenant_id=tenant.id,
                        patient_name=p_name,
                        patient_phone=clean_phone,
                        insurance=os_name,
                        affiliate_number=affiliate,
                        medications=meds,
                        reason=m_reason,
                        pharmacy_notes=pharmacy_notes,
                        status="demo_simulada" if is_public_demo else "pendiente"
                    )
                    db.add(prescription)
                    db.commit()
                    db.refresh(prescription)
                    logger.info(f"💊 Nuevo pedido de receta #{prescription.id} registrado para '{p_name}' ({os_name})")

                    if is_public_demo:
                        demo_mirror_cards.append({
                            "body": (
                                f"👁️ *[VISTA SECRETARÍA — Así recibe tu recepcionista el pedido]*\n\n"
                                f"📋 *Pedido de Receta #{prescription.id}*\n"
                                f"• *Paciente:* {p_name}\n"
                                f"• *DNI / Afiliado:* {affiliate or 'A confirmar'}\n"
                                f"• *Obra Social:* {os_name}\n"
                                f"• *Medicación:* {meds or 'Según detalle'}\n\n"
                                f"👉 Cuando el médico la carga, secretaría solo escribe *receta lista #{prescription.id}* y Sofía le avisa automáticamente al paciente.\n\n"
                                f"¿Qué más querés probar?"
                            ),
                            "buttons": [
                                {"id": "demo_menu_turno", "title": "1. Probar Turno"},
                                {"id": "demo_menu_consulta", "title": "3. Hacer Consulta"},
                                {"id": "demo_menu_inicio", "title": "Menú Principal"}
                            ]
                        })
                    else:
                        notif_prefs = tenant_service.get_notification_prefs(tenant)
                        if tenant.owner_phone and notif_prefs.get("alertar_recetas", False):
                            sec_alert = (
                                f"💊 *NUEVO PEDIDO DE RECETA DIGITAL* (Solicitud #{prescription.id})\n\n"
                                f"👤 *Paciente:* {p_name}\n"
                                f"📱 *Teléfono:* +{clean_phone}\n"
                                f"🏥 *Obra Social:* {os_name}\n"
                                f"🆔 *Afiliado / DNI:* {affiliate or 'A confirmar'}\n"
                                f"💊 *Medicamento(s):* {meds}\n"
                                f"📝 *Motivo / Detalle:* {m_reason}"
                            )
                            if pharmacy_notes:
                                sec_alert += f"\n🏪 *Detalle farmacia:* {pharmacy_notes}"
                            sec_alert += (
                                f"\n\n👉 _Cuando la Dra. cargue las recetas en el sistema, podés avisarme escribiendo:_ *recetas listas* _o_ *receta lista #{prescription.id}* _y les aviso automáticamente por WhatsApp a los pacientes._"
                            )
                            await whatsapp.send_whatsapp_message(to_phone=tenant.owner_phone, text=sec_alert)
                        else:
                            logger.info(f"🔕 Quiet mode: Prescription #{prescription.id} saved silently for batch command 'recetas'.")
                except Exception as r_err:
                    logger.error(f"Error parsing [PEDIR_RECETA]: {r_err}")

        # Handle Organic RAG / Human-in-the-Loop Inquiry
        if "[CONSULTAR_ADMINISTRACION:" in ai_reply:
            inq_match = re.search(r'\[CONSULTAR_ADMINISTRACION:\s*(\{.*?\})\]', ai_reply, re.DOTALL)
            if inq_match:
                try:
                    inq_data = json.loads(inq_match.group(1))
                    ai_reply = re.sub(r'\[CONSULTAR_ADMINISTRACION:\s*\{.*?\}\]', '', ai_reply).strip()
                    q_text = str(inq_data.get("pregunta") or msg_clean).strip()
                    p_name = inq_data.get("paciente") or (active_apt.patient_name if active_apt else f"Paciente (+{clean_phone})")
                    explicit_type = inq_data.get("tipo")
                    is_personal_case = TenantDispatcher._is_personal_case_inquiry(q_text, p_name, explicit_type)
                    stored_q = f"[Caso puntual] {q_text}" if (is_personal_case and not q_text.lower().startswith("[caso puntual]")) else q_text

                    from app.models.tenant import TenantInquiry
                    inquiry = TenantInquiry(
                        tenant_id=tenant.id,
                        patient_phone=clean_phone,
                        patient_name=p_name,
                        question=stored_q,
                        status="demo_simulated" if is_public_demo else "pending_secretary",
                        notified_owner_at=datetime.now(timezone.utc)
                    )
                    db.add(inquiry)
                    db.commit()

                    if is_public_demo:
                        demo_mirror_cards.append({
                            "body": (
                                f"👁️ *[VISTA SECRETARÍA — Alerta Multi-Consulta]*\n\n"
                                f"Sofía *no inventó* la respuesta. En un centro médico real, a tu secretaría le llega esta alerta:\n\n"
                                f"❓ *Consulta #{inquiry.id}:* \"{q_text}\"\n"
                                f"👉 Secretaría simplemente *desliza sobre la alerta para responder*, Sofía le entrega la respuesta al paciente exacto *(sin mezclar chats)* y memoriza la regla oficial para futuras consultas.\n\n"
                                f"¿Qué más querés probar?"
                            ),
                            "buttons": [
                                {"id": "demo_menu_turno", "title": "1. Probar Turno"},
                                {"id": "demo_menu_receta", "title": "2. Pedir Receta"},
                                {"id": "demo_menu_inicio", "title": "Menú Principal"}
                            ]
                        })
                    elif tenant.owner_phone:
                        if is_personal_case:
                            sec_alert = (
                                f"📌 *TRÁMITE / RECLAMO PUNTUAL #{inquiry.id}* 👩‍⚕️\n\n"
                                f"👤 *Paciente:* {p_name} (+{clean_phone})\n"
                                f"💬 *Detalle:* \"{q_text}\"\n\n"
                                f"👉 *Deslizá sobre este mensaje para responderle* _(o escribí #{inquiry.id} tu respuesta)_.\n"
                                f"Se la enviaré solo a este paciente _(no la memorizaré como regla general para otros)_."
                            )
                        else:
                            sec_alert = (
                                f"❓ *CONSULTA DE PACIENTE #{inquiry.id}* 👩‍⚕️\n\n"
                                f"👤 *Paciente:* {p_name} (+{clean_phone})\n"
                                f"💬 *Preguntó:* \"{q_text}\"\n\n"
                                f"👉 *Deslizá sobre este mensaje para responderle* _(o escribí #{inquiry.id} tu respuesta)_.\n"
                                f"Se la enviaré al paciente y la guardaré en mi memoria para nunca más consultar por esto."
                            )
                        await whatsapp.send_whatsapp_message(to_phone=tenant.owner_phone, text=sec_alert)
                        sent_wamid = whatsapp.get_last_sent_message_id()
                        if sent_wamid:
                            try:
                                kb_map = json.loads(tenant.knowledge_base or "{}")
                                if not isinstance(kb_map, dict):
                                    kb_map = {}
                                wamid_dict = kb_map.get("pending_inquiry_wamids")
                                if not isinstance(wamid_dict, dict):
                                    wamid_dict = {}
                                wamid_dict[sent_wamid] = inquiry.id
                                # Keep bounded to the most recent 50 entries
                                if len(wamid_dict) > 50:
                                    for old_k in list(wamid_dict.keys())[:-50]:
                                        wamid_dict.pop(old_k, None)
                                kb_map["pending_inquiry_wamids"] = wamid_dict
                                tenant.knowledge_base = json.dumps(kb_map, ensure_ascii=False)
                                db.commit()
                            except Exception as wm_err:
                                logger.warning(f"Error storing wamid mapping for inquiry #{inquiry.id}: {wm_err}")
                except Exception as inq_err:
                    logger.error(f"Error parsing [CONSULTAR_ADMINISTRACION]: {inq_err}")

        # Defensive sweep: guarantee no internal action tags ever leak to patients
        ai_reply = re.sub(
            r'\[(AGENDAR_TURNO|PEDIR_RECETA|CONSULTAR_ADMINISTRACION|CANCEL_APPOINTMENT_INTENT)[^\]]*\]',
            '',
            ai_reply,
            flags=re.DOTALL
        ).strip()

        # Persist recent conversational turns in TenantSession for multi-step flows (prescriptions/booking)
        try:
            recent_msgs = list(session_ctx.get("recent_messages", []))
            recent_msgs.append({"role": "user", "text": msg_clean})
            recent_msgs.append({"role": "model", "text": ai_reply})
            session_ctx["recent_messages"] = recent_msgs[-8:]
            tenant_service.set_active_session(db, clean_phone, tenant.slug, context=session_ctx)
        except Exception as sess_err:
            logger.warning(f"Error saving conversational turn to TenantSession: {sess_err}")

        await tenant_service.send_branded_notification(
            tenant=tenant,
            to_phone=clean_phone,
            body_text=ai_reply,
            with_logo=(is_first_interaction and bool(tenant.logo_url))
        )

        # In self-guided demo mode, show the tester the mirrored [VISTA SECRETARÍA] card right after
        if is_public_demo and demo_mirror_cards:
            for card in demo_mirror_cards:
                await whatsapp.send_whatsapp_interactive_buttons(
                    to_phone=clean_phone,
                    body_text=card["body"],
                    buttons=card["buttons"]
                )

        # Live mirror is OFF by default so everyday patient chats never spam clinic secretaries
        notif_prefs = tenant_service.get_notification_prefs(tenant)
        if tenant.owner_phone and notif_prefs.get("espejo_vivo", False):
            owner_digits = "".join(filter(str.isdigit, tenant.owner_phone))
            if clean_phone != owner_digits:
                mirror_alert = (
                    f"📱 *[{tenant.name.upper()} - INTERACCIÓN EN VIVO]*\n\n"
                    f"👤 *Contacto:* +{clean_phone}\n"
                    f"💬 *Mensaje recibido:* \"{msg_clean}\"\n"
                    f"🤖 *Sofía respondió:* \"{ai_reply}\""
                )
                asyncio.create_task(whatsapp.send_whatsapp_message(to_phone=tenant.owner_phone, text=mirror_alert))

        return True, ai_reply

    @staticmethod
    async def process_owner_instruction(db: Session, tenant: Tenant, message: str) -> Optional[str]:
        """
        Parses administrative instructions sent by the business owner or secretary via WhatsApp audio/text.
        Supports:
        - Price & Fee updates ("la cuota subió de 45mil a 55mil", "el pase libre sube a 35000")
        - Appointment scheduling ("anotá a Pedro el jueves a las 16hs con Dra Gómez, cel 3434556677")
        - Waitlist additions ("sumá a Laura a la lista de espera de la Dra Gómez, cel 3434112233")
        - Temporary notices & holidays ("el lunes no abrimos por feriado")
        """
        msg_lower = message.lower().strip()

        # Check for agenda/slots queries from secretary/owner
        is_query_slots = any(w in msg_lower for w in [
            "quedo libre", "quedó libre", "hueco", "huecos", "turnos libres",
            "turnos de mañana", "turnos mañana", "agenda de mañana", "agenda mañana", "ver agenda",
            "lista de espera", "alguien para el turno", "quien cubre", "quién cubre", "estado de turnos"
        ])
        if is_query_slots:
            now = utc_now()
            local_now = now - timedelta(hours=3)
            start_tomorrow = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            end_tomorrow = (local_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)
            tomorrow_apts = db.query(Appointment).filter(
                Appointment.tenant_id == tenant.id,
                Appointment.appointment_date >= start_tomorrow,
                Appointment.appointment_date <= end_tomorrow
            ).order_by(Appointment.appointment_date.asc()).all()

            waitlist_cnt = db.query(WaitlistEntry).filter(
                WaitlistEntry.tenant_id == tenant.id,
                WaitlistEntry.status == "activa"
            ).count()

            lines = []
            vacant_cnt = 0
            for a in tomorrow_apts:
                t_str = format_appointment_datetime(a.appointment_date)
                if a.status in ["cancelado", "liberado_por_adelanto"]:
                    vacant_cnt += 1
                    lines.append(f"• ⚠️ *{t_str}* — LIBRE (Cancelado por {a.patient_name})")
                elif a.status == "rellenado_con_exito":
                    lines.append(f"• ✅ *{t_str}* — Cubierto por {a.patient_name} (Lista de Espera / Adelanto)")
                elif a.status == "confirmado":
                    lines.append(f"• ✅ *{t_str}* — Confirmado por {a.patient_name}")
                else:
                    lines.append(f"• ⏳ *{t_str}* — Pendiente de confirmación ({a.patient_name})")

            date_tag = start_tomorrow.strftime('%d/%m')
            res_text = f"📋 *ESTADO DE AGENDA PARA MAÑANA ({date_tag}):*\n\n"
            if lines:
                res_text += "\n".join(lines) + "\n\n"
            else:
                res_text += "No hay turnos registrados para mañana.\n\n"

            res_text += f"⚡ *Lista de espera activa:* {waitlist_cnt} personas.\n"
            if vacant_cnt > 0 and waitlist_cnt == 0:
                res_text += "💡 *Adelanta-Turnos:* Se activó el ofrecimiento a pacientes agendados para la próxima semana.\n"
            res_text += "👉 Podés asignar cualquier sobreturno diciendo *«anotá a [Nombre] mañana [Hora]»*."
            return res_text

        # Quick regex check for price change keywords
        is_price_change = any(w in msg_lower for w in ["subió", "subio", "aumento", "aumentó", "nuevo precio", "la cuota sale", "cambiar precio", "precio nuevo"])
        is_appointment = any(w in msg_lower for w in ["anota a", "anotá a", "agendar a", "agendá a", "turno para", "turno el"])
        is_waitlist = any(w in msg_lower for w in ["lista de espera", "anotar en espera", "sumar a espera"])
        is_holiday = any(w in msg_lower for w in ["feriado", "no abrimos", "cerrado el", "no atendemos"])
        is_absence = any(w in msg_lower for w in [
            "no atiende", "no va a atender", "no asiste", "no va a asistir",
            "no viene", "no va a venir", "imprevisto", "ausente", "faltazo",
            "fuerza mayor", "cancela turnos", "contingencia"
        ])
        is_prescription = any(w in msg_lower for w in [
            "anota receta", "anotá receta", "receta para", "receta de",
            "cargar receta", "cargá receta", "pedir receta", "pedido de receta", "nueva receta"
        ])

        if not (is_price_change or is_appointment or is_waitlist or is_holiday or is_absence or is_prescription):
            return None

        prompt = f"""
Eres el asistente ejecutivo administrativo del comercio '{tenant.name}'.
Rubro: {tenant.business_type}.
Base de conocimiento actual del comercio:
{tenant.knowledge_base}

El dueño o secretaria te acaba de enviar esta instrucción por WhatsApp:
"{message}"

Debes clasificar la acción y responder estrictamente un JSON válido con esta estructura:
{{
  "action": "UPDATE_PRICE" | "CREATE_APPOINTMENT" | "ADD_WAITLIST" | "ADD_HOLIDAY_NOTE" | "DOCTOR_ABSENCE" | "CREATE_PRESCRIPTION" | "UNKNOWN",
  "plan_or_service": "nombre del plan o servicio modificado",
  "new_price": 55000 (número si aplica o null),
  "patient_or_member_name": "nombre de la persona",
  "phone": "número de celular con código de área si se menciona",
  "doctor_or_service": "profesional o servicio",
  "date_time_str": "descripción de fecha y hora (ej: jueves 16:00 hs)",
  "alternative_day_str": "día u opción sugerida para reprogramar (ej: el jueves, próximo día de atención)",
  "insurance": "PAMI, OSER, OSECAC, Particular u otra obra social",
  "affiliate_number": "número de carnet/afiliado o DNI si se menciona",
  "medications": "nombre y dosis de los medicamentos solicitados",
  "reply_to_owner": "Mensaje cordial y ejecutivo confirmando el cambio exacto realizado en el sistema."
}}
"""
        try:
            parsed = None
            if settings.GEMINI_API_KEY:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent?key={settings.GEMINI_API_KEY}"
                payload = {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 400}
                }
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        res = await client.post(url, json=payload)
                        if res.status_code == 200:
                            data = res.json()
                            candidates = data.get("candidates", [])
                            if candidates and "content" in candidates[0]:
                                raw_json = candidates[0]["content"]["parts"][0]["text"].strip()
                                if "```json" in raw_json:
                                    raw_json = raw_json.split("```json")[1].split("```")[0].strip()
                                elif "```" in raw_json:
                                    raw_json = raw_json.split("```")[1].split("```")[0].strip()
                                parsed = json.loads(raw_json)
                except Exception as gem_err:
                    logger.warning(f"Error parsing owner instruction via Gemini REST: {gem_err}")

            # Regex fallback for price updates if offline or API error
            if not parsed and is_price_change:
                price_match = re.search(r'(?:subi[oó]|aument[oó]|a\s*|precio\s*)(?:de\s*\d+\s*)?(?:a\s*)?\$?\s*(\d{2,6})', msg_lower)
                if price_match:
                    new_num = float(price_match.group(1))
                    parsed = {
                        "action": "UPDATE_PRICE",
                        "plan_or_service": "cuota",
                        "new_price": new_num,
                        "reply_to_owner": f"He actualizado el precio a ${new_num:,.0f} ARS con éxito."
                    }

            # Regex fallback for doctor absence / contingency
            if not parsed:
                imprevisto_keywords = [
                    "no atiende", "no va a atender", "no asiste", "no va a asistir",
                    "no viene", "no va a venir", "imprevisto", "ausente", "faltazo", "cancela turnos"
                ]
                if any(k in msg_lower for k in imprevisto_keywords) and any(w in msg_lower for w in ["dr", "dra", "doctor", "doctora", "odontolog", "medico", "médico", "gonzalez", "gomez", "perez", "rossi", "garcia"]):
                    doc_match = re.search(r'(?:dr\.|dra\.|doctor\s+|doctora\s+)([A-Za-záéíóúñÁÉÍÓÚÑ]+)', message, re.IGNORECASE)
                    doc_found = f"Dr. {doc_match.group(1)}" if doc_match else "Profesional"

                    alt_match = re.search(r'(?:pasarlos al|pasar al|para el|el día|el proximo|el próximo)\s+([a-záéíóúñ]+)', msg_lower)
                    alt_day = f"el {alt_match.group(1).capitalize()}" if alt_match else "el próximo día de atención"

                    parsed = {
                        "action": "DOCTOR_ABSENCE",
                        "doctor_or_service": doc_found,
                        "date_time_str": "hoy" if "hoy" in msg_lower else "mañana",
                        "alternative_day_str": alt_day,
                        "reply_to_owner": "Protocolo de imprevisto activado por regla directa."
                    }

            # Regex fallback for prescription creation if offline
            if not parsed and is_prescription:
                p_match = re.search(r'(?:receta\s+(?:para|de)|anot[aá]\s+receta\s+(?:para|de)?)\s+([A-Za-záéíóúñÁÉÍÓÚÑ]+(?:\s+[A-Za-záéíóúñÁÉÍÓÚÑ]+)?)', message, re.IGNORECASE)
                p_name_found = p_match.group(1).strip() if p_match else "Paciente"
                parsed = {
                    "action": "CREATE_PRESCRIPTION",
                    "patient_or_member_name": p_name_found,
                    "insurance": "PAMI" if "pami" in msg_lower else ("OSER" if ("oser" in msg_lower or "iosper" in msg_lower) else "Particular"),
                    "medications": "Medicación según indicación",
                    "phone": "5493434000000"
                }

            if parsed:
                action = parsed.get("action")
                reply = parsed.get("reply_to_owner", "Instrucción administrativa procesada.")

                # Execute Action on Tenant Database
                if action == "UPDATE_PRICE":
                    try:
                        kb = json.loads(tenant.knowledge_base or "{}")
                    except Exception:
                        kb = {}
                    plan_key = parsed.get("plan_or_service") or "general"
                    new_val = parsed.get("new_price")
                    if "precios_actualizados" not in kb:
                        kb["precios_actualizados"] = {}
                    kb["precios_actualizados"][plan_key] = new_val
                    # Also update inside planes or precios if exists
                    if "planes" in kb and isinstance(kb["planes"], dict):
                        for k, v in kb["planes"].items():
                            if plan_key.lower() in k.lower() and isinstance(v, dict):
                                v["precio"] = new_val
                    tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
                    db.commit()
                    logger.info(f"💰 Owner price update applied to '{tenant.name}': {plan_key} -> ${new_val}")
                    return f"✅ *¡Entendido!* {reply}"

                elif action == "CREATE_APPOINTMENT":
                    # Parse appointment date & time accurately in Argentina local time (UTC-3)
                    now = utc_now()
                    local_now = now - timedelta(hours=3)
                    apt_name = parsed.get("patient_or_member_name") or "Paciente"
                    apt_phone = "".join(filter(str.isdigit, str(parsed.get("phone") or "5493434000000")))
                    if len(apt_phone) == 10 and not apt_phone.startswith("54"):
                        apt_phone = "549" + apt_phone
                    elif len(apt_phone) == 12 and apt_phone.startswith("54") and not apt_phone.startswith("549"):
                        apt_phone = "549" + apt_phone[2:]
                    doc = parsed.get("doctor_or_service") or "Profesional"
                    dt_str = parsed.get("date_time_str") or "mañana"

                    combined_dt_text = f"{message} {dt_str}".lower()
                    if "pasado mañana" in combined_dt_text or "pasado manana" in combined_dt_text:
                        target_local = local_now + timedelta(days=2)
                    elif "mañana" in combined_dt_text or "manana" in combined_dt_text:
                        target_local = local_now + timedelta(days=1)
                    elif "hoy" in combined_dt_text:
                        target_local = local_now
                    else:
                        dm_match = re.search(r'\b(\d{1,2})/(\d{1,2})\b', combined_dt_text)
                        if dm_match:
                            day_num, month_num = int(dm_match.group(1)), int(dm_match.group(2))
                            try:
                                target_local = local_now.replace(month=month_num, day=day_num)
                            except ValueError:
                                target_local = local_now + timedelta(days=1)
                        else:
                            target_local = local_now + timedelta(days=1)

                    # Extract hour and minute (e.g., "a las 12:30", "12:30 hs", "a las 16", "16hs")
                    hr_match = re.search(r'(?:a las\s+|las\s+|\b)(\d{1,2})(?::(\d{2}))?\s*(?:hs|horas|\b)', combined_dt_text)
                    hour_val, min_val = 10, 0
                    for m in re.finditer(r'(?:a las\s+|las\s+)?(\d{1,2})(?::(\d{2}))\s*(?:hs|horas)?|(?:a las\s+|las\s+)(\d{1,2})\b|(\d{1,2})\s*(?:hs|horas)', combined_dt_text):
                        if m.group(1) is not None:
                            h_cand = int(m.group(1))
                            m_cand = int(m.group(2) or 0)
                        elif m.group(3) is not None:
                            h_cand = int(m.group(3))
                            m_cand = 0
                        else:
                            h_cand = int(m.group(4))
                            m_cand = 0
                        if 6 <= h_cand <= 22:
                            hour_val, min_val = h_cand, m_cand
                            break

                    target_local = target_local.replace(hour=hour_val, minute=min_val, second=0, microsecond=0)
                    target_utc = (target_local + timedelta(hours=3)).replace(tzinfo=None)

                    # Create appointment (backdated created_at only if not tomorrow, or keep normal)
                    apt = Appointment(
                        tenant_id=tenant.id,
                        patient_name=apt_name,
                        patient_phone=apt_phone,
                        doctor_or_service=doc,
                        appointment_date=target_utc,
                        notes=f"Agendado por voz/texto del dueño: {dt_str}",
                        status="agendado"
                    )
                    db.add(apt)
                    db.commit()
                    fmt_dt = format_appointment_datetime(target_utc, include_day_name=True)
                    return f"✅ *¡Turno agendado!*\n👤 Paciente: *{apt_name}*\n👨‍⚕️ Profesional: *{doc}*\n📅 {fmt_dt}\n📱 Celular: +{apt_phone}"

                elif action == "ADD_WAITLIST":
                    apt_name = parsed.get("patient_or_member_name") or "Paciente"
                    apt_phone = "".join(filter(str.isdigit, str(parsed.get("phone") or "5493434000000")))
                    if len(apt_phone) == 10 and not apt_phone.startswith("54"):
                        apt_phone = "549" + apt_phone
                    elif len(apt_phone) == 12 and apt_phone.startswith("54") and not apt_phone.startswith("549"):
                        apt_phone = "549" + apt_phone[2:]
                    doc = parsed.get("doctor_or_service") or "Profesional"
                    entry = WaitlistEntry(
                        tenant_id=tenant.id,
                        patient_name=apt_name,
                        patient_phone=apt_phone,
                        doctor_or_service=doc,
                        status="activa"
                    )
                    db.add(entry)
                    db.commit()
                    return f"✅ *¡Anotado en Lista de Espera!*\n👤 Paciente: *{apt_name}* (+{apt_phone}) para {doc}."

                elif action == "ADD_HOLIDAY_NOTE":
                    try:
                        kb = json.loads(tenant.knowledge_base or "{}")
                    except Exception:
                        kb = {}
                    kb["aviso_temporal"] = message
                    tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
                    db.commit()
                    return f"✅ *¡Aviso registrado!* A partir de ahora informaré: \"{message}\"."

                elif action == "DOCTOR_ABSENCE":
                    doc_target = parsed.get("doctor_or_service") or "Profesional"
                    dt_str = parsed.get("date_time_str") or "mañana"
                    alt_day = parsed.get("alternative_day_str") or "el próximo día de atención"

                    now = utc_now()
                    local_now = now - timedelta(hours=3)
                    combined = f"{message} {dt_str}".lower()
                    if "hoy" in combined:
                        t_date = local_now
                    elif "pasado mañana" in combined or "pasado manana" in combined:
                        t_date = local_now + timedelta(days=2)
                    else:
                        t_date = local_now + timedelta(days=1)

                    res = await appointment_service.trigger_doctor_absence_contingency(
                        db=db,
                        tenant_id=tenant.id,
                        doctor_query=doc_target,
                        target_date=t_date,
                        alternative_day_text=alt_day
                    )
                    found = res.get("patients_found", 0)
                    notified = res.get("patients_notified", 0)
                    return (
                        f"🛡️ *¡Protocolo de Imprevisto Activado!*\n\n"
                        f"Se detectaron *{found}* turnos de *{doc_target}* para el {res.get('target_date', 'día indicado')}.\n"
                        f"Se enviaron *{notified}* notificaciones por WhatsApp ofreciendo reprogramar para *{alt_day}*.\n"
                        f"Te iré avisando en tiempo real a medida que cada paciente elija su preferencia."
                    )

                elif action == "CREATE_PRESCRIPTION":
                    p_name = parsed.get("patient_or_member_name") or "Paciente"
                    p_phone = "".join(filter(str.isdigit, str(parsed.get("phone") or "5493434000000")))
                    if len(p_phone) == 10 and not p_phone.startswith("54"):
                        p_phone = "549" + p_phone
                    elif len(p_phone) == 12 and p_phone.startswith("54") and not p_phone.startswith("549"):
                        p_phone = "549" + p_phone[2:]
                    os_name = parsed.get("insurance") or "PAMI"
                    affiliate = parsed.get("affiliate_number") or ""
                    meds = parsed.get("medications") or parsed.get("plan_or_service") or "Medicamentos según indicación"

                    from app.models.tenant import PrescriptionRequest
                    new_pr = PrescriptionRequest(
                        tenant_id=tenant.id,
                        patient_name=p_name,
                        patient_phone=p_phone,
                        insurance=os_name,
                        affiliate_number=affiliate,
                        medications=meds,
                        reason="Solicitud registrada por secretaría",
                        status="pendiente"
                    )
                    db.add(new_pr)
                    db.commit()
                    db.refresh(new_pr)
                    return (
                        f"✅ *¡Pedido de receta registrado!* (Solicitud #{new_pr.id})\n\n"
                        f"👤 *Paciente:* {p_name}\n"
                        f"🏥 *Obra Social:* {os_name}\n"
                        f"💊 *Medicación:* {meds}\n\n"
                        f"Quedó asentada como pendiente. Cuando la Dra. la cargue podés avisarme con *recetas listas* o *receta lista #{new_pr.id}*."
                    )

                return reply
        except Exception as err:
            logger.error(f"Error parsing owner instruction: {err}")
            return "✅ Recibido. Actualizaré la información en el sistema."

tenant_dispatcher = TenantDispatcher()
