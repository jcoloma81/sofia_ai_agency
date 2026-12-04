import pytest
from unittest.mock import AsyncMock, patch
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, TenantInquiry
from app.routers.webhook import receive_whatsapp_webhook
from app.services.tenant_dispatcher import tenant_dispatcher
from app.services.tenant_service import tenant_service


class _FakeRequest:
    def __init__(self, payload: dict):
        self._payload = payload

    async def json(self):
        return self._payload


def _cleanup(db, slug: str):
    db.query(TenantSession).filter(TenantSession.tenant_slug == slug).delete(synchronize_session=False)
    t = db.query(Tenant).filter(Tenant.slug == slug).first()
    if t:
        db.query(TenantInquiry).filter(TenantInquiry.tenant_id == t.id).delete(synchronize_session=False)
        db.delete(t)
    db.commit()


@pytest.mark.asyncio
async def test_demo_cerrar_never_forwarded_as_pending_patient_reply():
    """
    Regression test: when a pending_secretary TenantInquiry exists on a tenant
    owned by the Boss phone, sending '#demo cerrar <slug>' MUST be routed to
    Boss Mode (closing the demo and closing pending inquiries) and NEVER sent
    to the patient as a reply.
    """
    db = next(get_db())
    slug = "consultorio_prio_test"
    boss_phone = "5493434536447"
    patient_phone = "5493435730520"
    _cleanup(db, slug)

    try:
        tenant = Tenant(
            slug=slug,
            name="Consultorio Prio Test",
            business_type="salud",
            owner_name="Javier",
            owner_phone=boss_phone,
            knowledge_base='{"clinica": "Consultorio Prio Test"}',
            active=True,
            is_paused=False,
        )
        db.add(tenant)
        db.commit()
        db.refresh(tenant)

        inq = TenantInquiry(
            tenant_id=tenant.id,
            patient_phone=patient_phone,
            patient_name="Jorge Cáceres",
            question="[Caso puntual] Mi receta no impactó en PAMI",
            status="pending_secretary",
        )
        db.add(inq)
        db.commit()
        db.refresh(inq)

        fake_req = _FakeRequest({"phone": boss_phone, "message": f"#demo cerrar {slug}"})

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded:
            res = await receive_whatsapp_webhook(fake_req, db=db)

        assert res["status"] == "success"
        assert res["action"] == "clinic_demo_closed"
        assert "Demo cerrada y silenciada" in res["reply"]

        # Patient MUST NOT receive any message!
        mock_branded.assert_not_awaited()
        for call in mock_wa.await_args_list:
            to_arg = call.kwargs.get("to_phone") or (call.args[0] if call.args else "")
            assert patient_phone not in str(to_arg)

        # Tenant closed and stale pending inquiry marked closed_demo
        db.refresh(tenant)
        db.refresh(inq)
        assert tenant.active is False
        assert inq.status == "closed_demo"
        assert inq.answer is None
    finally:
        _cleanup(db, slug)


@pytest.mark.asyncio
async def test_tenant_dispatcher_never_forwards_hashtag_command_to_patient():
    """
    Defense-in-depth inside TenantDispatcher: even if a '#...' command somehow
    reaches the owner branch while a pending inquiry exists, it must NEVER be
    forwarded to the patient.
    """
    db = next(get_db())
    slug = "consultorio_guard_test"
    owner_phone = "5493434008811"
    patient_phone = "5493434008822"
    _cleanup(db, slug)

    try:
        tenant = Tenant(
            slug=slug,
            name="Consultorio Guard Test",
            business_type="salud",
            owner_name="Secretaria",
            owner_phone=owner_phone,
            knowledge_base='{"clinica": "Consultorio Guard Test"}',
            active=True,
            is_paused=False,
        )
        db.add(tenant)
        db.commit()
        db.refresh(tenant)

        inq = TenantInquiry(
            tenant_id=tenant.id,
            patient_phone=patient_phone,
            patient_name="Paciente Prueba",
            question="¿Tienen estacionamiento?",
            status="pending_secretary",
        )
        db.add(inq)
        db.commit()
        db.refresh(inq)

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded, \
             patch.object(tenant_dispatcher, "process_owner_instruction", new_callable=AsyncMock, return_value=None):
            handled, reply = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=owner_phone,
                message="#demo cerrar consultorio_guard_test",
            )

        assert handled is True
        mock_branded.assert_not_awaited()
        db.refresh(inq)
        assert inq.status == "pending_secretary"
    finally:
        _cleanup(db, slug)
