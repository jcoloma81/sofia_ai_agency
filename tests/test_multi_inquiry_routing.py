import json
import pytest
from unittest.mock import AsyncMock, patch
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, TenantInquiry
from app.routers.webhook import receive_whatsapp_webhook
from app.services.tenant_dispatcher import tenant_dispatcher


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


def _create_tenant_with_inquiries(db, slug: str, owner_phone: str):
    _cleanup(db, slug)
    tenant = Tenant(
        slug=slug,
        name="Consultorio Multi Consulta",
        business_type="salud",
        owner_name="Secretaria Ana",
        owner_phone=owner_phone,
        knowledge_base=json.dumps({"clinica": "Consultorio Multi Consulta"}, ensure_ascii=False),
        active=True,
        is_paused=False,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)

    inq1 = TenantInquiry(
        tenant_id=tenant.id,
        patient_phone="5493434001001",
        patient_name="María López",
        question="¿Tienen estacionamiento?",
        status="pending_secretary",
    )
    inq2 = TenantInquiry(
        tenant_id=tenant.id,
        patient_phone="5493434001002",
        patient_name="Carlos Ruiz",
        question="¿Atienden OSDE 210?",
        status="pending_secretary",
    )
    inq3 = TenantInquiry(
        tenant_id=tenant.id,
        patient_phone="5493434001003",
        patient_name="Juan Pérez",
        question="[Caso puntual] Mi receta de PAMI no impactó en farmacia",
        status="pending_secretary",
    )
    db.add_all([inq1, inq2, inq3])
    db.commit()
    db.refresh(inq1)
    db.refresh(inq2)
    db.refresh(inq3)

    kb = json.loads(tenant.knowledge_base)
    kb["pending_inquiry_wamids"] = {
        "wamid.inq1": inq1.id,
        "wamid.inq2": inq2.id,
        "wamid.inq3": inq3.id,
    }
    tenant.knowledge_base = json.dumps(kb, ensure_ascii=False)
    db.commit()
    return tenant, [inq1, inq2, inq3]


@pytest.mark.asyncio
async def test_swipe_reply_via_meta_context_id_routes_to_exact_patient():
    """
    With 3 pending inquiries, replying by swiping on alert #2 (Meta context.id = 'wamid.inq2')
    MUST send the answer strictly to patient #2 (Carlos), memorize the general FAQ,
    and leave patients #1 and #3 untouched.
    """
    db = next(get_db())
    slug = "clinica_multi_swipe_test"
    owner_phone = "5493434009111"
    tenant, (inq1, inq2, inq3) = _create_tenant_with_inquiries(db, slug, owner_phone)

    try:
        meta_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "1306573512540922"},
                        "contacts": [{"profile": {"name": "Secretaria Ana"}}],
                        "messages": [{
                            "id": "wamid.incoming.swipe.test.1",
                            "from": owner_phone,
                            "type": "text",
                            "text": {"body": "Sí, atendemos OSDE plan 210 con orden."},
                            "context": {"from": "5493435720312", "id": "wamid.inq2"}
                        }]
                    }
                }]
            }]
        }

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded:
            res = await receive_whatsapp_webhook(_FakeRequest(meta_payload), db=db)

        assert res["status"] == "success"
        mock_branded.assert_awaited_once()
        sent_to = mock_branded.await_args.args[1]
        sent_body = mock_branded.await_args.args[2]
        assert sent_to == inq2.patient_phone
        assert "Carlos Ruiz" in sent_body
        assert "OSDE plan 210" in sent_body

        db.refresh(inq1)
        db.refresh(inq2)
        db.refresh(inq3)
        db.refresh(tenant)
        assert inq2.status == "answered"
        assert inq1.status == "pending_secretary"
        assert inq3.status == "pending_secretary"
        assert "te quedan *2* consulta(s) pendiente(s)" in res["reply"].lower()

        kb = json.loads(tenant.knowledge_base)
        assert any("OSDE plan 210" in f["answer"] for f in kb.get("learned_faqs", []))
        assert "wamid.inq2" not in kb.get("pending_inquiry_wamids", {})
    finally:
        _cleanup(db, slug)


@pytest.mark.asyncio
async def test_explicit_hash_id_prefix_routes_personal_case_without_memorizing():
    """
    With multiple pending inquiries, writing '#<id> <answer>' routes directly to that
    inquiry, strips '#<id>' from the patient message, and never memorizes personal cases.
    """
    db = next(get_db())
    slug = "clinica_multi_prefix_test"
    owner_phone = "5493434009112"
    tenant, (inq1, inq2, inq3) = _create_tenant_with_inquiries(db, slug, owner_phone)

    try:
        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded:
            handled, reply = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=owner_phone,
                message=f"#{inq3.id} Ya recargamos tu receta en PAMI, podés pasar a las 18 hs.",
            )

        assert handled is True
        mock_branded.assert_awaited_once()
        assert mock_branded.await_args.args[1] == inq3.patient_phone
        assert f"#{inq3.id}" not in mock_branded.await_args.args[2]
        assert "Ya recargamos tu receta en PAMI" in mock_branded.await_args.args[2]

        db.refresh(inq3)
        db.refresh(tenant)
        assert inq3.status == "answered"
        kb = json.loads(tenant.knowledge_base)
        assert kb.get("learned_faqs", []) == []
    finally:
        _cleanup(db, slug)


@pytest.mark.asyncio
async def test_free_text_with_multiple_inquiries_triggers_disambiguator_then_sends_on_number():
    """
    If the secretary forgets to swipe or prefix '#ID' while multiple inquiries are open,
    Sofía MUST NOT send anything to any patient yet; instead it stores a draft and asks
    which numbered inquiry to answer. Answering '1' sends the draft to inquiry #1.
    """
    db = next(get_db())
    slug = "clinica_multi_disambig_test"
    owner_phone = "5493434009113"
    tenant, (inq1, inq2, inq3) = _create_tenant_with_inquiries(db, slug, owner_phone)

    try:
        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded:
            # Step 1: Ambiguous free text
            handled1, reply1 = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=owner_phone,
                message="Sí, hay estacionamiento propio a media cuadra.",
            )
            assert handled1 is True
            mock_branded.assert_not_awaited()
            assert "Tenés 3 consultas abiertas" in reply1
            assert "María López" in reply1
            assert "Carlos Ruiz" in reply1

            # Step 2: Secretary picks '1'
            handled2, reply2 = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=owner_phone,
                message="1",
            )
            assert handled2 is True
            mock_branded.assert_awaited_once()
            assert mock_branded.await_args.args[1] == inq1.patient_phone
            assert "estacionamiento propio a media cuadra" in mock_branded.await_args.args[2]

        db.refresh(inq1)
        db.refresh(inq2)
        db.refresh(inq3)
        assert inq1.status == "answered"
        assert inq2.status == "pending_secretary"
        assert inq3.status == "pending_secretary"
    finally:
        _cleanup(db, slug)


@pytest.mark.asyncio
async def test_disambiguator_cancel_and_consultas_board():
    """
    Verifies 'consultas' lists all open inquiries and 'cancelar' discards a pending draft
    without messaging any patient.
    """
    db = next(get_db())
    slug = "clinica_multi_cancel_test"
    owner_phone = "5493434009114"
    tenant, (inq1, inq2, inq3) = _create_tenant_with_inquiries(db, slug, owner_phone)

    try:
        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded:
            # Check 'consultas' board
            h_list, r_list = await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone=owner_phone, message="consultas"
            )
            assert h_list is True
            assert "3 abierta(s)" in r_list
            assert f"#{inq1.id}" in r_list and f"#{inq2.id}" in r_list and f"#{inq3.id}" in r_list

            # Trigger draft then cancel
            await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone=owner_phone, message="Texto por error"
            )
            h_cancel, r_cancel = await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone=owner_phone, message="cancelar"
            )
            assert h_cancel is True
            assert "descartado" in r_cancel.lower()
            mock_branded.assert_not_awaited()
    finally:
        _cleanup(db, slug)
