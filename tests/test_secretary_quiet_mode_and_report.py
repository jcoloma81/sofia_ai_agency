import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch, MagicMock
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, Appointment, PrescriptionRequest, WaitlistEntry
from app.services.tenant_service import tenant_service
from app.services.tenant_dispatcher import tenant_dispatcher
from app.services.appointment_service import AppointmentService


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


@pytest.mark.asyncio
async def test_quiet_mode_no_live_mirror_and_no_normal_confirm_spam():
    db = next(get_db())
    slug = "clinica_quiet_test"
    _cleanup_tenant(db, slug)

    tenant = Tenant(
        slug=slug,
        name="Clínica Cero Ruido",
        business_type="salud",
        owner_name="Dra. Elena Paz",
        owner_phone="5493434009901",
        knowledge_base='{"clinica": "Clínica Cero Ruido"}',
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    # 1. Default prefs must be quiet & live mirror disabled
    prefs = tenant_service.get_notification_prefs(tenant)
    assert prefs["modo"] == "silencioso"
    assert prefs["alertar_confirmaciones"] is False
    assert prefs["alertar_recetas"] is False
    assert prefs["espejo_vivo"] is False

    # 2. Everyday patient FAQ message -> ZERO WhatsApp spam to secretary (no INTERACCIÓN EN VIVO)
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded:
        mock_http.return_value = _mock_gemini_response("Atendemos de lunes a viernes de 8:30 a 20:00 hs.")
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435111222",
            message="¿Qué horarios tienen?"
        )
        assert handled is True
        assert mock_branded.called
        assert mock_wa.call_count == 0

    # 3. Normal appointment confirmation -> saved in DB silently, NO secretary WhatsApp spam
    now = datetime.now(timezone.utc)
    local_now = now - timedelta(hours=3)
    tomorrow_1030_utc = (local_now + timedelta(days=1)).replace(hour=13, minute=30, second=0, microsecond=0)
    apt = Appointment(
        tenant_id=tenant.id,
        patient_name="Jorge Cáceres",
        patient_phone="5493435111222",
        doctor_or_service="Dra. Elena Paz",
        appointment_date=tomorrow_1030_utc,
        status="recordatorio_24h",
    )
    db.add(apt)
    db.commit()
    db.refresh(apt)

    with patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded, \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_owner_alert:
        ok = await AppointmentService.confirm_appointment(db, apt.id, sender_phone="5493435111222")
        assert ok is True
        db.refresh(apt)
        assert apt.status == "confirmado"
        assert mock_branded.called
        assert mock_owner_alert.call_count == 0

    # 4. Post-cutoff rescue (en_oferta_lista_espera -> confirmado) ALWAYS alerts secretary immediately
    apt_rescue = Appointment(
        tenant_id=tenant.id,
        patient_name="Marta Gómez",
        patient_phone="5493435111333",
        doctor_or_service="Dra. Elena Paz",
        appointment_date=tomorrow_1030_utc + timedelta(hours=1),
        status="en_oferta_lista_espera",
    )
    db.add(apt_rescue)
    db.commit()
    db.refresh(apt_rescue)

    with patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock), \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_owner_alert:
        ok = await AppointmentService.confirm_appointment(db, apt_rescue.id, sender_phone="5493435111333")
        assert ok is True
        assert mock_owner_alert.call_count == 1
        assert "último momento" in mock_owner_alert.call_args.kwargs["fallback_text"]

    # 5. Out-of-base RAG question ALWAYS alerts secretary immediately even in quiet mode
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        mock_http.return_value = _mock_gemini_response(
            'Déjame consultarlo con administración y te respondo enseguida. '
            '[CONSULTAR_ADMINISTRACION: {"paciente": "Jorge Cáceres", "pregunta": "¿Tienen estacionamiento?"}]'
        )
        handled, _ = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone="5493435111222",
            message="¿Tienen estacionamiento?"
        )
        assert handled is True
        assert mock_wa.call_count == 1
        assert "CONSULTA DE PACIENTE" in mock_wa.call_args.kwargs["text"]

    # Cleanup
    _cleanup_tenant(db, slug)


@pytest.mark.asyncio
async def test_secretary_toggle_alert_modes_and_full_report_board():
    db = next(get_db())
    slug = "clinica_report_board_test"
    _cleanup_tenant(db, slug)

    tenant = Tenant(
        slug=slug,
        name="Clínica Tablero",
        business_type="salud",
        owner_name="Dr. Mario Silva",
        owner_phone="5493434009902",
        knowledge_base='{"clinica": "Clínica Tablero"}',
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    # 1. Secretary switches to immediate mode via WhatsApp command
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db, tenant=tenant, phone=tenant.owner_phone, message="alertas inmediatas"
        )
        assert handled is True
        assert "MODO INMEDIATO ACTIVADO" in reply
        db.refresh(tenant)
        prefs = tenant_service.get_notification_prefs(tenant)
        assert prefs["alertar_confirmaciones"] is True
        assert prefs["alertar_recetas"] is True
        assert prefs["espejo_vivo"] is False

    # 2. In immediate mode, normal confirmation DOES alert secretary
    now = datetime.now(timezone.utc)
    local_now = now - timedelta(hours=3)
    tomorrow_0930_utc = (local_now + timedelta(days=1)).replace(hour=12, minute=30, second=0, microsecond=0)
    apt1 = Appointment(
        tenant_id=tenant.id,
        patient_name="Sofía Méndez",
        patient_phone="5493435222111",
        doctor_or_service="Dr. Mario Silva",
        appointment_date=tomorrow_0930_utc,
        status="recordatorio_24h",
    )
    db.add(apt1)
    db.commit()
    db.refresh(apt1)

    with patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock), \
         patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_owner_alert:
        await AppointmentService.confirm_appointment(db, apt1.id, sender_phone="5493435222111")
        assert mock_owner_alert.call_count == 1
        assert "Sofía Méndez" in mock_owner_alert.call_args.kwargs["fallback_text"]

    # 3. Switch back to quiet mode
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock):
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db, tenant=tenant, phone=tenant.owner_phone, message="alertas silenciosas"
        )
        assert handled is True
        assert "MODO SILENCIOSO ACTIVADO" in reply
        db.refresh(tenant)
        assert tenant_service.get_notification_prefs(tenant)["modo"] == "silencioso"

    # 4. Manual 'reporte' ALWAYS responds even when 100% of appointments are confirmed,
    #    and includes confirmed appointments + pending recipes count!
    rx = PrescriptionRequest(
        tenant_id=tenant.id,
        patient_name="Carlos Ruiz",
        patient_phone="5493435222333",
        insurance="PAMI",
        affiliate_number="123456",
        medications="Atorvastatina 20mg",
        status="pendiente",
    )
    db.add(rx)
    db.commit()

    with patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_report_send:
        handled, _ = await tenant_dispatcher.process_tenant_message(
            db=db, tenant=tenant, phone=tenant.owner_phone, message="reporte"
        )
        assert handled is True
        assert mock_report_send.call_count == 1
        board_text = mock_report_send.call_args.kwargs["fallback_text"]
        assert "CONFIRMADOS" in board_text
        assert "Sofía Méndez" in board_text
        assert "Agenda 100% confirmada" in board_text
        assert "Recetas pendientes:* 1" in board_text

    # 5. Add an unconfirmed + reassigned appointment and verify grouped board
    apt2 = Appointment(
        tenant_id=tenant.id,
        patient_name="Pedro López",
        patient_phone="5493435222444",
        doctor_or_service="Dr. Mario Silva",
        appointment_date=tomorrow_0930_utc + timedelta(hours=1),
        status="recordatorio_24h",
    )
    apt3 = Appointment(
        tenant_id=tenant.id,
        patient_name="Laura Benítez",
        patient_phone="5493435222555",
        doctor_or_service="Dr. Mario Silva",
        appointment_date=tomorrow_0930_utc + timedelta(hours=2),
        status="rellenado_con_exito",
    )
    db.add_all([apt2, apt3])
    db.commit()

    with patch("app.services.whatsapp.send_owner_or_admin_alert", new_callable=AsyncMock) as mock_report_send:
        await AppointmentService.send_secretary_pre_cutoff_report(db, tenant.id, is_manual=True)
        assert mock_report_send.call_count == 1
        board_text = mock_report_send.call_args.kwargs["fallback_text"]
        assert "CONFIRMADOS" in board_text and "Sofía Méndez" in board_text
        assert "REASIGNADOS" in board_text and "Laura Benítez" in board_text
        assert "SIN CONFIRMAR" in board_text and "Pedro López" in board_text
        assert "mantener a [Nombre]" in board_text

    # Cleanup
    _cleanup_tenant(db, slug)


def test_parse_demo_dispatch_guards_against_clinic_name_as_patient_name():
    parsed = tenant_service.parse_demo_dispatch_args("#demo enviar 5493435730520 consultorio avenida")
    assert parsed["valid"] is True
    assert parsed["clinic_name"] == "Consultorio Avenida"
    assert parsed["contact_name"] == "Jorge Cáceres"

    parsed_named = tenant_service.parse_demo_dispatch_args("#demo enviar 5493435730520 Maxi")
    assert parsed_named["contact_name"] == "Maxi"


@pytest.mark.asyncio
async def test_rag_memorizes_general_faq_but_never_personal_case():
    import json
    db = next(get_db())
    slug = "clinica_rag_scope_test"
    _cleanup_tenant(db, slug)

    tenant = Tenant(
        slug=slug,
        name="Clínica RAG Scope",
        business_type="salud",
        owner_name="Dra. Elena Paz",
        owner_phone="5493434009903",
        knowledge_base='{"clinica": "Clínica RAG Scope"}',
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    try:
        # 1. Personal case (missing PAMI prescription at pharmacy) -> alerts secretary, NEVER memorized
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
             patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
            mock_http.return_value = _mock_gemini_response(
                'Ya mismo consulto con administración sobre tu receta. '
                '[CONSULTAR_ADMINISTRACION: {"pregunta": "La receta de PAMI de Jorge Cáceres no impactó en la farmacia.", "paciente": "Jorge Cáceres", "tipo": "puntual"}]'
            )
            await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone="5493435333111",
                message="Ayer fui a la farmacia y me dijeron que la receta no está subida a PAMI"
            )
            assert mock_wa.call_count == 1
            assert "TRÁMITE / RECLAMO PUNTUAL" in mock_wa.call_args.kwargs["text"]

        # Secretary replies to personal case -> forwarded to patient, learned_faqs stays EMPTY
        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
             patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_patient:
            handled, ack = await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone=tenant.owner_phone,
                message="Ya la volvió a cargar la doctora, que pase en 2 horas"
            )
            assert handled is True
            assert mock_patient.called
            assert "no la guardé como regla general" in ack
            db.refresh(tenant)
            kb = json.loads(tenant.knowledge_base)
            assert kb.get("learned_faqs", []) == []

        # 2. General clinic FAQ -> alerts secretary AND IS memorized in learned_faqs
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
             patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
            mock_http.return_value = _mock_gemini_response(
                'Déjame confirmar ese dato con administración. '
                '[CONSULTAR_ADMINISTRACION: {"pregunta": "¿Tienen estacionamiento propio?", "paciente": "Jorge Cáceres", "tipo": "general"}]'
            )
            await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone="5493435333111",
                message="¿Tienen estacionamiento propio?"
            )
            assert mock_wa.call_count == 1
            assert "CONSULTA DE PACIENTE" in mock_wa.call_args.kwargs["text"]

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
             patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_patient:
            handled, ack = await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone=tenant.owner_phone,
                message="No tenemos propio, pero hay cochera a media cuadra"
            )
            assert handled is True
            assert mock_patient.called
            assert "memorizada con éxito" in ack
            db.refresh(tenant)
            kb = json.loads(tenant.knowledge_base)
            assert len(kb.get("learned_faqs", [])) == 1
            assert "cochera a media cuadra" in kb["learned_faqs"][0]["answer"]
    finally:
        _cleanup_tenant(db, slug)

