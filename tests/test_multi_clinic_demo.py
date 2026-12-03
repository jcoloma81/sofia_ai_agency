import json
import pytest
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, Appointment, WaitlistEntry
from app.services.tenant_service import tenant_service
from app.services.boss_mode import process_boss_message


def _purge_test_tenant(db, slug: str):
    db.query(TenantSession).filter(TenantSession.tenant_slug == slug).delete(synchronize_session=False)
    t = db.query(Tenant).filter(Tenant.slug == slug).first()
    if t:
        db.delete(t)
    db.commit()


@pytest.mark.asyncio
async def test_two_clinic_demos_are_fully_isolated():
    db = next(get_db())
    slug_a = "consultorio_test_alpha"
    slug_b = "clinica_test_beta"
    _purge_test_tenant(db, slug_a)
    _purge_test_tenant(db, slug_b)

    try:
        # 1. Dispatch Clinic Alpha to Maxi
        res_alpha = await tenant_service.setup_clinic_demo(
            db=db,
            target_phone="5493434001111",
            contact_name="Maxi",
            clinic_name="Consultorio Test Alpha",
            doctor_name="Dra. Gabriela Pesutto",
            specialty="Médica Clínica (PAMI)",
            slug=slug_a,
        )
        # 2. Dispatch a completely different clinic to another prospect
        res_beta = await tenant_service.setup_clinic_demo(
            db=db,
            target_phone="5493434002222",
            contact_name="Carlos",
            clinic_name="Clínica Test Beta",
            doctor_name="Dr. Juan Pérez",
            specialty="Odontología Integral",
            obras_sociales=["Iosper", "OSDE", "Particular"],
            appointment_hour="15:00",
            slug=slug_b,
        )

        assert res_alpha["tenant_slug"] == slug_a
        assert res_beta["tenant_slug"] == slug_b
        assert res_alpha["tenant_id"] != res_beta["tenant_id"]

        t_a = db.query(Tenant).filter(Tenant.slug == slug_a).first()
        t_b = db.query(Tenant).filter(Tenant.slug == slug_b).first()
        assert t_a is not None and t_b is not None

        # No cross-contamination of doctor names or branding
        assert "Dra. Gabriela Pesutto" in (t_a.branding_header or "")
        assert "Dr. Juan Pérez" in (t_b.branding_header or "")
        assert "Pesutto" not in (t_b.branding_header or "")
        assert "Pesutto" not in (t_b.knowledge_base or "")

        kb_b = json.loads(t_b.knowledge_base)
        assert kb_b["profesional"] == "Dr. Juan Pérez"
        assert kb_b["clinica"] == "Clínica Test Beta"
        assert "OSDE" in kb_b["obras_sociales"]

        # Sessions remain isolated per prospect phone
        sess_maxi = db.query(TenantSession).filter(TenantSession.phone == "5493434001111").first()
        sess_carlos = db.query(TenantSession).filter(TenantSession.phone == "5493434002222").first()
        assert sess_maxi.tenant_slug == slug_a
        assert sess_carlos.tenant_slug == slug_b
    finally:
        _purge_test_tenant(db, slug_a)
        _purge_test_tenant(db, slug_b)


@pytest.mark.asyncio
async def test_boss_mode_multi_clinic_dispatch_list_close_and_activate():
    db = next(get_db())
    boss_phone = "5493434536447"

    # 1. Dispatch custom clinic via WhatsApp Boss Mode pipe syntax
    handled, reply, action = await process_boss_message(
        db=db,
        sender_phone=boss_phone,
        text="#demo enviar 5493434003333 Lucía | Centro Médico Parque | Dra. Ana Ruiz | Pediatría | 11:30"
    )
    assert handled is True
    assert action == "clinic_demo_dispatched"
    assert "Centro Médico Parque" in reply
    assert "centro_medico_parque" in reply
    assert "Dra. Ana Ruiz" in reply
    assert "#demo cerrar centro_medico_parque" in reply

    # 2. List demos
    handled_list, reply_list, action_list = await process_boss_message(
        db=db,
        sender_phone=boss_phone,
        text="#demo listar"
    )
    assert handled_list is True
    assert action_list == "clinic_demos_listed"
    assert "centro_medico_parque" in reply_list

    # 3. Close finished demo -> active=False, is_paused=True, demo apts & waitlist cleaned
    handled_close, reply_close, action_close = await process_boss_message(
        db=db,
        sender_phone=boss_phone,
        text="#demo cerrar centro_medico_parque"
    )
    assert handled_close is True
    assert action_close == "clinic_demo_closed"
    assert "Demo cerrada y silenciada" in reply_close

    closed_t = db.query(Tenant).filter(Tenant.slug == "centro_medico_parque").first()
    assert closed_t is not None
    assert closed_t.active is False
    assert closed_t.is_paused is True

    # Verify demo appointments & sessions for closed clinic were cleaned
    rem_apts = db.query(Appointment).filter(
        Appointment.tenant_id == closed_t.id,
        Appointment.notes.ilike("%demo%")
    ).count()
    rem_wl = db.query(WaitlistEntry).filter(
        WaitlistEntry.tenant_id == closed_t.id,
        WaitlistEntry.patient_phone == closed_t.owner_phone
    ).count()
    rem_sess = db.query(TenantSession).filter(
        TenantSession.tenant_slug == "centro_medico_parque"
    ).count()
    assert rem_apts == 0
    assert rem_wl == 0
    assert rem_sess == 0

    # Active cron query skips closed clinic while keeping Consultorio Avenida alive
    active_slugs = [t.slug for t in db.query(Tenant).filter(Tenant.active == True).all()]
    assert "centro_medico_parque" not in active_slugs

    # 4. Reactivate if prospect comes back later
    handled_act, reply_act, action_act = await process_boss_message(
        db=db,
        sender_phone=boss_phone,
        text="#demo activar centro_medico_parque"
    )
    assert handled_act is True
    assert action_act == "clinic_demo_activated"
    db.refresh(closed_t)
    assert closed_t.active is True
    assert closed_t.is_paused is False

    # Cleanup: completely purge temporary test clinic so DB stays clean
    _purge_test_tenant(db, "centro_medico_parque")
