import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from app.database import get_db
from app.models.tenant import Tenant, PrescriptionRequest
from app.services.tenant_service import tenant_service
from app.services.tenant_dispatcher import tenant_dispatcher

@pytest.mark.asyncio
async def test_patient_requests_pami_prescription():
    db = next(get_db())
    # 1. Setup tenant
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    if not tenant:
        await tenant_service.setup_consultorio_avenida_demo(
            db=db,
            target_phone="5493435730520",
            contact_name="Laura Benítez"
        )
        tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None

    # Clear past test prescriptions for this patient
    db.query(PrescriptionRequest).filter(
        PrescriptionRequest.tenant_id == tenant.id,
        PrescriptionRequest.patient_phone == "5493435730520"
    ).delete()
    db.commit()

    patient_phone = "5493435730520"
    patient_msg = "Hola Sofía, necesito que me renueven la receta de Losartán 50mg, soy Laura Benítez, mi afiliado PAMI es 1502456789"

    # Simulated Gemini response containing [PEDIR_RECETA] tag
    simulated_gemini_reply = (
        "¡Hola Laura! 👋 Con gusto. Ya tomo tu pedido para renovar la receta de Losartán 50mg con tu número de PAMI. "
        "Se lo paso a la Dra. Gabriela Pesutto para que lo firme y lo cargue en el sistema. "
        "Apenas esté disponible en farmacia te avisamos por acá.\n\n"
        '[PEDIR_RECETA: {"paciente": "Laura Benítez", "dni_o_afiliado": "1502456789", "obra_social": "PAMI", "medicamentos": "Losartán 50mg (60 comp)", "motivo": "Renovación mensual"}]'
    )

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "candidates": [{
            "content": {
                "parts": [{"text": simulated_gemini_reply}]
            }
        }]
    }

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http_post, \
         patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send_wa, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded:

        mock_http_post.return_value = mock_resp

        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=patient_phone,
            message=patient_msg
        )

        assert handled is True
        assert "[PEDIR_RECETA" not in reply  # Tag must be stripped from patient view!
        assert "Laura" in reply

        # Check DB
        pr = db.query(PrescriptionRequest).filter(
            PrescriptionRequest.tenant_id == tenant.id,
            PrescriptionRequest.patient_phone == patient_phone,
            PrescriptionRequest.status == "pendiente"
        ).order_by(PrescriptionRequest.id.desc()).first()

        assert pr is not None
        assert pr.patient_name == "Laura Benítez"
        assert pr.insurance == "PAMI"
        assert pr.affiliate_number == "1502456789"
        assert "Losartán 50mg" in pr.medications

        # Default mode is quiet/batch: prescription is saved for 'recetas' without spamming secretary 1-by-1
        all_calls_text = [
            call.kwargs.get("text", "") or (call.args[1] if len(call.args) > 1 else "")
            for call in mock_send_wa.call_args_list
        ]
        assert not any("INTERACCIÓN EN VIVO" in txt for txt in all_calls_text)
        if tenant_service.get_notification_prefs(tenant).get("alertar_recetas", False):
            assert any("NUEVO PEDIDO DE RECETA DIGITAL" in txt for txt in all_calls_text)
        else:
            assert not any("NUEVO PEDIDO DE RECETA DIGITAL" in txt for txt in all_calls_text)

@pytest.mark.asyncio
async def test_secretary_query_and_batch_complete_prescriptions():
    db = next(get_db())
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None

    secretary_phone = tenant.owner_phone

    # 1. Secretary queries 'recetas'
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send_wa:
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=secretary_phone,
            message="recetas"
        )
        assert handled is True
        assert "PEDIDOS DE RECETAS PENDIENTES" in reply
        assert "Laura Benítez" in reply
        assert "PAMI" in reply

    # 2. Secretary triggers 'recetas listas'
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send_wa, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded:
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=secretary_phone,
            message="recetas listas"
        )
        assert handled is True
        assert ("RECETAS NOTIFICADAS" in reply or "RECETA NOTIFICADA" in reply)
        assert ("cargada_en_sistema" in reply or "ya está disponible" in reply)

        # Verify in DB: all are now cargada_en_sistema
        pending = db.query(PrescriptionRequest).filter(
            PrescriptionRequest.tenant_id == tenant.id,
            PrescriptionRequest.status == "pendiente"
        ).count()
        assert pending == 0

        # Verify patient received branded WhatsApp notification
        assert mock_branded.called
        patient_call_text = mock_branded.call_args[1].get("body_text", "") or (mock_branded.call_args[0][2] if len(mock_branded.call_args[0]) > 2 else "")
        assert "ya cargó tu receta digital" in patient_call_text
        assert "farmacia" in patient_call_text

@pytest.mark.asyncio
async def test_single_prescription_marked_ready():
    db = next(get_db())
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None

    # Create one pending prescription for Iosper
    pr = PrescriptionRequest(
        tenant_id=tenant.id,
        patient_name="Marcos Gómez",
        patient_phone="5493439991122",
        insurance="Iosper",
        affiliate_number="987654321",
        medications="Enalapril 10mg",
        reason="Vencimiento de orden",
        status="pendiente"
    )
    db.add(pr)
    db.commit()
    db.refresh(pr)

    secretary_phone = tenant.owner_phone

    # Secretary marks single prescription: 'receta lista #pr.id'
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send_wa, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded:
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=secretary_phone,
            message=f"receta lista #{pr.id}"
        )
        assert handled is True
        assert f"Solicitud #{pr.id} completada y notificada" in reply
        assert "Marcos Gómez" in reply

        db.refresh(pr)
        assert pr.status == "cargada_en_sistema"

        # Verify patient received WhatsApp
        assert mock_branded.called
        patient_msg = mock_branded.call_args[1].get("body_text", "") or (mock_branded.call_args[0][2] if len(mock_branded.call_args[0]) > 2 else "")
        assert "Iosper" in patient_msg
        assert "Enalapril 10mg" in patient_msg

@pytest.mark.asyncio
async def test_owner_singular_receta_lista_and_shield():
    db = next(get_db())
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None

    secretary_phone = tenant.owner_phone

    # 1. Create a pending prescription
    pr = PrescriptionRequest(
        tenant_id=tenant.id,
        patient_name="Esther Giménez",
        patient_phone="5493435730520",
        insurance="PAMI",
        affiliate_number="4378980",
        medications="Losartán 40 mg",
        reason="Renovación",
        status="pendiente"
    )
    db.add(pr)
    db.commit()
    db.refresh(pr)

    # 2. Secretary sends singular 'receta lista' without ID
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send_wa, \
         patch("app.services.tenant_service.TenantService.send_branded_notification", new_callable=AsyncMock) as mock_branded:
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=secretary_phone,
            message="receta lista"
        )
        assert handled is True
        assert "RECETA NOTIFICADA" in reply or "RECETAS NOTIFICADAS" in reply
        assert "Esther Giménez" in reply

        db.refresh(pr)
        assert pr.status == "cargada_en_sistema"

    # 3. Secretary sends arbitrary message: must get secretary panel, NOT patient AI!
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send_wa:
        handled, reply = await tenant_dispatcher.process_tenant_message(
            db=db,
            tenant=tenant,
            phone=secretary_phone,
            message="hola que tal"
        )
        assert handled is True
        assert "PANEL DE SECRETARÍA" in reply
        assert "Laura" not in reply

