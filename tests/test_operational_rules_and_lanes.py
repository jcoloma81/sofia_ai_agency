import json
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch, MagicMock

from app.database import get_db
from app.models.tenant import Tenant, Appointment, TenantSession, PrescriptionRequest
from app.services.tenant_service import tenant_service
from app.services.tenant_dispatcher import tenant_dispatcher


def _get_or_create_test_clinic(db):
    slug = "clinica_reglas_test"
    tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
    if not tenant:
        tenant = Tenant(
            slug=slug,
            name="Consultorio Reglas Test",
            business_type="salud",
            owner_phone="5493434555000",
            owner_name="Dra. Gabriela Pesutto",
            modules_enabled='["turnos_rellena_huecos", "recetas_digitales", "recordatorios", "faq"]',
            knowledge_base=json.dumps({
                "clinica": "Consultorio Reglas Test",
                "horarios": "Lunes a Viernes de 8:00 a 18:00 hs",
                "obras_sociales": ["PAMI", "Iosper", "OSECAC", "Particular"]
            }, ensure_ascii=False),
            active=True,
            is_paused=False
        )
        db.add(tenant)
        db.commit()
        db.refresh(tenant)
    else:
        tenant.is_paused = False
        db.commit()
    return tenant


def test_system_prompt_includes_strict_clinical_and_operational_guardrails():
    db = next(get_db())
    tenant = _get_or_create_test_clinic(db)
    prompt = tenant_service.build_tenant_system_prompt(tenant)

    assert "LÍMITES ESTRICTOS (QUÉ TENÉS PROHIBIDO HACER)" in prompt
    assert "NUNCA des diagnósticos médicos" in prompt
    assert "stock en farmacias" in prompt
    assert "NUNCA ejecutes comandos administrativos" in prompt


@pytest.mark.asyncio
async def test_carril_0_role_isolation_and_force_patient_mode():
    db = next(get_db())
    tenant = _get_or_create_test_clinic(db)

    # 1. Role resolver: owner_phone normal text -> secretary
    assert tenant_dispatcher._resolve_sender_role(
        tenant=tenant, clean_phone=tenant.owner_phone, btn_id="", msg_lower="hola buen dia"
    ) == "secretary"

    # 2. Role resolver: owner_phone with force_patient_mode=True -> patient
    assert tenant_dispatcher._resolve_sender_role(
        tenant=tenant, clean_phone=tenant.owner_phone, btn_id="", msg_lower="hola buen dia", force_patient_mode=True
    ) == "patient"

    # 3. Role resolver: external patient sending secretary command -> patient
    external_phone = "5493439888777"
    assert tenant_dispatcher._resolve_sender_role(
        tenant=tenant, clean_phone=external_phone, btn_id="", msg_lower="pausar sofia"
    ) == "patient"

    # 4. External patient sending 'pausar sofia' must NOT pause tenant!
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "¡Hola! ¿En qué puedo ayudarte hoy en Consultorio Reglas Test?"}]}}]
    }
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp), \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=external_phone,
            message="pausar sofia"
        )
        assert handled is True
        db.refresh(tenant)
        assert tenant.is_paused is False
        assert "SOFÍA PAUSADA" not in reply

    # 5. Owner in force_patient_mode=True enters patient AI lane (NOT secretary panel)
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp), \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=tenant.owner_phone,
            message="hola, qué horarios tienen?",
            force_patient_mode=True
        )
        assert handled is True
        assert "PANEL DE SECRETARÍA" not in reply
        assert "Consultorio Reglas Test" in reply


@pytest.mark.asyncio
async def test_reallocated_appointment_general_question_does_not_crash():
    """
    Regression test for UnboundLocalError('past_patient') when a patient whose
    appointment was reallocated after the 18:00 hs cutoff sends a general question.
    """
    db = next(get_db())
    tenant = _get_or_create_test_clinic(db)
    patient_phone = "5493437111222"

    db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_phone == patient_phone
    ).delete()
    db.commit()

    apt = Appointment(
        tenant_id=tenant.id,
        patient_name="Carlos Méndez",
        patient_phone=patient_phone,
        doctor_or_service="Dra. Gabriela Pesutto",
        appointment_date=datetime.now(timezone.utc) + timedelta(days=1),
        status="reasignado_por_falta_confirmacion"
    )
    db.add(apt)
    db.commit()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Hola Carlos, tu turno fue reasignado tras las 18:00 hs. ¿Querés que busquemos una nueva fecha?"}]}}]
    }

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp), \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=patient_phone,
            message="hola, qué pasó con mi turno?"
        )
        assert handled is True
        assert "Carlos" in reply


@pytest.mark.asyncio
async def test_multi_turn_prescription_memory_and_defensive_tag_stripping():
    """
    Verifies that TenantSession persists recent conversation turns so multi-message
    prescription requests keep full context across messages, and strips any leaked tags.
    """
    db = next(get_db())
    tenant = _get_or_create_test_clinic(db)
    patient_phone = "5493437333444"

    db.query(TenantSession).filter(TenantSession.phone == patient_phone).delete()
    db.query(PrescriptionRequest).filter(
        PrescriptionRequest.tenant_id == tenant.id,
        PrescriptionRequest.patient_phone == patient_phone
    ).delete()
    db.commit()

    # Turn 1: Patient mentions only the medication
    resp_turn_1 = MagicMock()
    resp_turn_1.status_code = 200
    resp_turn_1.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "¡Hola! Con gusto te ayudo con el Losartán 50mg. ¿Me pasás tu nombre completo, DNI/afiliado y obra social?"}]}}]
    }

    # Turn 2: Patient provides personal data; simulate even a malformed tag to test defensive stripping
    resp_turn_2 = MagicMock()
    resp_turn_2.status_code = 200
    resp_turn_2.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Perfecto Juan, ya registré tu pedido de Losartán 50mg con PAMI. [PEDIR_RECETA: not-valid-json]"}]}}]
    }

    captured_payloads = []

    async def fake_post(url, json=None, **kwargs):
        captured_payloads.append(json)
        return resp_turn_1 if len(captured_payloads) == 1 else resp_turn_2

    with patch("httpx.AsyncClient.post", side_effect=fake_post), \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock):
        # Turn 1
        h1, r1 = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=patient_phone,
            message="Hola, necesito renovar Losartán 50mg"
        )
        assert h1 is True
        assert "Losartán 50mg" in r1

        # Turn 2
        h2, r2 = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=patient_phone,
            message="Soy Juan Pérez, DNI 20123456, PAMI"
        )
        assert h2 is True
        # Defensive tag stripping must remove malformed internal tag!
        assert "[PEDIR_RECETA" not in r2
        assert "Juan" in r2

        # Verify Gemini received multi-turn history on Turn 2 (user1, model1, user2)
        assert len(captured_payloads) == 2
        turn2_contents = captured_payloads[1]["contents"]
        assert len(turn2_contents) == 3
        assert turn2_contents[0]["role"] == "user"
        assert "Losartán 50mg" in turn2_contents[0]["parts"][0]["text"]
        assert turn2_contents[1]["role"] == "model"
        assert turn2_contents[2]["role"] == "user"
        assert "Juan Pérez" in turn2_contents[2]["parts"][0]["text"]
