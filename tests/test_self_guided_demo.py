import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

from main import app
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, Appointment, PrescriptionRequest, TenantInquiry
from app.models.prospect import Prospect
from app.routers.webhook import receive_whatsapp_webhook
from app.services.tenant_service import tenant_service, TenantService
from app.services.tenant_dispatcher import tenant_dispatcher
from app.services.appointment_service import appointment_service


class _FakeRequest:
    def __init__(self, payload: dict):
        self._payload = payload

    async def json(self):
        return self._payload


def _cleanup_demo_tester(db, phone: str):
    clean = "".join(filter(str.isdigit, phone))
    db.query(TenantSession).filter(TenantSession.phone == clean).delete(synchronize_session=False)
    t = db.query(Tenant).filter(Tenant.slug == TenantService.PUBLIC_DEMO_SLUG).first()
    if t:
        db.query(Appointment).filter(Appointment.tenant_id == t.id, Appointment.patient_phone == clean).delete(synchronize_session=False)
        db.query(PrescriptionRequest).filter(PrescriptionRequest.tenant_id == t.id, PrescriptionRequest.patient_phone == clean).delete(synchronize_session=False)
        db.query(TenantInquiry).filter(TenantInquiry.tenant_id == t.id, TenantInquiry.patient_phone == clean).delete(synchronize_session=False)
    db.commit()


def test_demo_sofia_redirect_route():
    client = TestClient(app)
    for path in ("/demo-sofia", "/demo-salud"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        loc = resp.headers["location"]
        assert loc.startswith("https://wa.me/5493435720312?text=")
        assert "Centro" in loc


@pytest.mark.asyncio
async def test_public_demo_entry_sends_menu_and_single_boss_alert():
    db = next(get_db())
    tester_phone = "5493439001122"
    _cleanup_demo_tester(db, tester_phone)

    try:
        req1 = _FakeRequest({"phone": tester_phone, "message": "Hola, quiero probar la demo de Centro Médico"})
        with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btns, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_msg:
            res1 = await receive_whatsapp_webhook(req1, db=db)

        assert res1["status"] == "success"
        assert res1["tenant"] == TenantService.PUBLIC_DEMO_SLUG
        assert mock_btns.await_count == 1
        sent_buttons = mock_btns.await_args.kwargs["buttons"]
        assert [b["id"] for b in sent_buttons] == ["demo_menu_turno", "demo_menu_receta", "demo_menu_consulta"]
        assert all(len(b["title"]) <= 20 for b in sent_buttons)

        # Silent boss alert sent once
        assert mock_msg.await_count == 1
        assert tester_phone in mock_msg.await_args.kwargs["text"]

        # Second entry within 12h MUST NOT spam boss alert again
        req2 = _FakeRequest({"phone": tester_phone, "message": "Hola, quiero probar la demo de Centro Médico"})
        with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btns2, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_msg2:
            res2 = await receive_whatsapp_webhook(req2, db=db)

        assert res2["status"] == "success"
        assert mock_btns2.await_count == 1
        assert mock_msg2.await_count == 0
    finally:
        _cleanup_demo_tester(db, tester_phone)


@pytest.mark.asyncio
async def test_public_demo_turno_flow_confirm_and_cancel_show_secretary_mirror():
    db = next(get_db())
    tester_phone = "5493439002233"
    _cleanup_demo_tester(db, tester_phone)

    try:
        tenant = tenant_service.ensure_public_centro_medico_demo(db)
        tenant_service.set_active_session(db, tester_phone, tenant.slug)

        # Step 1: Tap '1. Probar Turno'
        with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btns:
            handled, _ = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=tester_phone,
                message="1. Probar Turno",
                interactive_button_id="demo_menu_turno"
            )
        assert handled is True
        assert mock_btns.await_count == 1
        btns = mock_btns.await_args.kwargs["buttons"]
        assert btns[0]["id"].startswith("confirm_apt_")
        assert btns[1]["id"].startswith("cancel_apt_")
        confirm_id = btns[0]["id"]
        cancel_id = btns[1]["id"]

        # Step 2: Tap 'SÍ, CONFIRMO' -> patient confirm + VISTA SECRETARÍA mirror
        with patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded, \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_mirror:
            handled_c, _ = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=tester_phone,
                message="SÍ, CONFIRMO",
                interactive_button_id=confirm_id
            )
        assert handled_c is True
        assert mock_branded.await_count == 1
        assert mock_mirror.await_count == 1
        assert "VISTA SECRETARÍA" in mock_mirror.await_args.kwargs["body_text"]

        # Step 3: Tap 'NO, REPROGRAMAR' -> patient release + Rescate de Huecos mirror
        with patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_branded2, \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_mirror2:
            handled_x, _ = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=tester_phone,
                message="NO, REPROGRAMAR",
                interactive_button_id=cancel_id
            )
        assert handled_x is True
        assert mock_branded2.await_count == 1
        assert mock_mirror2.await_count == 1
        assert "Rescate Automático de Huecos" in mock_mirror2.await_args.kwargs["body_text"]
    finally:
        _cleanup_demo_tester(db, tester_phone)


@pytest.mark.asyncio
async def test_public_demo_receta_and_out_of_kb_inquiry_show_mirror_and_never_pollute_secretary():
    db = next(get_db())
    tester_phone = "5493439003344"
    _cleanup_demo_tester(db, tester_phone)

    try:
        tenant = tenant_service.ensure_public_centro_medico_demo(db)
        tenant_service.set_active_session(db, tester_phone, tenant.slug)

        class _FakeHTTPResp:
            def __init__(self, text_val: str):
                self.status_code = 200
                self._text = text_val

            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": self._text}]}}]}

        # Simulated Gemini reply emitting [PEDIR_RECETA]
        fake_receta_reply = (
            '¡Perfecto Carlos! Ya registré tu pedido de Losartán 50mg por PAMI. '
            '[PEDIR_RECETA: {"paciente": "Carlos Méndez", "dni_o_afiliado": "24812330", "obra_social": "PAMI", "medicamentos": "Losartán 50mg"}]'
        )
        with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=_FakeHTTPResp(fake_receta_reply))), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_patient, \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_mirror, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_owner_wa:
            handled, _ = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=tester_phone,
                message="Soy Carlos Méndez, DNI 24812330, PAMI, Losartán 50mg"
            )
        assert handled is True
        assert mock_patient.await_count == 1
        assert "[PEDIR_RECETA" not in mock_patient.await_args.kwargs["body_text"]
        assert mock_mirror.await_count == 1
        assert "VISTA SECRETARÍA" in mock_mirror.await_args.kwargs["body_text"]
        assert "Losartán 50mg" in mock_mirror.await_args.kwargs["body_text"]
        mock_owner_wa.assert_not_awaited()

        # Simulated Gemini reply emitting [CONSULTAR_ADMINISTRACION]
        fake_inq_reply = (
            'Déjame consultarlo con secretaría para confirmarte con exactitud. '
            '[CONSULTAR_ADMINISTRACION: {"pregunta": "¿Hacen electrocardiogramas a domicilio?", "tipo": "general"}]'
        )
        with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=_FakeHTTPResp(fake_inq_reply))), \
             patch("app.services.tenant_service.tenant_service.send_branded_notification", new_callable=AsyncMock) as mock_patient2, \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_mirror2, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_owner_wa2:
            handled2, _ = await tenant_dispatcher.process_tenant_message(
                db=db,
                tenant=tenant,
                phone=tester_phone,
                message="¿Hacen electrocardiogramas a domicilio?"
            )
        assert handled2 is True
        assert mock_patient2.await_count == 1
        assert "[CONSULTAR_ADMINISTRACION" not in mock_patient2.await_args.kwargs["body_text"]
        assert mock_mirror2.await_count == 1
        assert "Alerta Multi-Consulta" in mock_mirror2.await_args.kwargs["body_text"]
        mock_owner_wa2.assert_not_awaited()

        # Verify zero pending_secretary inquiries were created on demo_centro_medico
        pending_count = db.query(TenantInquiry).filter(
            TenantInquiry.tenant_id == tenant.id,
            TenantInquiry.status == "pending_secretary"
        ).count()
        assert pending_count == 0
    finally:
        _cleanup_demo_tester(db, tester_phone)


@pytest.mark.asyncio
async def test_boss_can_test_public_link_and_exit_with_modo_jefe():
    db = next(get_db())
    # Use a synthetic boss phone (mocked via is_boss_number) so running tests NEVER touches Javier's live session
    boss_phone = "5493439998877"
    _cleanup_demo_tester(db, boss_phone)

    def _fake_is_boss(p: str) -> bool:
        return "".join(filter(str.isdigit, p or "")) == boss_phone

    try:
        req_enter = _FakeRequest({"phone": boss_phone, "message": "Hola, quiero probar la demo de Centro Médico"})
        with patch("app.routers.webhook.is_boss_number", side_effect=_fake_is_boss), \
             patch("app.services.boss_mode.is_boss_number", side_effect=_fake_is_boss), \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btns, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_msg:
            res_enter = await receive_whatsapp_webhook(req_enter, db=db)

        assert res_enter["status"] == "success"
        assert res_enter["tenant"] == TenantService.PUBLIC_DEMO_SLUG
        assert mock_btns.await_count == 1
        assert "modo jefe" in mock_btns.await_args.kwargs["body_text"].lower()
        # Boss testing own link MUST NOT send self-alert
        mock_msg.assert_not_awaited()

        # Exit back to Modo Jefe
        req_exit = _FakeRequest({"phone": boss_phone, "message": "Modo jefe"})
        with patch("app.routers.webhook.is_boss_number", side_effect=_fake_is_boss), \
             patch("app.services.boss_mode.is_boss_number", side_effect=_fake_is_boss), \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_exit_msg:
            res_exit = await receive_whatsapp_webhook(req_exit, db=db)
        assert res_exit["status"] == "success"
        assert res_exit["action"] == "exit_simulation"
        assert "modo jefe" in res_exit["reply"].lower()
        assert "distribuidora" not in res_exit["reply"].lower()
        assert mock_exit_msg.await_count == 1
        db.expire_all()
        boss_after = db.query(Prospect).filter(Prospect.phone == boss_phone).first()
        assert boss_after.campaign == "boss_mode"
        assert boss_after.status == "director"

        # Regression: tapping demo_menu_turno even AFTER exiting or with a stale session in another tenant MUST route to demo_centro_medico
        tenant_service.set_active_session(db, boss_phone, "iron_gym")
        req_btn = _FakeRequest({
            "phone": boss_phone,
            "message": "1. Probar Turno",
            "button_id": "demo_menu_turno"
        })
        with patch("app.routers.webhook.is_boss_number", side_effect=_fake_is_boss), \
             patch("app.services.boss_mode.is_boss_number", side_effect=_fake_is_boss), \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btn_turno:
            res_btn = await receive_whatsapp_webhook(req_btn, db=db)
        assert res_btn["status"] == "success"
        assert res_btn["tenant"] == TenantService.PUBLIC_DEMO_SLUG
        assert mock_btn_turno.await_count == 1
        assert "Dra. Laura Gómez" in mock_btn_turno.await_args.kwargs["body_text"]
    finally:
        _cleanup_demo_tester(db, boss_phone)
        db.query(Prospect).filter(Prospect.phone == boss_phone).delete(synchronize_session=False)
        db.commit()


@pytest.mark.asyncio
async def test_background_crons_skip_public_demo_tenant():
    db = next(get_db())
    tester_phone = "5493439004455"
    _cleanup_demo_tester(db, tester_phone)

    try:
        tenant = tenant_service.ensure_public_centro_medico_demo(db)
        with patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock):
            await tenant_dispatcher.process_tenant_message(
                db=db, tenant=tenant, phone=tester_phone,
                message="1. Probar Turno", interactive_button_id="demo_menu_turno"
            )

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa, \
             patch("app.services.whatsapp.send_whatsapp_interactive_buttons", new_callable=AsyncMock) as mock_btns:
            res_cutoff = await appointment_service.execute_all_cutoff_auto_cancellations(db, tenant_id=tenant.id)
            assert res_cutoff["appointments_cancelled"] == 0
            mock_wa.assert_not_awaited()
            mock_btns.assert_not_awaited()
    finally:
        _cleanup_demo_tester(db, tester_phone)
