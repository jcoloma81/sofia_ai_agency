import re
import json
import logging
from typing import Optional, List, Dict, Any
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from app.models.tenant import Tenant, Appointment, WaitlistEntry
from app.services import whatsapp
from app.services.tenant_service import tenant_service

logger = logging.getLogger(__name__)

def utc_now():
    return datetime.now(timezone.utc)

def normalize_dni(raw_dni: Optional[str]) -> Optional[str]:
    """
    Normalizes an Argentine DNI / document ID to digits only (e.g. '28.410.520' -> '28410520')
    so WhatsApp, Reception, and future Totem check-in always match reliably.
    Returns None if empty or a placeholder like 'a confirmar' / 'no especificado'.
    """
    if not raw_dni:
        return None
    raw_str = str(raw_dni).strip()
    if not raw_str:
        return None
    low = raw_str.lower()
    if any(p in low for p in ("confirmar", "no especific", "no record", "sin dni", "desconoc", "pendiente", "n/a", "none")):
        return None
    digits = "".join(ch for ch in raw_str if ch.isdigit())
    if len(digits) < 6 or len(digits) > 12:
        return None
    return digits

def format_dni_display(raw_dni: Optional[str]) -> str:
    """Formats a digits-only DNI for readable WhatsApp/report display (e.g. '28410520' -> '28.410.520')."""
    digits = normalize_dni(raw_dni)
    if not digits:
        return ""
    if len(digits) in (7, 8):
        return f"{digits[:-6]}.{digits[-6:-3]}.{digits[-3:]}"
    return digits

def _format_patient_meta_suffix(apt: Appointment) -> str:
    """Builds optional ' · DNI XX.XXX.XXX · Obra Social' suffix for reports without cluttering when absent."""
    parts = []
    dni_fmt = format_dni_display(getattr(apt, "patient_dni", None))
    if dni_fmt:
        parts.append(f"DNI {dni_fmt}")
    ins = (getattr(apt, "patient_insurance", None) or "").strip()
    if ins:
        parts.append(ins)
    return (" · " + " · ".join(parts)) if parts else ""

def format_appointment_datetime(dt: datetime, include_day_name: bool = False) -> str:
    """
    Bulletproof Spanish date formatter for Argentina (UTC-3).
    Converts UTC datetime to Argentina local time and translates day names to Spanish.
    """
    if not dt:
        return ""
    if dt.tzinfo is not None:
        local_dt = dt.astimezone(timezone(timedelta(hours=-3)))
    else:
        local_dt = dt - timedelta(hours=3)

    day_names = {
        0: "Lunes", 1: "Martes", 2: "Miércoles", 3: "Jueves",
        4: "Viernes", 5: "Sábado", 6: "Domingo"
    }
    time_str = local_dt.strftime("%d/%m a las %H:%M hs")
    if include_day_name:
        day_es = day_names.get(local_dt.weekday(), "")
        return f"{day_es} {time_str}"
    return time_str

def _get_booking_anticipation_hours(apt: Appointment) -> Optional[float]:
    """Returns how many hours in advance the appointment was booked relative to its slot date."""
    if not apt.created_at or not apt.appointment_date:
        return None
    apt_dt = apt.appointment_date.replace(tzinfo=timezone.utc) if apt.appointment_date.tzinfo is None else apt.appointment_date
    created_dt = apt.created_at.replace(tzinfo=timezone.utc) if apt.created_at.tzinfo is None else apt.created_at
    return (apt_dt - created_dt).total_seconds() / 3600.0

class AppointmentService:
    """
    Automated Medical & Professional Appointment Engine:
    - 48h & 24h Dual-Stage Scheduled Reminders (CRON)
    - STRICTLY 1-BY-1 'Rellena-Huecos' cascade with timeout (zero double-booking risk)
    - Direct WhatsApp alerts to clinic owners and doctors
    """

    @staticmethod
    def create_appointment(
        db: Session,
        tenant_id: int,
        patient_name: str,
        patient_phone: str,
        doctor_or_service: str,
        appointment_date: datetime,
        notes: Optional[str] = None,
        patient_dni: Optional[str] = None,
        patient_insurance: Optional[str] = None,
        status: str = "agendado"
    ) -> Appointment:
        clean_phone = "".join(filter(str.isdigit, patient_phone))
        clean_dni = normalize_dni(patient_dni)
        clean_insurance = (patient_insurance or "").strip() or None
        if clean_insurance and clean_insurance.lower() in ("none", "null", "n/a", "no especificado", "a confirmar"):
            clean_insurance = None
        apt = Appointment(
            tenant_id=tenant_id,
            patient_name=patient_name.strip(),
            patient_phone=clean_phone,
            patient_dni=clean_dni,
            patient_insurance=clean_insurance,
            doctor_or_service=doctor_or_service.strip(),
            appointment_date=appointment_date,
            status=status,
            confirmation_received_at=utc_now() if status == "confirmado" else None,
            notes=notes
        )
        db.add(apt)
        db.commit()
        db.refresh(apt)
        return apt

    @staticmethod
    def add_to_waitlist(
        db: Session,
        tenant_id: int,
        patient_name: str,
        patient_phone: str,
        doctor_or_service: str,
        preferred_time_range: Optional[str] = None
    ) -> WaitlistEntry:
        clean_phone = "".join(filter(str.isdigit, patient_phone))
        entry = WaitlistEntry(
            tenant_id=tenant_id,
            patient_name=patient_name.strip(),
            patient_phone=clean_phone,
            doctor_or_service=doctor_or_service.strip(),
            preferred_time_range=preferred_time_range or "Cualquier horario disponible",
            status="activa"
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry

    @staticmethod
    async def confirm_appointment(db: Session, appointment_id: int, sender_phone: Optional[str] = None) -> bool:
        apt = db.query(Appointment).filter(Appointment.id == appointment_id).first()
        if not apt:
            return False

        # Cerrojo: Si el turno ya fue cubierto por alguien de la lista de espera o ya está confirmado
        if apt.status in ("rellenado_con_exito", "confirmado"):
            if apt.tenant:
                date_str = format_appointment_datetime(apt.appointment_date)
                clean_sender = "".join(filter(str.isdigit, sender_phone or ""))
                clean_patient = "".join(filter(str.isdigit, apt.patient_phone or ""))
                if clean_sender and clean_sender == clean_patient:
                    msg = (
                        f"Hola *{apt.patient_name}*, te confirmamos que tu turno del *{date_str}* con *{apt.doctor_or_service}* "
                        f"ya se encuentra *100% confirmado y reservado a tu nombre*.\n\n"
                        f"¡Te esperamos puntual!"
                    )
                    await tenant_service.send_branded_notification(apt.tenant, apt.patient_phone, msg)
                    return True
                else:
                    msg = (
                        f"⚠️ Hola! Te informamos que al haber pasado el horario límite de confirmación (18:00 hs), "
                        f"el turno del *{date_str}* ya fue asignado a otro paciente en lista de espera.\n\n"
                        f"Si deseás agendar una nueva fecha, escribinos por este medio y te buscamos lugar enseguida. 🙌"
                    )
                    target_phone = sender_phone or apt.patient_phone
                    if target_phone:
                        await tenant_service.send_branded_notification(apt.tenant, target_phone, msg)
            return False

        # Si el turno estaba 'en_oferta_lista_espera' o 'cancelado' pero NADIE de la lista lo tomó aún,
        # el paciente titular que confirma tarde GANA el turno (Cero Sillas Vacías)
        # y anulamos cualquier oferta abierta en la lista de espera para este turno.
        was_saved_from_cutoff = (apt.status == "en_oferta_lista_espera")

        active_offers = db.query(WaitlistEntry).filter(
            WaitlistEntry.offered_appointment_id == apt.id,
            WaitlistEntry.status == "notificado_oferta"
        ).all()
        for off in active_offers:
            off.status = "activa"  # Vuelve a estar activo en fila para el próximo hueco
            off.offered_appointment_id = None
            off.expires_at = None

        apt.status = "confirmado"
        apt.confirmation_received_at = utc_now()
        db.commit()

        # Send confirmation acknowledgment to patient
        if apt.tenant:
            date_str = format_appointment_datetime(apt.appointment_date)
            notif_prefs = tenant_service.get_notification_prefs(apt.tenant)
            alert_normal_confirm = notif_prefs.get("alertar_confirmaciones", False)
            is_demo = (apt.tenant.slug == "consultorio_avenida" or "demo" in (apt.notes or "").lower())
            if is_demo:
                demo_footer = (
                    "_(Demo en vivo: en este mismo instante secretaría ya recibió tu confirmación automáticamente, sin llamados)._"
                    if (alert_normal_confirm or was_saved_from_cutoff)
                    else "_(Demo en vivo: tu confirmación ya quedó registrada en el tablero de secretaría automáticamente, sin llamados ni ruido en el chat)._"
                )
                msg = (
                    f"¡Perfecto, *{apt.patient_name}*! 🙌 Tu turno del *{date_str}* con *{apt.doctor_or_service}* ya quedó confirmado.\n\n"
                    f"Te esperamos puntual. Recordá traer tu credencial y DNI.\n\n"
                    f"{demo_footer}"
                )
            else:
                msg = (
                    f"¡Perfecto, *{apt.patient_name}*! 🙌 Tu turno del *{date_str}* con *{apt.doctor_or_service}* ya quedó confirmado.\n\n"
                    f"Te esperamos puntual. Si te surge algún imprevisto, avisanos por acá mismo."
                )
            await tenant_service.send_branded_notification(apt.tenant, apt.patient_phone, msg)

            # Notificación a Secretaría:
            # - Rescate post-corte (was_saved_from_cutoff): SIEMPRE inmediato (cambia lista de espera).
            # - Confirmación normal: solo inmediato si la clínica activó 'alertas inmediatas';
            #   en modo silencioso (default) se consolida limpiamente en 'reporte'.
            if apt.tenant.owner_phone and (was_saved_from_cutoff or alert_normal_confirm):
                if was_saved_from_cutoff:
                    sec_text = (
                        f"🎯 *¡Turno confirmado a último momento!*\n\n"
                        f"¡Hola! Te aviso que *{apt.patient_name}* (+{apt.patient_phone}) acaba de confirmar "
                        f"su consulta del *{date_str}* con la *{apt.doctor_or_service}*.\n\n"
                        f"✅ Queda 100% confirmado en agenda. Ya di de baja el ofrecimiento a la lista de espera para no duplicar reservas 🙌"
                    )
                    evt = "Turno Rescatado Post-Corte"
                else:
                    sec_text = (
                        f"✅ *¡Turno confirmado por paciente!*\n\n"
                        f"¡Hola! Te aviso que *{apt.patient_name}* acaba de confirmar su turno de mañana *{date_str}* con la *{apt.doctor_or_service}* (Cel: +{apt.patient_phone}).\n\n"
                        f"👉 Ya podés tildarlo como confirmado en tu libreta o agenda médica 👍"
                    )
                    evt = "Turno Confirmado"

                await whatsapp.send_owner_or_admin_alert(
                    to_phone=apt.tenant.owner_phone,
                    fallback_text=sec_text,
                    business_name=apt.tenant.name,
                    event_type=evt,
                    client_title=f"{apt.patient_name} (+{apt.patient_phone})",
                    details_summary=f"Turno {date_str} confirmado por paciente.",
                    owner_email=apt.tenant.owner_email
                )
            elif apt.tenant.owner_phone:
                logger.info(f"🔕 Quiet mode: Normal confirmation for '{apt.patient_name}' (apt #{apt.id}) saved silently for consolidated 'reporte'.")
        return True

    @staticmethod
    async def offer_slot_to_next_candidate(
        db: Session,
        appointment_id: int,
        timeout_minutes: int = 120
    ) -> Optional[WaitlistEntry]:
        """
        STRICTLY 1-BY-1 CASCADE:
        Offers the liberated appointment to ONLY the next single candidate in line.
        Prevents multiple patients from accepting simultaneously.
        Gives a generous 2-hour window (120 minutes) for the candidate to respond.
        """
        apt = db.query(Appointment).filter(Appointment.id == appointment_id).first()
        if not apt or apt.status in ("rellenado_con_exito", "confirmado"):
            return None

        tenant = apt.tenant
        if not tenant or getattr(tenant, "is_paused", False):
            logger.info(f"⏸️ Waitlist cascade offer skipped: Tenant is paused.")
            return None
        date_str = format_appointment_datetime(apt.appointment_date)

        # Query next candidate (FIFO: oldest registered first)
        # Includes 'activa' OR candidates who declined/expired on a DIFFERENT slot (offered_appointment_id != apt.id)
        from sqlalchemy import or_
        next_cand = db.query(WaitlistEntry).filter(
            WaitlistEntry.tenant_id == tenant.id,
            or_(
                WaitlistEntry.status == "activa",
                (
                    WaitlistEntry.status.in_(["rechazado", "expirada"]) &
                    (WaitlistEntry.offered_appointment_id != apt.id)
                )
            )
        ).order_by(WaitlistEntry.id.asc()).first()

        if not next_cand:
            logger.info(f"ℹ️ No active waitlist candidates for slot #{appointment_id} ({date_str}). Attempting 'Adelanta-Turnos' Fast-Track...")
            # Fallback to Adelanta-Turnos (Fast-Track) for future patients
            fast_track_cand = await AppointmentService.offer_slot_via_fast_track(db, apt.id, timeout_minutes=timeout_minutes)
            if fast_track_cand:
                return fast_track_cand

            logger.info(f"ℹ️ No more candidates (waitlist or future) for slot #{appointment_id} ({date_str})")
            if tenant and tenant.owner_phone:
                await whatsapp.send_whatsapp_message(
                    tenant.owner_phone,
                    f"👋 *Te aviso sobre un turno disponible*\n\n"
                    f"Quedó libre el espacio del *{date_str}* ({apt.doctor_or_service}). "
                    f"Por el momento no hay pacientes en lista de espera ni turnos próximos para adelantar, "
                    f"así que te queda disponible en agenda por si querés asignarlo 🙌"
                )
            return None

        # Lock offer to this candidate with timeout (default 2 hours)
        now = utc_now()
        next_cand.status = "notificado_oferta"
        next_cand.offered_appointment_id = apt.id
        next_cand.offered_at = now
        next_cand.expires_at = now + timedelta(minutes=timeout_minutes)
        db.commit()
        if tenant:
            tenant_service.set_active_session(db, next_cand.patient_phone, tenant.slug)

        time_desc = "2 horas" if timeout_minutes == 120 else f"{timeout_minutes} minutos"

        # Check if candidate also has a future scheduled appointment to mention in template {{6}}
        existing_future = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.patient_phone == next_cand.patient_phone,
            Appointment.status.in_(["agendado", "confirmado"]),
            Appointment.id != apt.id
        ).order_by(Appointment.appointment_date.asc()).first()
        current_booking_desc = (
            format_appointment_datetime(existing_future.appointment_date, include_day_name=True)
            if existing_future else "que solicitaste en nuestra Lista de Espera"
        )

        # Split date_str ("18/10 a las 09:30 hs") into day and hour for adelanta_turno_v1 ({{3}} and {{4}})
        full_day_str = format_appointment_datetime(apt.appointment_date, include_day_name=True)
        if " a las " in full_day_str:
            tpl_day_part, tpl_hour_part = full_day_str.split(" a las ", 1)
            tpl_hour_part = tpl_hour_part.replace(" hs", "").strip()
        else:
            tpl_day_part, tpl_hour_part = date_str, "horario asignado"

        offer_text = (
            f"Hola *{next_cand.patient_name}* 👋 Te escribimos de *{tenant.name}*.\n\n"
            f"Se acaba de liberar un horario para el *{date_str}* con *{apt.doctor_or_service}*, "
            f"y como estabas en nuestra lista de espera queríamos ofrecértelo primero.\n\n"
            f"Si te sirve, confirmalo dentro de las próximas *{time_desc}* así te lo reservamos enseguida 🙌"
        )
        buttons = [
            {"id": f"claim_apt_{apt.id}_{next_cand.id}", "title": "TOMAR TURNO"},
            {"id": f"reject_apt_{apt.id}_{next_cand.id}", "title": "NO, PASO"}
        ]
        await whatsapp.send_whatsapp_interactive_buttons(
            to_phone=next_cand.patient_phone,
            body_text=tenant_service.format_branded_message(tenant, offer_text),
            buttons=buttons,
            header_text=f"🏥 {tenant.name[:30]}",
            template_name="adelanta_turno_v1",
            template_body_params=[
                next_cand.patient_name,
                tenant.name,
                tpl_day_part,
                tpl_hour_part,
                apt.doctor_or_service,
                current_booking_desc
            ]
        )

        logger.info(f"⚡ Rellena-Huecos 1-by-1: Slot {date_str} offered to '{next_cand.patient_name}' (Expires in {time_desc})")
        return next_cand

    @staticmethod
    async def cancel_and_fill_gap(
        db: Session,
        appointment_id: int,
        reason: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Triggered when a patient cancels or says they cannot attend.
        1. Marks original appointment as 'cancelado'.
        2. Acknowledges patient cancellation politely.
        3. Alerts the clinic owner / doctor immediately.
        4. Triggers the STRICT 1-by-1 waitlist cascade.
        """
        apt = db.query(Appointment).filter(Appointment.id == appointment_id).first()
        if not apt:
            return {"status": "error", "message": "Turno no encontrado"}

        apt.status = "cancelado"
        db.commit()

        tenant = apt.tenant
        date_str = format_appointment_datetime(apt.appointment_date)

        # 1. Acknowledge cancellation to original patient
        is_demo_apt = (tenant and tenant.slug == "consultorio_avenida") or "demo" in (apt.notes or "").lower()
        if is_demo_apt:
            cancel_msg = (
                f"Comprendido *{apt.patient_name}*. Tu consulta del *{date_str}* con la *{apt.doctor_or_service}* ha sido liberada para reprogramación.\n\n"
                f"📅 Para coordinar tu nueva fecha, tenemos opciones disponibles por ejemplo el *Jueves a las 11:00 hs* o el *Viernes a las 17:30 hs*. ¿Cuál te quedaría más cómodo?\n\n"
                f"✨ _(Demostración en Vivo: En este mismo instante, Sofía ya le avisó a la secretaría del consultorio y activó la lista de espera automática por WhatsApp para cubrir el hueco liberado y que el médico nunca pierda una hora de consulta)._"
            )
        else:
            cancel_msg = (
                f"Comprendido {apt.patient_name}. Tu turno del *{date_str}* con *{apt.doctor_or_service}* ha sido cancelado.\n"
                f"Cuando desees reprogramar, escribinos por acá y te buscamos una nueva fecha. ¡Muchas gracias por avisar!"
            )
        await tenant_service.send_branded_notification(tenant, apt.patient_phone, cancel_msg)

        # 2. Alert Clinic Owner / Doctor on WhatsApp
        if tenant and tenant.owner_phone:
            owner_alert = (
                f"⚠️ *Aviso de cancelación*\n\n"
                f"¡Hola! Te comento que *{apt.patient_name}* nos avisó que no podrá asistir a su turno de mañana *{date_str}* con la *{apt.doctor_or_service}*.\n"
                f"Motivo: {reason or 'Imprevisto personal'}.\n\n"
                f"🚀 Ya me pongo a contactar a la lista de espera para cubrir el hueco. Te aviso apenas un paciente lo tome para que lo anotes 🙌"
            )
            await whatsapp.send_owner_or_admin_alert(
                to_phone=tenant.owner_phone,
                fallback_text=owner_alert,
                business_name=tenant.name,
                event_type="Cancelación de Turno",
                client_title=f"{apt.patient_name} (+{apt.patient_phone})",
                details_summary=f"Cancelado {apt.patient_name} ({date_str}). Buscando reemplazo en lista de espera.",
                owner_email=tenant.owner_email
            )

        # 3. Offer slot to candidate #1 in waitlist
        cand = await AppointmentService.offer_slot_to_next_candidate(db, apt.id)

        return {
            "status": "success",
            "cancelled_appointment_id": apt.id,
            "waitlist_pings_sent": 1 if cand else 0,
            "candidate_offered": cand.patient_name if cand else None,
            "slot": date_str
        }

    @staticmethod
    async def reject_waitlist_slot(db: Session, appointment_id: int, waitlist_id: int) -> bool:
        """
        Called when the offered candidate clicks 'NO, PASO' or declines.
        Marks them as 'rechazado' for this offer and IMMEDIATELY passes to candidate #2.
        """
        cand = db.query(WaitlistEntry).filter(WaitlistEntry.id == waitlist_id).first()
        if cand:
            cand.status = "rechazado"
            db.commit()

            # Check if patient already has a future confirmed appointment
            existing_apt = db.query(Appointment).filter(
                Appointment.patient_phone == cand.patient_phone,
                Appointment.status == "agendado"
            ).order_by(Appointment.appointment_date.asc()).first()

            if existing_apt:
                e_date_str = format_appointment_datetime(existing_apt.appointment_date)
                msg = (
                    f"¡Dale, no te preocupes {cand.patient_name}! Entendido que este horario no te queda cómodo.\n\n"
                    f"Despreocupate que tu turno agendado del *{e_date_str}* sigue *100% firme y confirmado tal cual estaba*. ¡Nos vemos ese día! 🙌"
                )
            else:
                msg = (
                    f"¡Dale, no te preocupes {cand.patient_name}! Entendido que este horario no te queda cómodo.\n\n"
                    f"Despreocupate que tu lugar en nuestra lista de espera *se mantiene tal cual estaba*, con prioridad para cuando se libere la próxima vacante. ¡Te avisamos apenas surja otro hueco! 🙌"
                )

            if cand.tenant:
                await tenant_service.send_branded_notification(cand.tenant, cand.patient_phone, msg)

        # Immediately pass to next candidate!
        logger.info(f"⏩ Candidate #{waitlist_id} declined. Passing slot #{appointment_id} to next candidate in line...")
        await AppointmentService.offer_slot_to_next_candidate(db, appointment_id)
        return True

    @staticmethod
    async def claim_waitlist_slot(db: Session, appointment_id: int, waitlist_id: int) -> bool:
        """
        Called when a waitlist candidate clicks 'TOMAR TURNO'.
        Assigns the liberated appointment to them and marks waitlist entry as 'turno_tomado'.
        """
        apt = db.query(Appointment).filter(Appointment.id == appointment_id).first()
        cand = db.query(WaitlistEntry).filter(WaitlistEntry.id == waitlist_id).first()

        if not apt or not cand:
            return False

        # 1. Cerrojo de turno ya ocupado / rellenado o confirmado por el titular antes de que respondieran
        if apt.status in ("rellenado_con_exito", "confirmado"):
            msg = (
                f"Hola *{cand.patient_name}*, el turno ya fue cubierto por otro paciente. "
                f"Despreocupate que te mantendremos con máxima prioridad en la lista de espera ante la próxima vacante. 🙌"
            )
            await tenant_service.send_branded_notification(apt.tenant, cand.patient_phone, msg)
            return False

        # 2. Cerrojo de paciente que previamente rechazó ('NO, PASO')
        if cand.status == "rechazado":
            msg = (
                f"Hola *{cand.patient_name}*, anteriormente seleccionaste que no podías en este horario "
                f"y el turno fue derivado al siguiente paciente en lista de espera.\n\n"
                f"¡Despreocupate que tu lugar con prioridad se mantiene firme para la próxima vacante! 🙌"
            )
            await tenant_service.send_branded_notification(apt.tenant, cand.patient_phone, msg)
            return False

        # 3. Cerrojo de ventana de prioridad expirada
        now = utc_now()
        exp_dt = cand.expires_at.replace(tzinfo=timezone.utc) if (cand.expires_at and cand.expires_at.tzinfo is None) else cand.expires_at
        if cand.status == "expirada" or (exp_dt and exp_dt <= now):
            cand.status = "expirada"
            db.commit()
            msg = (
                f"Hola *{cand.patient_name}*, la ventana de prioridad para confirmar este turno ha vencido "
                f"y fue ofrecido al siguiente paciente en fila.\n\n"
                f"¡Despreocupate que seguís en nuestra lista de espera para el próximo hueco que se libere! 🙌"
            )
            await tenant_service.send_branded_notification(apt.tenant, cand.patient_phone, msg)
            return False

        # 4. Cerrojo de oferta no activa
        if cand.status != "notificado_oferta":
            msg = (
                f"Hola *{cand.patient_name}*, esta opción de turno ya no está activa. "
                f"Seguís en nuestra lista de espera con prioridad para la próxima vacante. 🙌"
            )
            await tenant_service.send_branded_notification(apt.tenant, cand.patient_phone, msg)
            return False

        # Guardamos datos del titular original por si venía del corte de las 18:00 hs
        original_patient_name = apt.patient_name
        original_patient_phone = apt.patient_phone
        was_cutoff_offer = (apt.status == "en_oferta_lista_espera")

        # Assign slot
        apt.patient_name = cand.patient_name
        apt.patient_phone = cand.patient_phone
        apt.status = "rellenado_con_exito"
        apt.confirmation_received_at = utc_now()
        apt.notes = f"Original: {original_patient_name} ({original_patient_phone})"
        cand.status = "turno_tomado"

        # Si venía del corte de las 18:00 hs, creamos registro explícito para el titular original
        # con status 'reasignado_por_falta_confirmacion' para preservar su trazabilidad histórica
        # y responderle con precisión si escribe después de las 18:00 hs
        if was_cutoff_offer and original_patient_phone:
            lost_apt = Appointment(
                tenant_id=apt.tenant_id,
                patient_name=original_patient_name,
                patient_phone=original_patient_phone,
                doctor_or_service=apt.doctor_or_service,
                appointment_date=apt.appointment_date,
                status="reasignado_por_falta_confirmacion",
                notes=f"Turno liberado por corte 18hs y reasignado a {cand.patient_name} (#{cand.id})"
            )
            db.add(lost_apt)

        # If this waitlist candidate also had a later future appointment booked, free it up so they aren't double-booked
        later_apts = db.query(Appointment).filter(
            Appointment.tenant_id == apt.tenant_id,
            Appointment.patient_phone == cand.patient_phone,
            Appointment.id != apt.id,
            Appointment.appointment_date > apt.appointment_date,
            Appointment.status.in_(["agendado", "confirmado"])
        ).all()
        for l_apt in later_apts:
            l_apt.status = "liberado_por_adelanto"
            l_apt.notes = f"Liberado porque adelantó al turno #{apt.id}"

        db.commit()

        date_str = format_appointment_datetime(apt.appointment_date)

        # Si venía del corte de las 18:00 hs, recién AHORA que otro paciente tomó el turno,
        # le avisamos al titular original que su turno fue reasignado por falta de confirmación.
        # Se envía siempre que sea otro teléfono o si en pruebas se usó el mismo número con otro nombre.
        if was_cutoff_offer and original_patient_phone and (original_patient_phone != cand.patient_phone or original_patient_name != cand.patient_name):
            patient_notice = (
                f"Hola *{original_patient_name}* 👋 Te escribimos desde *{apt.tenant.name}*.\n\n"
                f"Como no recibimos tu confirmación antes de las 18:00 hs, tu turno de mañana *{date_str}* con *{apt.doctor_or_service}* "
                f"fue *reasignado a un paciente en lista de espera*.\n\n"
                f"*Por favor NO concurras al consultorio mañana*, ya que ese horario fue asignado a otra persona.\n\n"
                f"Cuando quieras coordinar una nueva fecha, respondeme por acá y con gusto te buscamos otro horario 🙌"
            )
            await tenant_service.send_branded_notification(apt.tenant, original_patient_phone, patient_notice)

        # Success notification to new patient
        success_msg = (
            f"¡Excelente, *{cand.patient_name}*! 🙌\n\n"
            f"Tu turno del *{date_str}* con *{apt.doctor_or_service}* en *{apt.tenant.name}* ya quedó confirmado a tu nombre.\n\n"
            f"¡Te esperamos puntual!"
        )
        await tenant_service.send_branded_notification(apt.tenant, cand.patient_phone, success_msg, with_logo=True)

        # Notify clinic owner
        if apt.tenant and apt.tenant.owner_phone:
            owner_msg = (
                f"🎉 *¡HUECO CUBIERTO CON ÉXITO!*\n\n"
                f"¡Buenas noticias! El turno del *{date_str}* ({apt.doctor_or_service}) que se había liberado "
                f"ya fue tomado y reasignado a *{cand.patient_name}* (Cel: +{cand.patient_phone}).\n\n"
                f"👉 Por favor anotalo en tu libreta o agenda médica para que la doctora lo tenga presente 🙌"
            )
            await whatsapp.send_owner_or_admin_alert(
                to_phone=apt.tenant.owner_phone,
                fallback_text=owner_msg,
                business_name=apt.tenant.name,
                event_type="Hueco Reasignado",
                client_title=f"{cand.patient_name} (+{cand.patient_phone})",
                details_summary=f"Turno {date_str} reasignado a {cand.patient_name}.",
                owner_email=apt.tenant.owner_email
            )

        return True

    @staticmethod
    async def offer_slot_via_fast_track(
        db: Session,
        appointment_id: int,
        timeout_minutes: int = 120
    ) -> Optional[Appointment]:
        """
        ADELANTA-TURNOS (FAST-TRACK INTELIGENTE):
        When WaitlistEntry (FIFO) is empty, Sofia searches future appointments (between 2 and 14 days ahead)
        for the same doctor/service and offers them to move their appointment to this vacant earlier slot.
        """
        apt = db.query(Appointment).filter(Appointment.id == appointment_id).first()
        if not apt:
            return None

        tenant = apt.tenant
        now = utc_now()
        date_str = format_appointment_datetime(apt.appointment_date)

        # Find future patient with same doctor/service between 2 and 14 days ahead
        # excluding patients who already declined or expired in WaitlistEntry
        start_future = now + timedelta(days=2)
        end_future = now + timedelta(days=14)

        from sqlalchemy import or_
        already_contacted_phones = [
            r[0] for r in db.query(WaitlistEntry.patient_phone).filter(
                WaitlistEntry.tenant_id == tenant.id,
                or_(
                    WaitlistEntry.status.in_(["notificado_oferta", "turno_tomado"]),
                    (
                        WaitlistEntry.status.in_(["rechazado", "expirada"]) &
                        (WaitlistEntry.offered_appointment_id == apt.id)
                    )
                )
            ).all() if r[0]
        ]

        q_future = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.doctor_or_service == apt.doctor_or_service,
            Appointment.appointment_date >= start_future,
            Appointment.appointment_date <= end_future,
            Appointment.status.in_(["agendado", "confirmado"]),
            Appointment.id != apt.id
        )
        if already_contacted_phones:
            q_future = q_future.filter(~Appointment.patient_phone.in_(already_contacted_phones))

        future_apt = q_future.order_by(Appointment.appointment_date.asc()).first()

        if not future_apt:
            return None

        future_date_str = format_appointment_datetime(future_apt.appointment_date, include_day_name=True)
        time_desc = "2 horas" if timeout_minutes == 120 else f"{timeout_minutes} minutos"

        offer_text = (
            f"🌟 *¡OPORTUNIDAD EXCLUSIVA: ADELANTAR TU TURNO!*\n\n"
            f"Hola *{future_apt.patient_name}*, te escribimos de *{tenant.name}*.\n"
            f"Tenés turno agendado con *{apt.doctor_or_service}* para el *{future_date_str}*.\n\n"
            f"Se acaba de liberar un espacio para *MAÑANA ({date_str})*.\n"
            f"¿Te gustaría *adelantar tu consulta para mañana* y atenderte mucho antes sin esperar?\n\n"
            f"⏱️ Tenés *{time_desc}* para responder con tu preferencia:"
        )
        buttons = [
            {"id": f"fast_track_accept_{apt.id}_{future_apt.id}", "title": "SÍ, ADELANTAR"},
            {"id": f"fast_track_decline_{apt.id}_{future_apt.id}", "title": "NO, MANTENER FECHA"}
        ]
        full_day_str = format_appointment_datetime(apt.appointment_date, include_day_name=True)
        if " a las " in full_day_str:
            tpl_day_part, tpl_hour_part = full_day_str.split(" a las ", 1)
            tpl_hour_part = tpl_hour_part.replace(" hs", "").strip()
        else:
            tpl_day_part, tpl_hour_part = date_str, "horario asignado"

        await whatsapp.send_whatsapp_interactive_buttons(
            to_phone=future_apt.patient_phone,
            body_text=tenant_service.format_branded_message(tenant, offer_text),
            buttons=buttons,
            header_text=f"🏥 {tenant.name[:30]}",
            template_name="adelanta_turno_v1",
            template_body_params=[
                future_apt.patient_name,
                tenant.name,
                tpl_day_part,
                tpl_hour_part,
                apt.doctor_or_service,
                future_date_str
            ]
        )

        logger.info(f"🚀 Adelanta-Turnos: Vacant slot {date_str} offered to future patient '{future_apt.patient_name}' (Turno actual: {future_date_str})")
        return future_apt

    @staticmethod
    async def claim_fast_track_slot(db: Session, vacant_apt_id: int, future_apt_id: int) -> bool:
        """
        Called when a future patient clicks 'SÍ, ADELANTAR':
        1. Moves patient to vacant_apt and marks as 'rellenado_con_exito'.
        2. Marks old future_apt as 'liberado_por_adelanto' (freeing it up for new bookings).
        3. Confirms to patient and alerts clinic secretary.
        """
        vacant_apt = db.query(Appointment).filter(Appointment.id == vacant_apt_id).first()
        future_apt = db.query(Appointment).filter(Appointment.id == future_apt_id).first()
        if not vacant_apt or not future_apt:
            return False

        tenant = vacant_apt.tenant
        new_date_str = format_appointment_datetime(vacant_apt.appointment_date)
        old_date_str = format_appointment_datetime(future_apt.appointment_date)

        if vacant_apt.status in ("rellenado_con_exito", "confirmado"):
            msg = (
                f"Hola *{future_apt.patient_name}*, el turno de mañana ({new_date_str}) ya fue cubierto por otro paciente.\n\n"
                f"Despreocupate que tu turno original del *{old_date_str}* sigue *100% firme y confirmado*. ¡Nos vemos ese día! 🙌"
            )
            await tenant_service.send_branded_notification(tenant, future_apt.patient_phone, msg)
            return False

        now = utc_now()

        # 1. Update vacant slot with patient details
        vacant_apt.patient_name = future_apt.patient_name
        vacant_apt.patient_phone = future_apt.patient_phone
        vacant_apt.status = "rellenado_con_exito"
        vacant_apt.confirmation_received_at = now
        vacant_apt.notes = f"Adelantado desde turno original #{future_apt.id} ({old_date_str})"

        # 2. Free up future slot
        future_apt.status = "liberado_por_adelanto"
        future_apt.notes = f"Liberado porque paciente adelantó al #{vacant_apt.id} ({new_date_str})"
        db.commit()

        # 3. Confirmation to patient
        patient_ack = (
            f"🎉 *¡Turno adelantado con éxito!*\n\n"
            f"Hola *{vacant_apt.patient_name}*, tu turno con *{vacant_apt.doctor_or_service}* ha sido reprogramado para *MAÑANA ({new_date_str})*.\n\n"
            f"Tu turno anterior del {old_date_str} ha sido liberado. ¡Muchas gracias y te esperamos puntual!"
        )
        await tenant_service.send_branded_notification(tenant, vacant_apt.patient_phone, patient_ack)

        # 4. Alert secretary
        if tenant and tenant.owner_phone:
            owner_msg = (
                f"🎉 *¡Turno adelantado con éxito!*\n\n"
                f"¡Hola! Te aviso que *{vacant_apt.patient_name}* aceptó adelantar su turno para *MAÑANA {new_date_str}* ({vacant_apt.doctor_or_service}).\n\n"
                f"📝 Por favor actualizá tu libreta o agenda:\n"
                f"• Anotá a *{vacant_apt.patient_name}* mañana {new_date_str}.\n"
                f"• Su turno original del *{old_date_str}* quedó liberado para nuevos turnos."
            )
            await whatsapp.send_owner_or_admin_alert(
                to_phone=tenant.owner_phone,
                fallback_text=owner_msg,
                business_name=tenant.name,
                event_type="Turno Adelantado Exitoso",
                client_title=f"{vacant_apt.patient_name}",
                details_summary=f"Adelantado a mañana {new_date_str}. Queda libre {old_date_str}.",
                owner_email=tenant.owner_email
            )

        logger.info(f"✅ Fast-track successful: {vacant_apt.patient_name} moved from {old_date_str} to {new_date_str}")
        return True

    @staticmethod
    async def reject_fast_track_slot(db: Session, vacant_apt_id: int, future_apt_id: int) -> bool:
        """
        Called when future patient clicks 'NO, MANTENER FECHA':
        Keeps their future appointment intact, sends confirmation, and notifies clinic staff.
        """
        future_apt = db.query(Appointment).filter(Appointment.id == future_apt_id).first()
        if future_apt and future_apt.tenant:
            date_str = format_appointment_datetime(future_apt.appointment_date)
            msg = (
                f"¡Dale, no te preocupes {future_apt.patient_name}! Entendido que preferís mantener tu fecha original.\n\n"
                f"Tu turno agendado del *{date_str}* sigue *100% firme y confirmado tal cual estaba*. ¡Nos vemos ese día! 🙌"
            )
            await tenant_service.send_branded_notification(future_apt.tenant, future_apt.patient_phone, msg)

        vacant_apt = db.query(Appointment).filter(Appointment.id == vacant_apt_id).first()
        if vacant_apt and vacant_apt.tenant and vacant_apt.tenant.owner_phone:
            v_date_str = format_appointment_datetime(vacant_apt.appointment_date)
            decline_msg = (
                f"👋 Te aviso que el paciente al que le ofrecimos adelantar prefirió mantener su fecha original, "
                f"así que el horario de mañana *{v_date_str}* sigue disponible en agenda por si querés darle un sobreturno."
            )
            await whatsapp.send_owner_or_admin_alert(
                to_phone=vacant_apt.tenant.owner_phone,
                fallback_text=decline_msg,
                business_name=vacant_apt.tenant.name,
                event_type="Adelanta-Turnos Declinado",
                client_title="Paciente futuro",
                details_summary=f"Turno de mañana {v_date_str} queda disponible.",
                owner_email=vacant_apt.tenant.owner_email
            )
        return True

    @staticmethod
    async def scan_and_send_appointment_reminders(db: Session, hours_ahead: Optional[int] = None) -> Dict[str, int]:
        """
        SINGLE 24H REMINDER CRON (Dispatched from 08:00 hs Argentina):
        - Sends ONE single official interactive reminder to ALL unconfirmed patients 24 hours prior (for tomorrow).
        - Patients have until 18:00 hs to confirm or reschedule.
        - Stage 2: Waitlist Timeout Sweeper -> Passes unresponded offers to candidate #2.
        """
        now = utc_now()
        local_now = now - timedelta(hours=3)
        reminders_48h_sent = 0
        reminders_24h_sent = 0
        timeouts_processed = 0

        # -------------------------------------------------------------
        # STAGE 1: MAÑANA (Recordatorio Único 24hs antes - Día calendario completo de mañana)
        # Enviado por la mañana a todos los pacientes agendados sin confirmar
        # -------------------------------------------------------------
        start_24h = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end_24h = (local_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

        apts_24h = db.query(Appointment).filter(
            Appointment.status.in_(["agendado", "recordatorio_48h"]),
            Appointment.reminder_24h_sent_at == None,
            Appointment.appointment_date >= start_24h,
            Appointment.appointment_date <= end_24h
        ).all()

        for apt in apts_24h:
            tenant = apt.tenant
            if not tenant or getattr(tenant, "is_paused", False) or tenant_service.is_self_guided_demo(tenant):
                continue

            date_str = format_appointment_datetime(apt.appointment_date)
            full_day_str = format_appointment_datetime(apt.appointment_date, include_day_name=True)
            if " a las " in full_day_str:
                tpl_day_part, tpl_hour_part = full_day_str.split(" a las ", 1)
                tpl_hour_part = tpl_hour_part.replace(" hs", "").strip()
            else:
                tpl_day_part, tpl_hour_part = date_str, "horario asignado"

            clinic_address = "Consultorio Central"
            try:
                kb = json.loads(tenant.knowledge_base or "{}")
                if isinstance(kb, dict) and kb.get("direccion"):
                    clinic_address = str(kb["direccion"])
            except Exception:
                pass

            body_text = (
                f"Hola *{apt.patient_name}*! Te recordamos que *MAÑANA* es tu turno "
                f"el día *{date_str}* con *{apt.doctor_or_service}* en *{tenant.name}*.\n\n"
                f"⏰ Por favor confirmá tu asistencia antes de las *18:00 hs de hoy* para conservar tu lugar en agenda."
            )
            buttons = [
                {"id": f"confirm_apt_{apt.id}", "title": "SÍ, CONFIRMO"},
                {"id": f"cancel_apt_{apt.id}", "title": "NO, REPROGRAMAR"}
            ]

            sent = await whatsapp.send_whatsapp_interactive_buttons(
                to_phone=apt.patient_phone,
                body_text=tenant_service.format_branded_message(tenant, body_text),
                buttons=buttons,
                header_text=f"🏥 {tenant.name[:30]}",
                template_name="recordatorio_turno_v2",
                template_body_params=[
                    apt.patient_name,
                    tenant.name,
                    f"Mañana {tpl_day_part}",
                    tpl_hour_part,
                    apt.doctor_or_service,
                    clinic_address
                ]
            )
            if sent:
                apt.reminder_24h_sent_at = now
                apt.reminder_sent_at = now
                apt.status = "recordatorio_24h"
                db.commit()
                reminders_24h_sent += 1

        # -------------------------------------------------------------
        # STAGE 2: WAITLIST TIMEOUT SWEEPER (1-BY-1 PASS)
        # Respects clinic rest hours (20:00 - 08:00 ART): never sends
        # waitlist offers or vacant-slot alerts at night.
        # -------------------------------------------------------------
        if 8 <= local_now.hour < 20:
            expired_offers = db.query(WaitlistEntry).filter(
                WaitlistEntry.status == "notificado_oferta",
                WaitlistEntry.expires_at != None,
                WaitlistEntry.expires_at <= now
            ).all()

            for exp in expired_offers:
                if not exp.tenant or not exp.tenant.active or getattr(exp.tenant, "is_paused", False):
                    continue
                exp.status = "expirada"
                db.commit()
                apt_id = exp.offered_appointment_id
                if apt_id:
                    logger.info(f"⌛ Offer expired for '{exp.patient_name}'. Passing slot #{apt_id} to next candidate...")
                    await AppointmentService.offer_slot_to_next_candidate(db, apt_id)
                    timeouts_processed += 1
        else:
            logger.info(f"🌙 Quiet hours ({local_now.strftime('%H:%M')} ART): Waitlist timeout sweeper deferred until 08:00 hs.")

        logger.info(
            f"📅 CRON Turnero Completado: {reminders_24h_sent} recordatorios a 24hs | "
            f"{timeouts_processed} timeouts pasados al siguiente."
        )

        return {
            "reminders_48h": 0,
            "reminders_24h": reminders_24h_sent,
            "timeouts_processed": timeouts_processed
        }

    @staticmethod
    async def send_secretary_pre_cutoff_report(db: Session, tenant_id: int, is_manual: bool = False) -> bool:
        """
        TABLERO EJECUTIVO DE SECRETARÍA (17:30 HS o a pedido con 'reporte' / 'agenda'):
        Sends a single clean, noise-free schedule board for tomorrow grouped by status:
        - ✅ Confirmados
        - 🔄 Reasignados (huecos cubiertos por lista de espera)
        - ⏳ Sin confirmar (con escudo 'mantener a [Nombre]' antes del corte de las 18:00 hs)
        - ❌ Cancelados / Libres (si quedó alguno sin cubrir)
        - 💊 Contador de recetas pendientes (si hay)
        When requested manually (is_manual=True), ALWAYS replies even if all confirmed or empty.
        """
        from app.models.tenant import PrescriptionRequest

        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant or not tenant.owner_phone:
            return False

        now = utc_now()
        # Calculate tomorrow window in Argentina time (UTC-3) while also covering UTC naive dates
        local_now = now - timedelta(hours=3)
        start_tomorrow = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end_tomorrow = (local_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

        all_tomorrow = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.appointment_date >= start_tomorrow,
            Appointment.appointment_date <= end_tomorrow
        ).order_by(Appointment.appointment_date.asc()).all()

        pending_rx_count = db.query(PrescriptionRequest).filter(
            PrescriptionRequest.tenant_id == tenant.id,
            PrescriptionRequest.status == "pendiente"
        ).count()

        confirmed = []
        reassigned = []
        unconfirmed = []
        cancelled = []

        for apt in all_tomorrow:
            if apt.status == "agendado":
                anticipation_hours = _get_booking_anticipation_hours(apt)
                if anticipation_hours is not None and anticipation_hours < 36.0:
                    apt.status = "confirmado"
                    apt.confirmation_received_at = now
                    db.commit()

            if apt.status == "confirmado":
                confirmed.append(apt)
            elif apt.status == "rellenado_con_exito":
                reassigned.append(apt)
            elif apt.status in ("agendado", "recordatorio_48h", "recordatorio_24h", "en_oferta_lista_espera"):
                unconfirmed.append(apt)
            elif apt.status in ("cancelado", "cancelado_por_imprevisto"):
                cancelled.append(apt)

        if not all_tomorrow:
            if not is_manual:
                logger.info(f"ℹ️ No appointments scheduled for tomorrow in '{tenant.name}'. Skipping auto report.")
                return False
            empty_msg = f"📋 *{tenant.name} · Agenda de Mañana*\n\nNo hay turnos registrados para mañana."
            if pending_rx_count > 0:
                empty_msg += f"\n\n💊 *Recetas pendientes:* {pending_rx_count} solicitud(es) _(escribí *recetas* para ver el detalle)_"
            await whatsapp.send_whatsapp_message(tenant.owner_phone, empty_msg)
            return True

        summary_parts = [f"✅ {len(confirmed)} confirmados"]
        if reassigned:
            summary_parts.append(f"🔄 {len(reassigned)} reasignados")
        summary_parts.append(f"⏳ {len(unconfirmed)} sin confirmar")
        if cancelled:
            summary_parts.append(f"❌ {len(cancelled)} libres")

        sections = [
            f"📋 *{tenant.name} · Agenda de Mañana*\n" + " | ".join(summary_parts)
        ]

        if confirmed:
            c_lines = ["\n✅ *CONFIRMADOS:*"]
            for apt in confirmed:
                t_str = format_appointment_datetime(apt.appointment_date)
                meta = _format_patient_meta_suffix(apt)
                c_lines.append(f"• {t_str} — *{apt.patient_name}*{meta} ({apt.doctor_or_service})")
            sections.append("\n".join(c_lines))

        if reassigned:
            r_lines = ["\n🔄 *REASIGNADOS (Lista de Espera):*"]
            for apt in reassigned:
                t_str = format_appointment_datetime(apt.appointment_date)
                meta = _format_patient_meta_suffix(apt)
                r_lines.append(f"• {t_str} — *{apt.patient_name}*{meta} ({apt.doctor_or_service})")
            sections.append("\n".join(r_lines))

        if unconfirmed:
            u_lines = ["\n⏳ *SIN CONFIRMAR:*"]
            for i, apt in enumerate(unconfirmed, 1):
                t_str = format_appointment_datetime(apt.appointment_date)
                meta = _format_patient_meta_suffix(apt)
                u_lines.append(f"{i}. {t_str} — *{apt.patient_name}*{meta} ({apt.doctor_or_service}) [ID: {apt.id}]")
            u_lines.append(
                "\n👉 *¿Qué querés hacer?*\n"
                "• Si sabés que vienen, respondé: *«mantener a [Nombre]»* o *«mantener todos»*.\n"
                "• Si no respondés, *a las 18:00 hs* contacto a la lista de espera para cubrir los espacios libres 🙌"
            )
            sections.append("\n".join(u_lines))
        else:
            sections.append("\n🎉 *¡Agenda 100% confirmada!* Todos los turnos de mañana están cubiertos.")

        if cancelled:
            x_lines = ["\n❌ *CANCELADOS / HUECOS LIBRES:*"]
            for apt in cancelled:
                t_str = format_appointment_datetime(apt.appointment_date)
                x_lines.append(f"• {t_str} — _{apt.patient_name}_ ({apt.doctor_or_service})")
            sections.append("\n".join(x_lines))

        if pending_rx_count > 0:
            sections.append(
                f"\n💊 *Recetas pendientes:* {pending_rx_count} solicitud(es) _(escribí *recetas* para verlas y avisar en bloque)_"
            )

        report_msg = "\n".join(sections)
        evt_type = "Agenda de mañana confirmada" if not unconfirmed else "Turnos pendientes de confirmación"
        details_sum = (
            f"Agenda de mañana: {len(confirmed)} confirmados, {len(reassigned)} reasignados, {len(unconfirmed)} sin confirmar."
        )

        await whatsapp.send_owner_or_admin_alert(
            to_phone=tenant.owner_phone,
            fallback_text=report_msg,
            business_name=tenant.name,
            event_type=evt_type,
            client_title="Secretaría",
            details_summary=details_sum,
            owner_email=tenant.owner_email
        )
        logger.info(
            f"🛡️ Tablero Secretaria sent to {tenant.owner_phone} for '{tenant.name}' "
            f"(confirmed={len(confirmed)}, reassigned={len(reassigned)}, unconfirmed={len(unconfirmed)}, manual={is_manual})."
        )
        return True

    @staticmethod
    async def hold_appointment_by_secretary(db: Session, tenant_id: int, query_text: str) -> Optional[Appointment]:
        """
        Processes a secretary command to protect/hold an unconfirmed appointment from auto-cancellation.
        Example commands: 'mantener a María', 'mantener a Pérez', 'mantener #12'.
        """
        clean_q = query_text.lower().replace("mantener a", "").replace("mantener", "").strip()
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            return None

        # Check by ID if starts with #
        target_apt = None
        if clean_q.startswith("#") and clean_q[1:].isdigit():
            apt_id = int(clean_q[1:])
            target_apt = db.query(Appointment).filter(Appointment.id == apt_id, Appointment.tenant_id == tenant_id).first()
        elif clean_q == "todos":
            now = utc_now()
            local_now = now - timedelta(hours=3)
            start_tomorrow = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            end_tomorrow = (local_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)
            all_pending = db.query(Appointment).filter(
                Appointment.tenant_id == tenant.id,
                Appointment.status.in_(["agendado", "recordatorio_48h", "recordatorio_24h"]),
                Appointment.appointment_date >= start_tomorrow,
                Appointment.appointment_date <= end_tomorrow
            ).all()
            for a in all_pending:
                a.status = "mantenido_por_secretaria"
            db.commit()
            if tenant.owner_phone:
                await whatsapp.send_whatsapp_message(
                    tenant.owner_phone,
                    f"¡Listo! Protegí los {len(all_pending)} turnos de mañana para que ninguno se libere a las 18:00 hs 👍"
                )
            return all_pending[0] if all_pending else None
        else:
            # Search by patient name
            target_apt = db.query(Appointment).filter(
                Appointment.tenant_id == tenant_id,
                Appointment.patient_name.ilike(f"%{clean_q}%")
            ).order_by(Appointment.id.desc()).first()

        if target_apt:
            target_apt.status = "mantenido_por_secretaria"
            db.commit()
            t_str = format_appointment_datetime(target_apt.appointment_date)
            if tenant.owner_phone:
                await whatsapp.send_whatsapp_message(
                    tenant.owner_phone,
                    f"¡Listo! Protegí el turno de *{target_apt.patient_name}* ({t_str}) para que no se libere a las 18:00 hs 👍"
                )
            return target_apt
        return None

    @staticmethod
    async def execute_cutoff_auto_cancellations(db: Session, tenant_id: int) -> int:
        """
        CUTOFF AT 18:00 HS ("CERO SILLAS VACÍAS" / EL PRIMERO QUE CONFIRMA SE LO QUEDA):
        1. Marks unconfirmed appointments for tomorrow as 'en_oferta_lista_espera'.
        2. Does NOT kick out the original patient prematurely; instead starts offering the slot
           1-by-1 to the waitlist.
        3. Whichever patient confirms first (either someone in the waitlist clicking TOMAR TURNO,
           or the original patient clicking SÍ, CONFIRMO late while the slot is still unclaimed)
           gets the appointment!
        """
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant or getattr(tenant, "is_paused", False):
            if tenant and getattr(tenant, "is_paused", False):
                logger.info(f"⏸️ Cutoff skipped for '{tenant.name}': Tenant is PAUSED by secretary.")
            return 0

        now = utc_now()
        local_now = now - timedelta(hours=3)
        start_tomorrow = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end_tomorrow = (local_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

        to_offer = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.status.in_(["agendado", "recordatorio_48h", "recordatorio_24h"]),
            Appointment.appointment_date >= start_tomorrow,
            Appointment.appointment_date <= end_tomorrow
        ).all()

        offered_count = 0
        for apt in to_offer:
            apt.status = "en_oferta_lista_espera"
            db.commit()

            # Trigger strictly 1-by-1 waitlist cascade with 2h timeout
            await AppointmentService.offer_slot_to_next_candidate(db, apt.id, timeout_minutes=120)
            offered_count += 1

        if offered_count > 0 and tenant.owner_phone:
            cutoff_alert = (
                f"👩‍⚕️ *{tenant.name} · Reporte de las 18:00 hs*\n\n"
                f"¡Hola! Te aviso que recién se cumplió el horario límite de confirmación.\n\n"
                f"Como no tuvimos confirmación de *{offered_count} turno(s)* para mañana, ya activé la lista de espera automática de a 1 paciente para reasignar el lugar y cuidar la agenda de la doctora.\n\n"
                f"Apenas un paciente confirme el hueco, te aviso por acá con nombre y teléfono para que lo anotes en tu libreta o agenda 👍"
            )
            await whatsapp.send_owner_or_admin_alert(
                to_phone=tenant.owner_phone,
                fallback_text=cutoff_alert,
                business_name=tenant.name,
                event_type="Lista de espera activada",
                client_title="Secretaría",
                details_summary=f"Se abrieron {offered_count} turno(s) a lista de espera para cubrir huecos de mañana.",
                owner_email=tenant.owner_email
            )

        logger.info(f"🏁 Cutoff executed for '{tenant.name}': {offered_count} appointments opened to waitlist cascade.")
        return offered_count

    @staticmethod
    async def broadcast_secretary_pre_cutoff_reports(
        db: Session,
        tenant_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Runs secretary pre-cutoff summary report at 17:30 hs across all healthcare tenants
        (or for a single tenant if specified).
        """
        query = db.query(Tenant).filter(Tenant.active == True)
        if tenant_id:
            query = query.filter(Tenant.id == tenant_id)
        else:
            query = query.filter(
                (Tenant.business_type.in_(["salud", "medicina", "estetica"])) |
                (Tenant.modules_enabled.like("%turnos%"))
            )
        tenants = query.all()
        sent_count = 0
        for t in tenants:
            if getattr(t, "is_paused", False) or tenant_service.is_self_guided_demo(t):
                continue
            if t.owner_phone:
                ok = await AppointmentService.send_secretary_pre_cutoff_report(db, t.id)
                if ok:
                    sent_count += 1
        return {"tenants_processed": len(tenants), "reports_sent": sent_count}

    @staticmethod
    async def execute_all_cutoff_auto_cancellations(
        db: Session,
        tenant_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Executes 18:00 hs cutoff across all healthcare tenants (or for a single tenant).
        Opens unconfirmed slots (unless kept by secretary) to the 1-by-1 waitlist cascade.
        """
        query = db.query(Tenant).filter(Tenant.active == True)
        if tenant_id:
            query = query.filter(Tenant.id == tenant_id)
        else:
            query = query.filter(
                (Tenant.business_type.in_(["salud", "medicina", "estetica"])) |
                (Tenant.modules_enabled.like("%turnos%"))
            )
        tenants = query.all()
        total_cancelled = 0
        for t in tenants:
            if tenant_service.is_self_guided_demo(t):
                continue
            c = await AppointmentService.execute_cutoff_auto_cancellations(db, t.id)
            total_cancelled += c
        return {"tenants_processed": len(tenants), "appointments_cancelled": total_cancelled}

    @staticmethod
    async def send_doctor_daily_closing_report(
        db: Session,
        tenant_id: int,
        skip_if_empty: bool = True
    ) -> bool:
        """
        Generates and dispatches the 20:00 hs Daily Executive Closing Report directly to the doctor's phone.
        Skips sending when both today and tomorrow have 0 appointments (avoids noise on idle/demo clinics or holidays).
        """
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant or not tenant.owner_phone:
            return False

        now = utc_now()
        local_now = now - timedelta(hours=3)
        start_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=3)
        end_today = local_now.replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

        start_tomorrow = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=3)
        end_tomorrow = (local_now + timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

        # Today metrics
        today_apts = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.appointment_date >= start_today,
            Appointment.appointment_date <= end_today
        ).all()

        total_today = len(today_apts)
        gaps_rescued = sum(1 for a in today_apts if a.status == "rellenado_con_exito" or (a.notes and "lista de espera" in a.notes.lower()))
        cancelled_today = sum(1 for a in today_apts if a.status == "cancelado")

        # Tomorrow metrics
        tomorrow_apts = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.appointment_date >= start_tomorrow,
            Appointment.appointment_date <= end_tomorrow
        ).all()

        tomorrow_confirmed = sum(1 for a in tomorrow_apts if a.status in ["confirmado", "rellenado_con_exito"])
        tomorrow_pending = sum(1 for a in tomorrow_apts if a.status in ["agendado", "recordatorio_48h", "recordatorio_24h", "en_oferta_lista_espera"])
        tomorrow_cancelled = sum(1 for a in tomorrow_apts if a.status in ["cancelado", "cancelado_por_imprevisto"])
        tomorrow_active = tomorrow_confirmed + tomorrow_pending

        if skip_if_empty and total_today == 0 and tomorrow_active == 0:
            logger.info(
                f"🌙 Skipping empty daily closing report for '{tenant.name}' "
                f"(0 today, 0 active tomorrow, {tomorrow_cancelled} cancelled)."
            )
            return False

        waitlist_count = db.query(WaitlistEntry).filter(
            WaitlistEntry.tenant_id == tenant.id,
            WaitlistEntry.status == "activa"
        ).count()

        today_tag = local_now.strftime("%d/%m")
        tomorrow_tag = (local_now + timedelta(days=1)).strftime("%d/%m")

        raw_owner = (tenant.owner_name or "").strip()
        if not raw_owner:
            doc_greeting = "Doctor/a"
        elif re.match(r'^(dr\.?|dra\.?|doctor|doctora|lic\.?)\b', raw_owner, re.IGNORECASE):
            doc_greeting = raw_owner
        else:
            doc_greeting = f"Dr./a {raw_owner}"

        tomorrow_block = (
            f"• Turnos programados: *{tomorrow_active}* (*{tomorrow_confirmed}* confirmados · *{tomorrow_pending}* sin confirmar)\n"
        )
        if tomorrow_cancelled > 0:
            tomorrow_block += f"• Cancelaciones / espacios libres: *{tomorrow_cancelled}*\n"

        report_text = (
            f"🌙 *{tenant.name} · Cierre del día ({today_tag})*\n\n"
            f"¡Buenas noches, *{doc_greeting}*! Te dejo un resumen breve de cómo cerró la jornada de hoy y cómo viene mañana:\n\n"
            f"📊 *Hoy ({today_tag}):*\n"
            f"• Turnos en agenda: *{total_today}*\n"
            f"• Huecos recuperados: *{gaps_rescued}*\n"
            f"• Cancelaciones: *{cancelled_today}*\n\n"
            f"📅 *Mañana ({tomorrow_tag}):*\n"
            f"{tomorrow_block}"
            f"• Lista de espera activa: *{waitlist_count}* paciente(s)\n\n"
            f"Que tengas un excelente descanso 🙌"
        )

        await whatsapp.send_whatsapp_message(to_phone=tenant.owner_phone, text=report_text)
        logger.info(f"🌙 Daily doctor report sent to {tenant.name} ({tenant.owner_phone})")
        return True

    @staticmethod
    async def broadcast_daily_doctor_closing_reports(
        db: Session,
        tenant_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Dispatches 20:00 hs Daily Executive Closing Report across all healthcare tenants.
        """
        query = db.query(Tenant).filter(Tenant.active == True)
        if tenant_id:
            query = query.filter(Tenant.id == tenant_id)
        else:
            query = query.filter(
                (Tenant.business_type.in_(["salud", "medicina", "estetica", "consultorio", "odontologia"])) |
                (Tenant.modules_enabled.like("%turnos%"))
            )
        tenants = query.all()
        sent_count = 0
        for t in tenants:
            if getattr(t, "is_paused", False) or tenant_service.is_self_guided_demo(t):
                continue
            if t.owner_phone:
                ok = await AppointmentService.send_doctor_daily_closing_report(db, t.id)
                if ok:
                    sent_count += 1
        return {"tenants_processed": len(tenants), "reports_sent": sent_count}

    @staticmethod
    async def trigger_doctor_absence_contingency(
        db: Session,
        tenant_id: int,
        doctor_query: str,
        target_date: Optional[datetime] = None,
        alternative_day_text: str = "el próximo día de atención habitual"
    ) -> Dict[str, Any]:
        """
        ESCUDO DE IMPREVISTO MÉDICO (CONTINGENCIA POR AUSENCIA O FUERZA MAYOR):
        Permite a la secretaría notificar masivamente a los pacientes de un médico
        que no podrá asistir, ofreciéndoles opciones interactivas para que elijan:
        1. [ACEPTO REPROGRAMAR]: Aceptar pasar su consulta al día alternativo sugerido.
        2. [QUE ME LLAMEN]: Solicitar que la secretaría los llame para coordinar otra fecha.
        3. [CANCELAR TURNO]: Cancelar definitivamente la cita.

        Evita superposiciones a ciegas, frena el caos de la sala de espera y
        entrega un reporte consolidado en tiempo real a la secretaría.
        """
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            return {"status": "error", "message": "Tenant no encontrado", "patients_notified": 0}

        now = utc_now()
        local_now = now - timedelta(hours=3)

        if not target_date:
            target_date = local_now + timedelta(days=1)

        # Range for target day in Argentina time (UTC-3)
        start_day_utc = target_date.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=3)
        end_day_utc = target_date.replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=3)

        # Clean doctor query
        clean_doc = re.sub(r'^(dr\.|dra\.|doctor\s+|doctora\s+)', '', doctor_query.strip(), flags=re.IGNORECASE).strip().lower()

        # Fetch appointments for the specified day
        apts = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.appointment_date >= start_day_utc,
            Appointment.appointment_date <= end_day_utc,
            Appointment.status.notin_(["cancelado", "cancelado_por_imprevisto", "rechazado", "liberado_por_adelanto"])
        ).all()

        if clean_doc:
            apts = [a for a in apts if clean_doc in (a.doctor_or_service or "").lower()]

        notified_count = 0
        date_str_display = target_date.strftime("%d/%m/%Y")

        for apt in apts:
            apt.status = "imprevisto_medico"
            alt_note = f"Contingencia médico ({doctor_query}): propuesta {alternative_day_text}"
            apt.notes = f"{apt.notes} | {alt_note}" if apt.notes else alt_note
            db.commit()

            t_str = format_appointment_datetime(apt.appointment_date)
            body_text = (
                f"🏥 *{tenant.name}* — *Aviso Urgente de Turno*\n\n"
                f"Hola *{apt.patient_name}*, te escribimos para avisarte que por un imprevisto de fuerza mayor el/la *{apt.doctor_or_service}* no podrá atender las consultas programadas para el día *{t_str}*.\n\n"
                f"Te pedimos sinceras disculpas por las molestias ocasionadas.\n\n"
                f"Para que no pierdas tu lugar de atención, te ofrecemos reprogramar tu consulta para *{alternative_day_text}* en tu mismo horario.\n\n"
                f"Por favor elegí la opción que prefieras:"
            )

            buttons = [
                {"id": f"contingency_accept_{apt.id}", "title": "ACEPTO REPROGRAMAR"},
                {"id": f"contingency_call_{apt.id}", "title": "QUE ME LLAMEN"},
                {"id": f"contingency_cancel_{apt.id}", "title": "CANCELAR TURNO"}
            ]

            sent = await whatsapp.send_whatsapp_interactive_buttons(
                to_phone=apt.patient_phone,
                body_text=tenant_service.format_branded_message(tenant, body_text),
                buttons=buttons,
                header_text=f"🏥 {tenant.name[:30]}"
            )
            if sent:
                notified_count += 1

        if tenant.owner_phone:
            summary = (
                f"🛡️ *Protocolo de Imprevisto Activado ({tenant.name})*\n\n"
                f"👨‍⚕️ Profesional: *{doctor_query}*\n"
                f"📅 Fecha afectada: *{date_str_display}*\n"
                f"👥 Pacientes notificados: *{len(apts)}* ({notified_count} entregados)\n"
                f"🔄 Alternativa ofrecida: *{alternative_day_text}*\n\n"
                f"A medida que los pacientes respondan con los botones interactivos, te notificaré al instante para que actualices tu agenda."
            )
            await whatsapp.send_owner_or_admin_alert(
                to_phone=tenant.owner_phone,
                fallback_text=summary,
                business_name=tenant.name,
                event_type="Imprevisto Médico Activado",
                client_title="Secretaría",
                details_summary=f"{len(apts)} pacientes notificados para {date_str_display} ({doctor_query}).",
                owner_email=tenant.owner_email
            )

        logger.info(f"🛡️ Doctor absence contingency triggered for '{tenant.name}': {len(apts)} appointments found, {notified_count} notified.")
        return {
            "status": "success",
            "doctor": doctor_query,
            "target_date": date_str_display,
            "alternative_day": alternative_day_text,
            "patients_found": len(apts),
            "patients_notified": notified_count
        }

appointment_service = AppointmentService()

