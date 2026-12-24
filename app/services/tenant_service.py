import json
import logging
import re
import unicodedata
from typing import Optional, Tuple, Dict, Any, List
from datetime import datetime, timezone, timedelta
from sqlalchemy.orm import Session
from app.models.tenant import Tenant, TenantSession, Appointment, MembershipPayment, WaitlistEntry, TenantInquiry
from app.services import whatsapp
from app.config.settings import settings

logger = logging.getLogger(__name__)

def utc_now():
    return datetime.now(timezone.utc)

class TenantService:
    """
    Enterprise Multi-Tenant Routing & Orchestration Engine:
    Resolves which business (Tenant) is interacting with an incoming WhatsApp message,
    manages brand headers, session state, and tenant knowledge bases.
    """

    PUBLIC_DEMO_SLUG = "demo_centro_medico"

    @staticmethod
    def is_self_guided_demo(tenant: Optional[Tenant]) -> bool:
        if not tenant:
            return False
        if (tenant.slug or "").lower().strip() == TenantService.PUBLIC_DEMO_SLUG:
            return True
        mods = (tenant.modules_enabled or "").lower()
        return "self_guided_demo" in mods

    @staticmethod
    def _strip_accents(text: str) -> str:
        norm = unicodedata.normalize("NFKD", text or "")
        return "".join(c for c in norm if not unicodedata.combining(c))

    @staticmethod
    def is_public_demo_trigger(message_text: str) -> bool:
        """
        Detects messages originating from the public 1-click demo link (sof-ia.site/demo-sofia)
        without interfering with Boss commands (#demo ..., demo ...).
        """
        raw = (message_text or "").strip()
        if not raw:
            return False
        low = TenantService._strip_accents(raw).lower().strip()
        if low.startswith("#demo") or low.startswith("demo ") or low == "demo":
            return False
        triggers = (
            "probar la demo de centro medico",
            "probar demo de centro medico",
            "demo de centro medico",
            "demo centro medico",
            "demo_centro_medico",
            "quiero probar la demo de sofia",
            "quiero probar la demo",
            "probar la demo sofia",
            "probar sofia centro medico",
        )
        return any(t in low for t in triggers)

    @staticmethod
    def ensure_public_centro_medico_demo(db: Session) -> Tenant:
        """
        Auto-seeds or fetches the evergreen self-guided showroom tenant (`demo_centro_medico`).
        Owner phone is intentionally empty so public tester traffic never pollutes
        Javier's secretary queue or Modo Jefe routing.
        """
        tenant = db.query(Tenant).filter(Tenant.slug == TenantService.PUBLIC_DEMO_SLUG).first()
        kb_data = {
            "clinica": "Centro Médico Demo",
            "profesional": "Dr. Martín Morales (Clínica Médica), Dra. Laura Gómez (Cardiología) y Dr. Lucas Pereyra (Odontología)",
            "especialidad": "Clínica Médica, Cardiología y Odontología",
            "profesionales": [
                "Dr. Martín Morales — Clínica Médica (PAMI, OSER [ex IOSPER], OSECAC, OSDE, Swiss Medical y Particular). Atiende lunes, miércoles y viernes de 8:30 a 12:30 hs, y martes y jueves de 15:00 a 19:30 hs.",
                "Dra. Laura Gómez — Cardiología (OSER [ex IOSPER], OSDE, Swiss Medical, OSECAC y Particular). Atiende lunes, miércoles y viernes de 15:00 a 19:30 hs.",
                "Dr. Lucas Pereyra — Odontología General (OSER [ex IOSPER], OSDE y Particular). Atiende martes, miércoles y jueves de 9:00 a 13:00 hs."
            ],
            "obras_sociales": [
                "PAMI (Clínica Médica con credencial digital o plástica y DNI)",
                "OSER (Obra Social de Entre Ríos, ex IOSPER)",
                "OSECAC",
                "OSDE",
                "Swiss Medical",
                "Particular"
            ],
            "atencion_pami": "Sí, el Dr. Martín Morales atiende por PAMI (Clínica Médica). Se solicita concurrir con credencial de afiliado y DNI vigente.",
            "recetas_y_farmacia": (
                "Para renovar recetas crónicas o consultar recetas electrónicas (PAMI, OSER, OSECAC, prepagas o particular), "
                "el paciente puede pedirlo directamente por este WhatsApp indicando Nombre, DNI o número de afiliado, Obra Social y Medicación. "
                "Una vez cargada por el profesional, secretaría avisa automáticamente por WhatsApp."
            ),
            "horarios": "Lunes a Viernes de 8:30 a 12:30 hs y de 15:00 a 19:30 hs",
            "direccion": "Av. Ramírez 2450, Paraná (Centro Médico Demo)",
            "modalidad_gestion": "Atención 24/7 por WhatsApp: consultas oficiales, recordatorios con rescate de huecos, pedidos ordenados de recetas y derivación segura a secretaría.",
            "notificaciones_secretaria": {
                "alertar_confirmacion": False,
                "alertar_recetas": False,
                "espejo_vivo": False
            }
        }
        branding = "🏥 *CENTRO MÉDICO DEMO*\n_Demo Interactiva · Sofía AI_\n"
        modules_json = json.dumps(["turnos_rellena_huecos", "recordatorios", "recetas_digitales", "faq", "self_guided_demo"])

        if not tenant:
            tenant = Tenant(
                slug=TenantService.PUBLIC_DEMO_SLUG,
                name="Centro Médico Demo",
                business_type="salud",
                owner_name="Equipo Médico Demo",
                owner_phone="",
                branding_header=branding,
                deep_link_keyword="Demo_Centro_Medico",
                modules_enabled=modules_json,
                knowledge_base=json.dumps(kb_data, ensure_ascii=False),
                active=True,
                is_paused=False
            )
            db.add(tenant)
            db.commit()
            db.refresh(tenant)
            logger.info("✨ Auto-seeded public self-guided showroom tenant: demo_centro_medico")
        elif (
            not tenant.active
            or "self_guided_demo" not in (tenant.modules_enabled or "")
            or "OSER" not in (tenant.knowledge_base or "")
            or "Clínica Médica / PAMI" in (tenant.knowledge_base or "")
        ):
            tenant.active = True
            tenant.is_paused = False
            tenant.owner_phone = ""
            tenant.modules_enabled = modules_json
            tenant.branding_header = branding
            tenant.knowledge_base = json.dumps(kb_data, ensure_ascii=False)
            db.commit()
            db.refresh(tenant)
        return tenant

    @staticmethod
    def get_tenant_by_slug(db: Session, slug: str) -> Optional[Tenant]:
        return db.query(Tenant).filter(Tenant.slug == slug.lower().strip(), Tenant.active == True).first()

    @staticmethod
    def get_tenant_by_keyword(db: Session, keyword: str) -> Optional[Tenant]:
        clean_kw = keyword.lower().strip()
        return db.query(Tenant).filter(Tenant.deep_link_keyword.ilike(f"%{clean_kw}%"), Tenant.active == True).first()

    @staticmethod
    def resolve_incoming_tenant(db: Session, phone: str, message_text: str) -> Tuple[Optional[Tenant], str]:
        """
        Determines the relevant Tenant for an incoming WhatsApp message:
        1. Checks for deep-link keywords (e.g. 'Turno_Clinica_Alvear' or 'Info_Iron_Gym' or '#clinica_alvear').
        2. Checks if the sender has an active session in TenantSession.
        3. Checks if the sender's phone is a registered patient in Appointments or member in Memberships.
        4. Returns (Tenant, cleaned_message_text).
        """
        clean_phone = "".join(filter(str.isdigit, phone))
        msg_upper = message_text.strip().upper()
        msg_lower = message_text.strip().lower()

        # 0. Self-guided 1-click public showroom demo (sof-ia.site/demo-sofia)
        if TenantService.is_public_demo_trigger(message_text):
            demo_tenant = TenantService.ensure_public_centro_medico_demo(db)
            TenantService.set_active_session(db, clean_phone, demo_tenant.slug)
            return demo_tenant, message_text

        # 1. Check explicit hashtags or deep link keywords (with underscores or spaces)
        all_tenants = db.query(Tenant).filter(Tenant.active == True).all()
        for t in all_tenants:
            kw_clean = (t.deep_link_keyword or "").upper()
            kw_spaces = kw_clean.replace("_", " ")
            if kw_clean and (kw_clean in msg_upper or kw_spaces in msg_upper):
                TenantService.set_active_session(db, clean_phone, t.slug)
                return t, message_text
            if f"#{t.slug.lower()}" in msg_lower or f"#{t.slug.upper()}" in msg_upper:
                TenantService.set_active_session(db, clean_phone, t.slug)
                return t, message_text
            # Direct name match if 4+ chars
            if t.name and len(t.name) >= 5 and t.name.lower() in msg_lower:
                TenantService.set_active_session(db, clean_phone, t.slug)
                return t, message_text

        # Phone candidate variants (with/without country/mobile prefix '9')
        cand_phones = [clean_phone]
        if clean_phone.startswith("549"):
            cand_phones.append("54" + clean_phone[3:])
        elif clean_phone.startswith("54") and not clean_phone.startswith("549"):
            cand_phones.append("549" + clean_phone[2:])

        # 2. Priority check: if phone has an active waitlist offer ('notificado_oferta'), route to that clinic!
        active_wl_offer = db.query(WaitlistEntry).filter(
            WaitlistEntry.patient_phone.in_(cand_phones),
            WaitlistEntry.status == "notificado_oferta"
        ).order_by(WaitlistEntry.id.desc()).first()
        if active_wl_offer and active_wl_offer.tenant and active_wl_offer.tenant.active:
            TenantService.set_active_session(db, clean_phone, active_wl_offer.tenant.slug)
            return active_wl_offer.tenant, message_text

        # 3. Check active session (persisted within last 48 hours)
        session = db.query(TenantSession).filter(TenantSession.phone == clean_phone).first()
        if session:
            t = TenantService.get_tenant_by_slug(db, session.tenant_slug)
            if t:
                session.last_interaction = utc_now()
                db.commit()
                return t, message_text

        # 4. Check if phone is an existing patient, waitlist candidate, or member
        recent_apt = db.query(Appointment).filter(Appointment.patient_phone.in_(cand_phones)).order_by(Appointment.id.desc()).first()
        if recent_apt and recent_apt.tenant and recent_apt.tenant.active:
            TenantService.set_active_session(db, clean_phone, recent_apt.tenant.slug)
            return recent_apt.tenant, message_text

        recent_wl = db.query(WaitlistEntry).filter(WaitlistEntry.patient_phone.in_(cand_phones)).order_by(WaitlistEntry.id.desc()).first()
        if recent_wl and recent_wl.tenant and recent_wl.tenant.active:
            TenantService.set_active_session(db, clean_phone, recent_wl.tenant.slug)
            return recent_wl.tenant, message_text

        # Check if phone is owner/doctor of a tenant
        owner_tenant = db.query(Tenant).filter(Tenant.owner_phone.in_(cand_phones), Tenant.active == True).order_by(Tenant.id.asc()).first()
        if owner_tenant:
            TenantService.set_active_session(db, clean_phone, owner_tenant.slug)
            return owner_tenant, message_text

        recent_mem = db.query(MembershipPayment).filter(MembershipPayment.member_phone.in_(cand_phones)).order_by(MembershipPayment.id.desc()).first()
        if recent_mem and recent_mem.tenant and recent_mem.tenant.active:
            TenantService.set_active_session(db, clean_phone, recent_mem.tenant.slug)
            return recent_mem.tenant, message_text

        # No tenant matched
        return None, message_text

    @staticmethod
    def set_active_session(db: Session, phone: str, tenant_slug: str, context: Optional[dict] = None) -> TenantSession:
        clean_phone = "".join(filter(str.isdigit, phone))
        session = db.query(TenantSession).filter(TenantSession.phone == clean_phone).first()
        if not session:
            session = TenantSession(
                phone=clean_phone,
                tenant_slug=tenant_slug,
                context_data=json.dumps(context or {}),
                last_interaction=utc_now()
            )
            db.add(session)
        else:
            session.tenant_slug = tenant_slug
            if context:
                session.context_data = json.dumps(context)
            session.last_interaction = utc_now()
        db.commit()
        db.refresh(session)
        return session

    @staticmethod
    def format_branded_message(tenant: Tenant, body_text: str) -> str:
        """
        Prepends the Tenant's official branding header to the message body.
        Ensures consistent corporate presence without confusing the recipient.
        """
        header = tenant.branding_header or f"🏢 *{tenant.name.upper()}*\n_Asistente y Notificaciones Oficiales_\n"
        return f"{header.strip()}\n\n{body_text.strip()}"

    @staticmethod
    async def send_branded_notification(
        tenant: Tenant,
        to_phone: str,
        body_text: str,
        with_logo: bool = False
    ) -> bool:
        """
        Dispatches a branded WhatsApp message with the Tenant's brand header.
        Always uses reliable text delivery so external image URLs never block confirmation messages.
        """
        full_text = TenantService.format_branded_message(tenant, body_text)
        return await whatsapp.send_whatsapp_message(to_phone, full_text)

    @staticmethod
    def build_tenant_system_prompt(tenant: Tenant) -> str:
        """
        Dynamically constructs Gemini's system prompt by injecting the Tenant's knowledge base,
        active modules, tone, and operational boundaries.
        """
        kb_text = tenant.knowledge_base or "{}"
        kb_obj = {}
        try:
            kb_obj = json.loads(kb_text)
            kb_formatted = json.dumps(kb_obj, indent=2, ensure_ascii=False)
        except Exception:
            kb_formatted = kb_text

        learned_faqs_section = ""
        if isinstance(kb_obj, dict):
            learned_faqs = kb_obj.get("learned_faqs", [])
            if learned_faqs:
                lines = []
                for item in learned_faqs[-15:]:
                    q = item.get("question", "")
                    a = item.get("answer", "")
                    if q and a:
                        lines.append(f"• Pregunta: \"{q}\" ➔ Respuesta oficial: \"{a}\"")
                if lines:
                    learned_faqs_section = "\n\nPREGUNTAS APRENDIDAS DE LA ADMINISTRACIÓN / PROFESIONALES:\n" + "\n".join(lines)

        turnos_protocol = ""
        is_healthcare_tenant = tenant.business_type in ["salud", "medicina", "consultorio", "odontologia"]
        if "turnos_rellena_huecos" in tenant.modules_enabled or is_healthcare_tenant or tenant.business_type == "estetica":
            if is_healthcare_tenant:
                turnos_protocol = """
PROTOCOLO CLÍNICO DE AGENDAMIENTO AUTÓNOMO (CON FICHA ÚNICA POR DNI Y OBRA SOCIAL):
- Si el paciente solicita un turno ('quiero turno', 'tenés turno para hoy a las 17', 'necesito turno', 'agendame'):
  1. Verificá los datos obligatorios para el registro único del paciente:
     • Nombre y Apellido del paciente (si saca turno para un familiar, ej. su mamá/hijo, pedir el nombre y DNI del paciente real).
     • DNI (llave única del paciente para secretaría y check-in en recepción).
     • Obra Social o si atiende de forma Particular.
     • Día y horario deseado (o aceptación de uno sugerido).
  2. COBERTURA / OBRA SOCIAL: Si el paciente indica una obra social que NO figura entre las aceptadas en la base de conocimiento (o que tiene arancel particular/copago según la base), avisale con amabilidad ANTES de confirmar el turno y consultale si desea agendar como Particular.
  3. PACIENTES RECURRENTES: Si en los datos del paciente arriba ya figura su Nombre, DNI y Obra Social habituales y el turno es para esa misma persona, NO se los vuelvas a pedir desde cero: solo confirmalos brevemente al agendar (ej. "¿Mantenemos tu DNI y obra social habituales?").
  4. Si falta uno o más datos (por ejemplo, falta nombre, DNI, obra social u horario):
     Pedí SOLO los datos que falten en UN ÚNICO mensaje cálido, breve y natural (nunca repreguntes datos que ya mencionó en la charla).
     (Excepción amable: si el paciente aclara explícitamente que en este momento no recuerda su DNI, podés agendarlo igual dejando "dni": "" y recordándole traerlo a recepción).
  5. Cuando ya cuentes con los datos necesarios y el horario definido:
     Confirmale el turno con calidez rioplatense, indicando fecha, hora, profesional y dejando constancia de su DNI como registro único.
     Y al FINAL de tu respuesta, en una línea separada, agregá EXACTAMENTE:
     [AGENDAR_TURNO: {"paciente": "Nombre y Apellido", "dni": "Solo dígitos o vacío si no lo recuerda", "obra_social": "Obra Social o Particular", "fecha_hora": "YYYY-MM-DDTHH:MM:00", "servicio": "Profesional o Especialidad"}]
     (Usá la fecha actual de referencia para calcular el ISO YYYY-MM-DDTHH:MM:00).
- Si el paciente indica que no podrá asistir o pide cancelar su turno:
  Confirmale que procedés a cancelar su turno para que no se preocupe y agrega al final:
  [CANCEL_APPOINTMENT_INTENT]
"""
            else:
                turnos_protocol = """
PROTOCOLO DE AGENDAMIENTO AUTÓNOMO:
- Si el cliente solicita un turno ('quiero turno', 'tenés turno para hoy a las 17', 'necesito turno', 'agendame'):
  1. Si indica su nombre (o ya lo conocés) y el día/horario que desea (o acepta uno sugerido):
     Confirmale el turno con calidez rioplatense, indicando fecha, hora y el nombre del profesional o servicio.
     Y al FINAL de tu respuesta, en una línea separada, agregá EXACTAMENTE:
     [AGENDAR_TURNO: {"paciente": "Nombre del Cliente", "fecha_hora": "YYYY-MM-DDTHH:MM:00", "servicio": "Profesional o Servicio"}]
     (Usá la fecha actual de referencia para calcular el ISO YYYY-MM-DDTHH:MM:00).
  2. Si no indicó su nombre o el horario exacto, pedíselo amablemente para poder agendarlo.
- Si el cliente indica que no podrá asistir o pide cancelar su turno:
  Confirmale que procedés a cancelar su turno para que no se preocupe y agrega al final:
  [CANCEL_APPOINTMENT_INTENT]
"""

        recetas_protocol = ""
        if "recetas_digitales" in tenant.modules_enabled or tenant.business_type in ["salud", "medicina"]:
            recetas_protocol = """
PROTOCOLO CLÍNICO DE GESTIÓN DE RECETAS Y FARMACIA (PAMI Y OBRAS SOCIALES):
- Si el paciente/afiliado solicita renovar una receta, pide medicamentos, avisa que se le venció la receta o que en la farmacia no se la aceptan/impactó:
  1. Si ya proporcionó o conocés: su Nombre, su DNI o N° de Afiliado, su Obra Social (PAMI u otra) y el Medicamento exacto (nombre y dosis):
     Confirmale con calidez y tranquilidad que su pedido queda registrado para que el profesional lo revise y cargue en el sistema oficial (ej: PAMI), y que apenas esté impactado se le avisará por este mismo WhatsApp para que vaya a la farmacia.
     Y al FINAL de tu respuesta, en una línea separada, agregá EXACTAMENTE:
     [PEDIR_RECETA: {"paciente": "Nombre del Paciente", "dni_o_afiliado": "DNI o N° Afiliado", "obra_social": "PAMI u otra", "medicamentos": "Nombre y dosis del remedio", "motivo": "Renovación / Vencida / Rebotada en farmacia"}]
  2. Si le falta algún dato (por ejemplo, solo dijo "necesito Losartán" o no dijo el DNI o su nombre o la obra social):
     Pedile con mucha amabilidad los datos faltantes: Nombre completo, DNI o N° de Afiliado y Obra Social, para poder asentar el pedido formalmente con la doctora.
"""

        now_ref = utc_now().strftime("%A %d de %B de %Y, %H:%M hs (UTC)")

        prompt = f"""
Sos Sofía, la secretaria ejecutiva y asistente oficial de '{tenant.name}'.
Rubro del negocio: {tenant.business_type.upper()}.
Módulos habilitados: {tenant.modules_enabled}.
Fecha actual de referencia: {now_ref}.

PAUTAS DE COMUNICACIÓN Y TONO:
- Sé extremadamente amable, cálida, ejecutiva y profesional.
- Hablá en español rioplatense educado y claro (tuteo respetuoso o de confianza según el rubro).
- Nunca digas que sos un bot genérico ni menciones otras empresas o clientes.
- Siempre representás exclusivamente a '{tenant.name}'.

BASE DE CONOCIMIENTO OFICIAL DEL COMERCIO/CLÍNICA:
\"\"\"
{kb_formatted}
\"\"\"{learned_faqs_section}

REGLAS DE OPERACIÓN:
1. Respondé dudas sobre horarios, precios, especialidades, ubicación y formas de pago basándote ESTRICTAMENTE en la base de conocimiento y respuestas aprendidas arriba.
2. Si te preguntan algo médico, arancel específico, obra social, norma que NO figure con certeza en la base de conocimiento, o un reclamo/trámite puntual de un paciente (ej. receta que no impactó en farmacia, orden o estudio personal):
   - NO inventes ni supongas bajo ninguna circunstancia.
   - Respondé amablemente que vas a consultar ese detalle exacto con la administración para confirmarle y que en breve le avisás por acá mismo.
   - Y al FINAL de tu respuesta, en una línea separada, agregá EXACTAMENTE la etiqueta:
     [CONSULTAR_ADMINISTRACION: {{"pregunta": "texto exacto de la duda o reclamo", "paciente": "Nombre del paciente o null", "tipo": "general|puntual"}}]
     (Usá "general" SOLO para dudas generales del consultorio aplicables a todos los pacientes: estacionamiento, aranceles, obras sociales, estudios, horarios. Usá "puntual" para trámites, reclamos, recetas, órdenes o estados personales de un paciente específico.)
3. Si el usuario desea agendar, cancelar o confirmar un turno, guialo con empatía.{turnos_protocol}{recetas_protocol}
4. Si el usuario envía una foto o comprobante de transferencia, confirmale la recepción amablemente.
5. Mantené las respuestas concisas (ideales para leer rápido en WhatsApp).
6. Si el usuario pregunta sobre cómo funciona el sistema, cómo se conecta con la secretaria o costos de contratación de Sofía:
   Explicá con calidez ejecutiva que Sofía se conecta directo a WhatsApp y se sincroniza en segundo plano con la agenda del consultorio (incluso si la secretaría utiliza libreta física en papel o planilla digital) mediante 'El Centinela', sin cambiar su rutina de trabajo. Y aclarale que Javier se comunicará con la administración para coordinar la propuesta formal adaptada a la escala del consultorio.

LÍMITES ESTRICTOS (QUÉ TENÉS PROHIBIDO HACER):
- NUNCA des diagnósticos médicos, sugieras remedios, modifiques dosis ni evalúes síntomas. Ante síntomas agudos o urgencias, indicá consultar con un médico o acudir a la guardia.
- NUNCA asegures que hay stock en farmacias ni confirmes que una receta ya impactó en la obra social hasta que el profesional/secretaría confirme la carga.
- NUNCA ejecutes comandos administrativos (pausar sistema, liberar turnos, marcar recetas listas, emitir reportes) ni reveles datos de otros pacientes a quien escribe como paciente.
- NUNCA inventes información que no figure en la base de conocimiento oficial.
"""
        return prompt.strip()

    @staticmethod
    async def setup_doctor_live_demo(
        db: Session,
        doctor_name: str,
        doctor_phone: str,
        clinic_name: str = "Consultorios Médicos San Martín (Demo)",
        boss_phone: Optional[str] = None,
        secondary_phone: Optional[str] = None,
        slug: str = "demo_consultorio",
        send_welcome_whatsapp: bool = True
    ) -> Dict[str, Any]:
        """
        Activates or reconfigures a live clinical demo on-the-fly from WhatsApp (Modo Jefe) or CLI:
        1. Updates or creates the demo tenant with the doctor's name, clinic name, and phone.
        2. Clears past demo appointments and waitlist entries for a 100% clean slate.
        3. Pre-registers Javier's personal phone in the waitlist as 'Laura Benítez' (activa).
        4. Binds the secondary phone session directly to this clinic tenant.
        5. Sends an official welcome WhatsApp alert to the doctor's real phone.
        """
        from app.services.boss_mode import normalize_argentine_phone

        clean_doc_phone = "".join(filter(str.isdigit, doctor_phone))
        norm_doc_phone = normalize_argentine_phone(clean_doc_phone)

        # Normalize boss and secondary phones
        default_boss = "".join(filter(str.isdigit, str(settings.WHATSAPP_ALERT_PHONE or "5493434536447")))
        actual_boss = "".join(filter(str.isdigit, boss_phone)) if boss_phone else default_boss
        actual_sec = "".join(filter(str.isdigit, secondary_phone)) if secondary_phone else "5493435730520"

        # Format doctor title nicely if needed
        clean_doc_name = doctor_name.strip()
        if not any(clean_doc_name.lower().startswith(p) for p in ["dr.", "dr ", "dra.", "dra ", "doctor", "doctora"]):
            clean_doc_name = f"Dr. {clean_doc_name}"

        # 1. Get or create Tenant
        tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
        if not tenant:
            tenant = Tenant(
                slug=slug,
                name=clinic_name,
                business_type="salud",
                owner_name=clean_doc_name,
                owner_phone=norm_doc_phone,
                branding_header=f"🏥 *{clinic_name}*",
                modules_enabled='["turnos_rellena_huecos", "recordatorios", "faq"]',
                knowledge_base=json.dumps({
                    "especialidad": "Medicina General y Odontología",
                    "horarios": "Lunes a Viernes 08:00 a 20:00 hs",
                    "profesional": clean_doc_name
                }, ensure_ascii=False),
                active=True
            )
            db.add(tenant)
            db.commit()
            db.refresh(tenant)
        else:
            tenant.name = clinic_name
            tenant.owner_name = clean_doc_name
            tenant.owner_phone = norm_doc_phone
            tenant.branding_header = f"🏥 *{clinic_name}*"
            tenant.active = True
            tenant.knowledge_base = json.dumps({
                "especialidad": "Medicina General y Odontología",
                "horarios": "Lunes a Viernes 08:00 a 20:00 hs",
                "profesional": clean_doc_name
            }, ensure_ascii=False)
            db.commit()
            db.refresh(tenant)

        # 2. Clean past appointments & waitlist
        db.query(Appointment).filter(Appointment.tenant_id == tenant.id).delete()
        db.query(WaitlistEntry).filter(WaitlistEntry.tenant_id == tenant.id).delete()
        db.commit()

        # 3. Pre-register Javier's personal phone in waitlist as Laura Benítez
        wl_entry = WaitlistEntry(
            tenant_id=tenant.id,
            patient_name="Laura Benítez",
            patient_phone=actual_boss,
            doctor_or_service=f"{clean_doc_name} - Odontología",
            preferred_time_range="Por la tarde",
            status="activa"
        )
        db.add(wl_entry)
        db.commit()
        db.refresh(wl_entry)

        # 4. Pre-bind active session for doctor, secondary phone and boss phone
        TenantService.set_active_session(db, norm_doc_phone, tenant.slug)
        TenantService.set_active_session(db, actual_sec, tenant.slug)
        TenantService.set_active_session(db, actual_boss, tenant.slug)

        # 5. Send Welcome WhatsApp Message to the Doctor
        if send_welcome_whatsapp and norm_doc_phone:
            welcome_text = (
                f"🏥 *{clinic_name}*\n\n"
                f"¡Hola *{clean_doc_name}*! Te damos la bienvenida a *Sofía AI*.\n\n"
                f"A partir de este momento, este celular queda conectado como la *línea ejecutiva* de tu consultorio.\n\n"
                f"Vas a recibir acá en tiempo real las notificaciones de nuevos turnos agendados, cancelaciones imprevistas y vacantes recuperadas automáticamente."
            )
            try:
                # 1. Attempt sending official Meta Utility Template (bypasses 24h window)
                sent_template = await whatsapp.send_whatsapp_template(
                    to_phone=norm_doc_phone,
                    template_name="activacion_linea_ejecutiva_v1",
                    language_code="es_AR",
                    body_params=[clean_doc_name, clinic_name]
                )
                if not sent_template:
                    # 2. Fallback to direct text (works if 24h window is open or in simulation)
                    await whatsapp.send_whatsapp_message(to_phone=norm_doc_phone, text=welcome_text)
                logger.info(f"📲 Sent welcome WhatsApp alert to Doctor {clean_doc_name} (+{norm_doc_phone}) (template={sent_template})")
            except Exception as e:
                logger.error(f"Error sending welcome WhatsApp to doctor: {e}")

        return {
            "status": "success",
            "tenant_id": tenant.id,
            "tenant_slug": tenant.slug,
            "clinic_name": clinic_name,
            "doctor_name": clean_doc_name,
            "doctor_phone": norm_doc_phone,
            "waitlist_phone": actual_boss,
            "waitlist_id": wl_entry.id,
            "patient_phone": actual_sec
        }

    @staticmethod
    def slugify_clinic_name(clinic_name: str) -> str:
        """Converts any clinic name into a clean, unique-friendly ASCII slug."""
        normalized = unicodedata.normalize("NFKD", (clinic_name or "").strip())
        ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
        slug = re.sub(r"[^a-z0-9]+", "_", ascii_only).strip("_")
        return slug or "consultorio_demo"

    @staticmethod
    def build_deep_link_keyword(slug: str) -> str:
        """Builds a clean deep-link keyword from a slug (e.g. 'clinica_san_martin' -> 'Clinica_San_Martin')."""
        return "_".join(part.capitalize() for part in slug.split("_") if part) or "Consultorio_Demo"

    @staticmethod
    def parse_demo_dispatch_args(clean_text: str) -> Dict[str, Any]:
        """
        Parses WhatsApp Boss Mode '#demo enviar ...' commands.
        Supports:
          - Classic:  #demo enviar 549343XXXXXXX Maxi
          - Custom:   #demo enviar 549343XXXXXXX Carlos | Clínica San Martín | Dr. Juan Pérez | Odontología | 11:00
        """
        # Strip leading '#demo <verb>'
        body = re.sub(r"^#?demo\s+(?:enviar|mandar|disparar|avenida)\s+", "", clean_text.strip(), flags=re.IGNORECASE).strip()
        if not body:
            return {"valid": False, "error": "missing_args"}

        segments = [seg.strip() for seg in body.split("|")]
        first_seg_parts = segments[0].split()
        if not first_seg_parts:
            return {"valid": False, "error": "missing_args"}

        phone_digits = "".join(filter(str.isdigit, first_seg_parts[0]))
        if len(phone_digits) < 8:
            return {"valid": False, "error": "invalid_phone"}

        contact_name = " ".join(first_seg_parts[1:]).strip() or "Maxi"

        # Classic Consultorio Avenida default when no pipe customization is provided
        if len(segments) == 1:
            if contact_name.lower() in {"consultorio avenida", "consultorio", "avenida"}:
                contact_name = "Jorge Cáceres"
            return {
                "valid": True,
                "phone": phone_digits,
                "contact_name": contact_name,
                "clinic_name": "Consultorio Avenida",
                "doctor_name": "Dra. Gabriela Pesutto",
                "specialty": "Médica Clínica (PAMI)",
                "appointment_hour": "10:30",
                "slug": "consultorio_avenida",
            }

        clinic_name = segments[1] or "Consultorio Demo"
        doctor_name = segments[2] if len(segments) > 2 and segments[2] else "Dirección Médica"
        specialty = segments[3] if len(segments) > 3 and segments[3] else "Atención Médica Integral"
        appointment_hour = segments[4] if len(segments) > 4 and re.match(r"^\d{1,2}:\d{2}$", segments[4]) else "10:30"

        return {
            "valid": True,
            "phone": phone_digits,
            "contact_name": contact_name,
            "clinic_name": clinic_name,
            "doctor_name": doctor_name,
            "specialty": specialty,
            "appointment_hour": appointment_hour,
            "slug": TenantService.slugify_clinic_name(clinic_name),
        }

    @staticmethod
    async def setup_clinic_demo(
        db: Session,
        target_phone: str,
        contact_name: str = "Maxi",
        clinic_name: str = "Consultorio Avenida",
        doctor_name: str = "Dra. Gabriela Pesutto",
        specialty: str = "Médica Clínica (PAMI)",
        appointment_hour: str = "10:30",
        slug: Optional[str] = None,
        obras_sociales: Optional[List[str]] = None,
        owner_phone: Optional[str] = None,
        include_waitlist: bool = True
    ) -> Dict[str, Any]:
        """
        Generic Multi-Clinic Demo Launcher:
        Creates or updates an isolated Tenant for ANY clinic/consultorio without
        overwriting other demos, binds target_phone's session, creates tomorrow's
        interactive appointment, and sends the official Meta reminder.
        """
        from app.services.boss_mode import normalize_argentine_phone
        from app.services.appointment_service import format_appointment_datetime

        clean_target = "".join(filter(str.isdigit, target_phone))
        norm_target = normalize_argentine_phone(clean_target)
        raw_owner = owner_phone or str(settings.WHATSAPP_ALERT_PHONE or "5493434536447")
        effective_owner = "".join(filter(str.isdigit, raw_owner))

        clean_slug = (slug or TenantService.slugify_clinic_name(clinic_name)).lower().strip()
        deep_link_kw = TenantService.build_deep_link_keyword(clean_slug)

        # Ensure deep_link_keyword doesn't collide with a different tenant
        kw_collision = db.query(Tenant).filter(
            Tenant.deep_link_keyword == deep_link_kw,
            Tenant.slug != clean_slug
        ).first()
        if kw_collision:
            deep_link_kw = f"{deep_link_kw}_{clean_slug[-4:]}"

        default_os = obras_sociales or [
            "PAMI (Atención integral a jubilados y pensionados)",
            "OSER (ex IOSPER)",
            "OSECAC",
            "Particular con reintegro",
            "Obras Sociales principales y prepagas"
        ]
        has_pami = any("pami" in os_item.lower() for os_item in default_os) or "pami" in (specialty or "").lower()

        kb_data = {
            "clinica": clinic_name,
            "profesional": doctor_name,
            "especialidad": specialty,
            "obras_sociales": default_os,
            "atencion_pami": (
                f"Sí, {doctor_name} atiende pacientes de PAMI. Se atiende con carnet de afiliado (digital o credencial plástica) y DNI vigente."
                if has_pami
                else f"Consultá por cobertura vigente en {clinic_name}. Atendemos con credencial de obra social y DNI."
            ),
            "recetas_y_farmacia": (
                "Para solicitar renovación de recetas crónicas o resolver recetas rebotadas en farmacia, "
                "el paciente puede pedirlo directamente por este WhatsApp indicando su Nombre, DNI/Afiliado, Obra Social y Medicamento. "
                "Las recetas electrónicas pueden demorar hasta 24 hs hábiles en impactar en el sistema farmacéutico. "
                f"{doctor_name} las carga en el sistema oficial y le avisamos al paciente por este mismo WhatsApp apenas estén listas para retirar en la farmacia."
            ),
            "horarios": "Lunes a Viernes de 8:30 a 12:30 hs y de 16:30 a 20:00 hs",
            "direccion": clinic_name,
            "modalidad_gestion": "Atención médica integral con gestión autónoma de turnos, recetas digitales y trámites de farmacia para evitar esperas y traslados innecesarios."
        }

        branding = f"🏥 *{clinic_name.upper()}*\n_{doctor_name} · {specialty}_\n"

        # 1. Get or create isolated Tenant
        tenant = db.query(Tenant).filter(Tenant.slug == clean_slug).first()
        if not tenant:
            tenant = Tenant(
                slug=clean_slug,
                name=clinic_name,
                business_type="salud",
                owner_name=doctor_name,
                owner_phone=effective_owner,
                branding_header=branding,
                deep_link_keyword=deep_link_kw,
                modules_enabled=json.dumps(["turnos_rellena_huecos", "recordatorios", "recetas_digitales", "faq"]),
                knowledge_base=json.dumps(kb_data, ensure_ascii=False),
                active=True,
                is_paused=False
            )
            db.add(tenant)
            db.commit()
            db.refresh(tenant)
        else:
            # Preserve existing notification prefs & learned RAG rules if already present
            try:
                existing_kb = json.loads(tenant.knowledge_base) if tenant.knowledge_base else {}
                if isinstance(existing_kb, dict):
                    if "notificaciones_secretaria" in existing_kb:
                        kb_data["notificaciones_secretaria"] = existing_kb["notificaciones_secretaria"]
                    if "learned_faqs" in existing_kb:
                        kb_data["learned_faqs"] = existing_kb["learned_faqs"]
                    if "reglas_aprendidas" in existing_kb:
                        kb_data["reglas_aprendidas"] = existing_kb["reglas_aprendidas"]
            except Exception:
                pass
            tenant.name = clinic_name
            tenant.owner_name = doctor_name
            tenant.owner_phone = effective_owner
            tenant.branding_header = branding
            tenant.deep_link_keyword = deep_link_kw
            tenant.modules_enabled = json.dumps(["turnos_rellena_huecos", "recordatorios", "recetas_digitales", "faq"])
            tenant.knowledge_base = json.dumps(kb_data, ensure_ascii=False)
            tenant.active = True
            tenant.is_paused = False
            db.commit()
            db.refresh(tenant)

        # 2. Bind active session for target phone and secretary phone
        TenantService.set_active_session(db, norm_target, tenant.slug)
        TenantService.set_active_session(db, effective_owner, tenant.slug)

        # 3. Clean past test appointments for this target phone in this tenant
        db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.patient_phone.in_([norm_target, clean_target])
        ).delete()
        db.commit()

        # 4. Calculate appointment date for tomorrow at appointment_hour (local UTC-3)
        now_dt = utc_now()
        local_now = now_dt - timedelta(hours=3)
        tom_local = local_now + timedelta(days=1)
        try:
            h_str, m_str = appointment_hour.split(":")
            hour_val, min_val = int(h_str), int(m_str)
        except Exception:
            hour_val, min_val = 10, 30

        apt_local = tom_local.replace(hour=hour_val, minute=min_val, second=0, microsecond=0)
        apt_utc = apt_local + timedelta(hours=3)

        new_apt = Appointment(
            tenant_id=tenant.id,
            patient_name=contact_name,
            patient_phone=norm_target,
            doctor_or_service=f"{doctor_name} ({specialty})",
            appointment_date=apt_utc,
            status="recordatorio_24h",
            notes="Turno demo interactivo oficial",
            reminder_24h_sent_at=now_dt
        )
        db.add(new_apt)
        db.commit()
        db.refresh(new_apt)

        # 5. Optional backup waitlist candidate so gap-fill cascade works during live demos
        if include_waitlist:
            waitlist_label = "Laura Benítez (PAMI)" if has_pami else "Laura Benítez (Lista de Espera)"
            existing_wl = db.query(WaitlistEntry).filter(
                WaitlistEntry.tenant_id == tenant.id,
                WaitlistEntry.patient_phone == effective_owner
            ).first()
            if not existing_wl:
                wl = WaitlistEntry(
                    tenant_id=tenant.id,
                    patient_name=waitlist_label,
                    patient_phone=effective_owner,
                    doctor_or_service=f"{doctor_name} ({specialty})",
                    preferred_time_range="Mañana después de las 10:00 hs",
                    status="activa"
                )
                db.add(wl)
                db.commit()
            else:
                existing_wl.patient_name = waitlist_label
                existing_wl.doctor_or_service = f"{doctor_name} ({specialty})"
                existing_wl.status = "activa"
                existing_wl.offered_appointment_id = None
                db.commit()

        # 6. Format and send interactive reminder (with natural article for Dr./Dra.)
        date_str = format_appointment_datetime(new_apt.appointment_date)
        full_day_str = format_appointment_datetime(new_apt.appointment_date, include_day_name=True)
        if " a las " in full_day_str:
            tpl_day_part, tpl_hour_part = full_day_str.split(" a las ", 1)
            tpl_hour_part = tpl_hour_part.replace(" hs", "").strip()
        else:
            tpl_day_part, tpl_hour_part = date_str, appointment_hour

        doc_lower = (doctor_name or "").strip().lower()
        if doc_lower.startswith("dra"):
            doctor_phrase = f"con la *{doctor_name}*"
        elif doc_lower.startswith("dr"):
            doctor_phrase = f"con el *{doctor_name}*"
        else:
            doctor_phrase = f"con *{doctor_name}*"

        body_text = (
            f"Hola *{contact_name}*! Te recordamos que *MAÑANA* es tu turno "
            f"el día *{date_str}* {doctor_phrase} ({specialty}) en *{clinic_name}*.\n\n"
            f"⏰ Por favor confirmá tu asistencia antes de las *18:00 hs de hoy* para conservar tu lugar en agenda."
        )
        buttons = [
            {"id": f"confirm_apt_{new_apt.id}", "title": "SÍ, CONFIRMO"},
            {"id": f"cancel_apt_{new_apt.id}", "title": "NO, REPROGRAMAR"}
        ]

        sent = await whatsapp.send_whatsapp_interactive_buttons(
            to_phone=norm_target,
            body_text=TenantService.format_branded_message(tenant, body_text),
            buttons=buttons,
            header_text=f"🏥 {clinic_name[:30]}",
            template_name="recordatorio_turno_v2",
            template_body_params=[
                contact_name,
                clinic_name,
                f"Mañana {tpl_day_part}",
                tpl_hour_part,
                f"{doctor_name} ({specialty})",
                clinic_name
            ]
        )

        return {
            "status": "success",
            "sent": sent,
            "tenant_id": tenant.id,
            "tenant_slug": tenant.slug,
            "deep_link_keyword": tenant.deep_link_keyword,
            "appointment_id": new_apt.id,
            "patient_name": contact_name,
            "patient_phone": norm_target,
            "doctor": doctor_name,
            "specialty": specialty,
            "clinic": clinic_name,
            "date_display": date_str
        }

    @staticmethod
    async def setup_consultorio_avenida_demo(
        db: Session,
        target_phone: str,
        contact_name: str = "Maxi",
        doctor_name: str = "Dra. Gabriela Pesutto",
        specialty: str = "Médica Clínica (PAMI)",
        clinic_name: str = "Consultorio Avenida",
        appointment_hour: str = "10:30"
    ) -> Dict[str, Any]:
        """Backwards-compatible shortcut for Consultorio Avenida demo."""
        return await TenantService.setup_clinic_demo(
            db=db,
            target_phone=target_phone,
            contact_name=contact_name,
            clinic_name=clinic_name,
            doctor_name=doctor_name,
            specialty=specialty,
            appointment_hour=appointment_hour,
            slug="consultorio_avenida",
            include_waitlist=True
        )

    @staticmethod
    def _find_tenant_any_state(db: Session, slug_or_query: str) -> Optional[Tenant]:
        q = (slug_or_query or "").strip()
        if not q:
            return None
        clean_slug = TenantService.slugify_clinic_name(q)
        return db.query(Tenant).filter(
            (Tenant.slug == q.lower())
            | (Tenant.slug == clean_slug)
            | (Tenant.deep_link_keyword.ilike(q))
        ).first()

    @staticmethod
    def list_clinic_demos(db: Session) -> str:
        """Returns a concise WhatsApp summary of all health clinics/demos (active & closed)."""
        clinics = (
            db.query(Tenant)
            .filter(Tenant.business_type == "salud")
            .order_by(Tenant.active.desc(), Tenant.updated_at.desc())
            .all()
        )
        if not clinics:
            return "🏥 Todavía no hay consultorios registrados en la base."

        lines = ["🏥 *CONSULTORIOS Y DEMOS REGISTRADOS*\n"]
        for t in clinics:
            if t.active and not getattr(t, "is_paused", False):
                badge = "🟢 ACTIVO"
            elif t.active and getattr(t, "is_paused", False):
                badge = "⏸️ PAUSADO"
            else:
                badge = "🔴 CERRADO"

            active_apts = db.query(Appointment).filter(
                Appointment.tenant_id == t.id,
                Appointment.status.in_(["agendado", "recordatorio_48h", "recordatorio_24h", "confirmado"])
            ).count()

            lines.append(
                f"{badge} *{t.name}*\n"
                f"   • Slug: `{t.slug}` | Turnos activos: {active_apts}\n"
                f"   • Prof.: {t.owner_name or 'N/D'} | Sec.: `+{t.owner_phone}`"
            )

        lines.append(
            "\n💡 *Comandos rápidos:*\n"
            "• `#demo cerrar <slug>` → apaga una demo y limpia sus avisos\n"
            "• `#demo activar <slug>` → vuelve a activar un consultorio\n"
            "• `#demo enviar <tel> <nombre> | <Clínica> | <Doctor> | <Especialidad>`"
        )
        return "\n".join(lines)

    @staticmethod
    def close_clinic_demo(db: Session, slug_or_query: str) -> Dict[str, Any]:
        """
        Cleanly shuts down a finished clinic demo so crons never fire again:
        - Sets active=False and is_paused=True.
        - Removes demo test appointments and demo waitlist entries.
        - Clears TenantSession bindings pointing to this slug.
        """
        tenant = TenantService._find_tenant_any_state(db, slug_or_query)
        if not tenant:
            return {
                "ok": False,
                "message": f"⚠️ No encontré ningún consultorio con slug `{slug_or_query}`. Usá `#demo listar` para ver los disponibles."
            }

        tenant.active = False
        tenant.is_paused = True

        cleaned_apts = db.query(Appointment).filter(
            Appointment.tenant_id == tenant.id,
            Appointment.notes.ilike("%demo%")
        ).delete(synchronize_session=False)

        cleaned_wl = db.query(WaitlistEntry).filter(
            WaitlistEntry.tenant_id == tenant.id,
            WaitlistEntry.patient_phone == tenant.owner_phone
        ).delete(synchronize_session=False)

        db.query(TenantSession).filter(
            TenantSession.tenant_slug == tenant.slug
        ).delete(synchronize_session=False)

        cleaned_inquiries = db.query(TenantInquiry).filter(
            TenantInquiry.tenant_id == tenant.id,
            TenantInquiry.status == "pending_secretary"
        ).update({"status": "closed_demo"}, synchronize_session=False)

        db.commit()
        return {
            "ok": True,
            "slug": tenant.slug,
            "name": tenant.name,
            "cleaned_appointments": cleaned_apts,
            "cleaned_waitlist": cleaned_wl,
            "message": (
                f"🔴 *Demo cerrada y silenciada:* *{tenant.name}* (`{tenant.slug}`)\n"
                f"• Estado: desactivada (los crons ya no enviarán avisos).\n"
                f"• Limpieza: {cleaned_apts} turno(s) demo y {cleaned_wl} espera(s) limpiados.\n\n"
                f"💡 Si el consultorio retoma contacto, la reactivás con `#demo activar {tenant.slug}`."
            )
        }

    @staticmethod
    def get_notification_prefs(tenant: Optional[Tenant]) -> Dict[str, Any]:
        """
        Returns secretary notification preferences stored inside tenant.knowledge_base
        (no DB migration needed). Defaults to Quiet / Batch Executive Mode:
        - Normal confirmations ('SÍ, CONFIRMO') and new prescriptions accumulate silently
          for consolidated boards ('reporte' and 'recetas').
        - Live chat mirroring ('INTERACCIÓN EN VIVO') is disabled for secretaries.
        - Urgent events (RAG questions, cancellations, waitlist reassignments, post-cutoff rescues)
          ALWAYS notify immediately regardless of mode.
        """
        defaults = {
            "modo": "silencioso",
            "alertar_confirmaciones": False,
            "alertar_recetas": False,
            "espejo_vivo": False,
        }
        if not tenant or not tenant.knowledge_base:
            return defaults
        try:
            kb = json.loads(tenant.knowledge_base)
            if isinstance(kb, dict) and isinstance(kb.get("notificaciones_secretaria"), dict):
                saved = kb["notificaciones_secretaria"]
                merged = dict(defaults)
                merged.update({
                    k: saved[k]
                    for k in defaults.keys()
                    if k in saved
                })
                return merged
        except Exception:
            pass
        return defaults

    @staticmethod
    def set_notification_prefs(
        db: Session,
        tenant: Tenant,
        mode: Optional[str] = None,
        alertar_confirmaciones: Optional[bool] = None,
        alertar_recetas: Optional[bool] = None,
        espejo_vivo: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Updates and persists secretary notification preferences in tenant.knowledge_base."""
        prefs = TenantService.get_notification_prefs(tenant)
        if mode == "silencioso":
            prefs["modo"] = "silencioso"
            prefs["alertar_confirmaciones"] = False
            prefs["alertar_recetas"] = False
            prefs["espejo_vivo"] = False
        elif mode == "inmediato":
            prefs["modo"] = "inmediato"
            prefs["alertar_confirmaciones"] = True
            prefs["alertar_recetas"] = True
            prefs["espejo_vivo"] = False

        if alertar_confirmaciones is not None:
            prefs["alertar_confirmaciones"] = bool(alertar_confirmaciones)
        if alertar_recetas is not None:
            prefs["alertar_recetas"] = bool(alertar_recetas)
        if espejo_vivo is not None:
            prefs["espejo_vivo"] = bool(espejo_vivo)

        try:
            kb = json.loads(tenant.knowledge_base) if tenant.knowledge_base else {}
            if not isinstance(kb, dict):
                kb = {"texto_libre": str(tenant.knowledge_base)}
        except Exception:
            kb = {"texto_libre": str(tenant.knowledge_base or "")}

        kb["notificaciones_secretaria"] = prefs
        tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
        db.commit()
        db.refresh(tenant)
        return prefs

    @staticmethod
    def activate_clinic_demo(db: Session, slug_or_query: str) -> Dict[str, Any]:
        """Reactivates a previously closed or paused clinic/demo."""
        tenant = TenantService._find_tenant_any_state(db, slug_or_query)
        if not tenant:
            return {
                "ok": False,
                "message": f"⚠️ No encontré ningún consultorio con slug `{slug_or_query}`. Usá `#demo listar` para ver los disponibles."
            }

        tenant.active = True
        tenant.is_paused = False
        db.commit()
        return {
            "ok": True,
            "slug": tenant.slug,
            "name": tenant.name,
            "message": f"🟢 *Consultorio reactivado:* *{tenant.name}* (`{tenant.slug}`) vuelve a estar operativo."
        }

tenant_service = TenantService()
