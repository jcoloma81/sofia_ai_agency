import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch, MagicMock
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, Appointment, PrescriptionRequest
from app.services.tenant_service import tenant_service
from app.services.tenant_dispatcher import tenant_dispatcher
from app.services.appointment_service import (
    AppointmentService,
    normalize_dni,
    format_dni_display,
)


def _mock_gemini_response(text: str):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": text}]}}]
    }
    return resp


def _cleanup_tenant(db, slug: str):
    db.query(TenantSession).filter(TenantSession.tenant_slug == slug).delete(synchronize_session=False)
    existing = db.query(Tenant).filter(Tenant.slug == slug).first()
    if existing:
        db.delete(existing)
    db.commit()


def test_normalize_and_format_dni():
    assert normalize_dni("28.410.520") == "28410520"
    assert normalize_dni("DNI 14 320 890") == "14320890"
    assert normalize_dni("6.543.210") == "6543210"
    assert normalize_dni("A confirmar") is None
    assert normalize_dni("no recuerda") is None
    assert normalize_dni("123") is None
    assert normalize_dni("") is None
    assert normalize_dni(None) is None

    assert format_dni_display("28410520") == "28.410.520"
    assert format_dni_display("28.410.520") == "28.410.520"
    assert format_dni_display("6543210") == "6.543.210"
    assert format_dni_display("") == ""


def test_system_prompt_requires_dni_and_insurance_only_for_healthcare():
    clinic = Tenant(
        slug="clinica_dni_prompt",
        name="Centro Médico Paraná",
        business_type="salud",
        modules_enabled="turnos_rellena_huecos,recetas_digitales",
        knowledge_base='{"obras_sociales": ["OSER", "PAMI", "Particular"]}',
    )
    prompt_clinic = tenant_service.build_tenant_system_prompt(clinic)
    assert "DNI" in prompt_clinic
    assert "Obra Social" in prompt_clinic
    assert '"dni":' in prompt_clinic
    assert '"obra_social":' in prompt_clinic
    assert "COBERTURA / OBRA SOCIAL" in prompt_clinic

    estetica = Tenant(
        slug="estetica_prompt_check",
        name="Estética Bella",
        business_type="estetica",
        modules_enabled="turnos_rellena_huecos",
        knowledge_base='{"servicios": ["Limpieza facial"]}',
    )
    prompt_estetica = tenant_service.build_tenant_system_prompt(estetica)
    assert '"obra_social":' not in prompt_estetica
    assert "PROTOCOLO DE AGENDAMIENTO AUTÓNOMO" in prompt_estetica


@pytest.mark.asyncio
async def test_autonomous_booking_persists_dni_insurance_and_alerts_secretary():
    db = next(get_db())
    slug = "clinica_dni_booking_test"
    _cleanup_tenant(db, slug)

    tenant = Tenant(
        slug=slug,
        name="Centro Médico DNI",
        business_type="salud",
        owner_name="Dr. Martín Morales",
        owner_phone="5493434008811",
        modules_enabled="turnos_rellena_huecos,recetas_digitales",
        knowledge_base='{"obras_sociales": ["OSER", "PAMI", "Particular"]}',
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    now = datetime.now(timezone.utc)
    tomorrow_iso = (now + timedelta(days=1)).replace(hour=13, minute=30, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00")

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_owner_alert, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded:
        mock_http.return_value = _mock_gemini_response(
            f'¡Listo Juan! Tu turno quedó confirmado para mañana con el Dr. Martín Morales bajo tu ficha única (DNI 28.410.520).\n'
            f'[AGENDAR_TURNO: {{"paciente": "Juan Pérez", "dni": "28.410.520", "obra_social": "OSER", "fecha_hora": "{tomorrow_iso}", "servicio": "Dr. Martín Morales"}}]'
        )
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435001122",
            message="Soy Juan Pérez, DNI 28.410.520, obra social OSER, confirmame mañana 10:30"
        )
        assert handled is True
        assert "[AGENDAR_TURNO" not in reply
        assert mock_branded.called
        assert mock_owner_alert.call_count == 1

        alert_kwargs = mock_owner_alert.call_args.kwargs
        assert "28.410.520" in alert_kwargs["fallback_text"]
        assert "OSER" in alert_kwargs["fallback_text"]
        assert "DNI 28.410.520" in alert_kwargs["details_summary"]
        assert "OSER" in alert_kwargs["details_summary"]

    saved_apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_dni == "28410520"
    ).first()
    assert saved_apt is not None
    assert saved_apt.patient_name == "Juan Pérez"
    assert saved_apt.patient_dni == "28410520"
    assert saved_apt.patient_insurance == "OSER"

    # Secretary pre-cutoff report must display DNI & insurance cleanly
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
        ok = await AppointmentService.send_secretary_pre_cutoff_report(db, tenant.id, is_manual=True)
        assert ok is True
        report_txt = mock_wa.call_args.args[1] if len(mock_wa.call_args.args) > 1 else mock_wa.call_args.kwargs["text"]
        assert "Juan Pérez" in report_txt
        assert "DNI 28.410.520" in report_txt
        assert "OSER" in report_txt

    _cleanup_tenant(db, slug)


@pytest.mark.asyncio
async def test_returning_patient_memory_and_family_member_isolation():
    db = next(get_db())
    slug = "clinica_dni_family_test"
    _cleanup_tenant(db, slug)

    tenant = Tenant(
        slug=slug,
        name="Centro Médico Familia",
        business_type="salud",
        owner_name="Dra. Laura Gómez",
        owner_phone="5493434008822",
        modules_enabled="turnos_rellena_huecos",
        knowledge_base='{"obras_sociales": ["OSER", "PAMI"]}',
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    # Prior appointment for daughter (María)
    past_dt = datetime.now(timezone.utc) - timedelta(days=15)
    AppointmentService.create_appointment(
        db=db,
        tenant_id=tenant.id,
        patient_name="María López",
        patient_phone="5493435003344",
        doctor_or_service="Dra. Laura Gómez",
        appointment_date=past_dt,
        patient_dni="35.111.222",
        patient_insurance="OSER"
    )

    future_iso = (datetime.now(timezone.utc) + timedelta(days=2)).replace(hour=14, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00")

    # 1. Daughter books for her mother (Marta) without DNI -> MUST NOT inherit María's DNI!
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        mock_http.return_value = _mock_gemini_response(
            f'¡Listo! Turno reservado para Marta Rodríguez.\n'
            f'[AGENDAR_TURNO: {{"paciente": "Marta Rodríguez", "dni": "", "obra_social": "PAMI", "fecha_hora": "{future_iso}", "servicio": "Dra. Laura Gómez"}}]'
        )
        await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435003344",
            message="Quiero turno para mi mamá Marta Rodríguez, tiene PAMI pero no me acuerdo su DNI ahora"
        )
        # Verify returning patient's known DNI/OS was injected into Gemini systemInstruction
        sent_payload = mock_http.call_args.kwargs["json"]
        sys_text = sent_payload["systemInstruction"]["parts"][0]["text"]
        assert "35.111.222" in sys_text
        assert "OSER" in sys_text

    mother_apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_name == "Marta Rodríguez"
    ).first()
    assert mother_apt is not None
    assert mother_apt.patient_dni is None
    assert mother_apt.patient_insurance == "PAMI"

    # 2. Daughter books for herself omitting DNI -> cleanly reuses her own stored DNI & OSER
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        mock_http.return_value = _mock_gemini_response(
            f'¡Perfecto María! Te agendé manteniendo tus datos habituales.\n'
            f'[AGENDAR_TURNO: {{"paciente": "María López", "dni": "", "obra_social": "", "fecha_hora": "{future_iso}", "servicio": "Dra. Laura Gómez"}}]'
        )
        await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435003344",
            message="Agendame a mí también el mismo día a las 11"
        )

    daughter_new_apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_name == "María López",
        Appointment.appointment_date >= datetime.now(timezone.utc)
    ).first()
    assert daughter_new_apt is not None
    assert daughter_new_apt.patient_dni == "35111222"
    assert daughter_new_apt.patient_insurance == "OSER"

    _cleanup_tenant(db, slug)


@pytest.mark.asyncio
async def test_public_demo_sends_secretary_mirror_card_with_dni():
    db = next(get_db())
    slug = "centro_medico_demo_publico"
    _cleanup_tenant(db, slug)

    demo_tenant = Tenant(
        slug=slug,
        name="Centro Médico Demo",
        business_type="salud",
        owner_name="Dra. Laura Gómez",
        owner_phone="5493434009999",
        modules_enabled="turnos_rellena_huecos,recetas_digitales,self_guided_demo",
        knowledge_base='{"obras_sociales": ["OSER", "PAMI"]}',
        active=True,
        is_paused=False,
    )
    db.add(demo_tenant)
    db.commit()
    db.refresh(demo_tenant)

    tomorrow_iso = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=14, minute=30, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00")

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_buttons, \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_owner_alert, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        mock_http.return_value = _mock_gemini_response(
            f'¡Turno confirmado!\n'
            f'[AGENDAR_TURNO: {{"paciente": "Carlos Méndez", "dni": "24.812.330", "obra_social": "PAMI", "fecha_hora": "{tomorrow_iso}", "servicio": "Dra. Laura Gómez"}}]'
        )
        handled, _ = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=demo_tenant,
            phone="5493435007788",
            message="Soy Carlos Méndez DNI 24.812.330 PAMI quiero turno mañana 11:30"
        )
        assert handled is True
        assert mock_owner_alert.call_count == 0  # Public demo never spams owner
        assert mock_buttons.call_count == 1
        card_body = mock_buttons.call_args.kwargs["body_text"]
        assert "VISTA SECRETARÍA" in card_body
        assert "24.812.330" in card_body
        assert "PAMI" in card_body

    # Also verify Option 3 menu guides users to try booking with DNI & Obra Social,
    # and Option 1 creates demo_apt with DNI & OSER and shows them in the confirm mirror card
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
        handled_opt3, opt3_reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=demo_tenant,
            phone="5493435007788",
            message="",
            interactive_button_id="demo_menu_consulta"
        )
        assert handled_opt3 is True
        assert "DNI y Obra Social" in opt3_reply
        assert mock_wa.called

    with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btn:
        handled_opt1, _ = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=demo_tenant,
            phone="5493435007788",
            message="",
            interactive_button_id="demo_menu_turno"
        )
        assert handled_opt1 is True
        demo_apt = db.query(Appointment).filter(
            Appointment.tenant_id == demo_tenant.id,
            Appointment.patient_phone == "5493435007788"
        ).first()
        assert demo_apt is not None
        assert demo_apt.patient_dni == "28410520"
        assert demo_apt.patient_insurance == "OSER"
        assert mock_btn.called

    with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btn, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        handled_conf, _ = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=demo_tenant,
            phone="5493435007788",
            message="",
            interactive_button_id=f"confirm_apt_{demo_apt.id}"
        )
        assert handled_conf is True
        mirror_txt = mock_btn.call_args.kwargs["body_text"]
        assert "DNI 28.410.520" in mirror_txt
        assert "OSER" in mirror_txt

    _cleanup_tenant(db, slug)


@pytest.mark.asyncio
async def test_short_notice_whatsapp_booking_auto_confirms_and_skips_10min_reminder():
    """
    A patient who just booked via WhatsApp for tomorrow (< 36h ahead) must be marked
    as 'confirmado' immediately so:
    1. The reminder cron NEVER sends a redundant 'confirmá tu turno' 10 minutes later.
    2. The 18:00 hs cutoff NEVER releases their slot to the waitlist.
    Meanwhile, bookings >= 36h ahead remain 'agendado' so they receive the 24h reminder.
    """
    db = next(get_db())
    slug = "clinica_short_notice_test"
    _cleanup_tenant(db, slug)

    tenant = Tenant(
        slug=slug,
        name="Consultorio Sin Spam",
        business_type="salud",
        owner_name="Dra. Gabriela Pesutto",
        owner_phone="5493434008899",
        modules_enabled="turnos_rellena_huecos",
        knowledge_base='{"obras_sociales": ["PAMI", "OSER"]}',
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    now = datetime.now(timezone.utc)
    tomorrow_iso = (now + timedelta(hours=22)).replace(minute=30, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00")
    far_future_iso = (now + timedelta(days=5)).replace(hour=14, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00")

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        # 1. Short-notice booking (tomorrow, ~22h ahead) -> auto 'confirmado'
        mock_http.return_value = _mock_gemini_response(
            f'¡Listo Esther! Turno confirmado para mañana.\n'
            f'[AGENDAR_TURNO: {{"paciente": "Esther Gimenez", "dni": "4.213.689", "obra_social": "PAMI", "fecha_hora": "{tomorrow_iso}", "servicio": "Dra. Gabriela Pesutto"}}]'
        )
        await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435004411",
            message="Soy Esther Gimenez DNI 4213689 PAMI quiero turno mañana"
        )

        # 2. Far-future booking (5 days ahead) -> stays 'agendado' for future 24h reminder
        mock_http.return_value = _mock_gemini_response(
            f'¡Listo Roberto! Turno agendado para la semana que viene.\n'
            f'[AGENDAR_TURNO: {{"paciente": "Roberto Díaz", "dni": "22.333.444", "obra_social": "OSER", "fecha_hora": "{far_future_iso}", "servicio": "Dra. Gabriela Pesutto"}}]'
        )
        await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435004422",
            message="Soy Roberto Díaz DNI 22333444 OSER quiero turno en 5 días"
        )

    esther_apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_dni == "4213689"
    ).first()
    roberto_apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_dni == "22333444"
    ).first()

    assert esther_apt is not None
    assert esther_apt.status == "confirmado"
    assert esther_apt.confirmation_received_at is not None

    assert roberto_apt is not None
    assert roberto_apt.status == "agendado"
    assert roberto_apt.confirmation_received_at is None

    # Cron reminder sweep right after booking -> MUST NOT send redundant reminder to Esther
    with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_rem:
        res = await AppointmentService.scan_and_send_appointment_reminders(db)
        assert res["reminders_24h"] == 0
        assert mock_rem.call_count == 0

    # 18:00 hs cutoff -> MUST NOT release Esther's slot to waitlist
    with patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock):
        offered = await AppointmentService.execute_cutoff_auto_cancellations(db, tenant.id)
        assert offered == 0

    _cleanup_tenant(db, slug)
