import json
import pytest
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, Appointment, WaitlistEntry
from app.services.tenant_service import tenant_service
from app.services.boss_mode import process_boss_message


@pytest.mark.asyncio
async def test_two_clinic_demos_are_fully_isolated():
    db = next(get_db())

    # 1. Dispatch Consultorio Avenida to Maxi
    res_avenida = await tenant_service.setup_clinic_demo(
        db=db,
        target_phone="5493434001111",
        contact_name="Maxi",
        clinic_name="Consultorio Avenida",
        doctor_name="Dra. Gabriela Pesutto",
        specialty="Médica Clínica (PAMI)",
    )
    # 2. Dispatch a completely different clinic to another prospect
    res_san_martin = await tenant_service.setup_clinic_demo(
        db=db,
        target_phone="5493434002222",
        contact_name="Carlos",
        clinic_name="Clínica San Martín",
        doctor_name="Dr. Juan Pérez",
        specialty="Odontología Integral",
        obras_sociales=["Iosper", "OSDE", "Particular"],
        appointment_hour="15:00",
    )

    assert res_avenida["tenant_slug"] == "consultorio_avenida"
    assert res_san_martin["tenant_slug"] == "clinica_san_martin"
    assert res_avenida["tenant_id"] != res_san_martin["tenant_id"]

    t_av = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    t_sm = db.query(Tenant).filter(Tenant.slug == "clinica_san_martin").first()
    assert t_av is not None and t_sm is not None

    # No cross-contamination of doctor names or branding
    assert "Dra. Gabriela Pesutto" in (t_av.branding_header or "")
    assert "Dr. Juan Pérez" in (t_sm.branding_header or "")
    assert "Pesutto" not in (t_sm.branding_header or "")
    assert "Pesutto" not in (t_sm.knowledge_base or "")

    kb_sm = json.loads(t_sm.knowledge_base)
    assert kb_sm["profesional"] == "Dr. Juan Pérez"
    assert kb_sm["clinica"] == "Clínica San Martín"
    assert "OSDE" in kb_sm["obras_sociales"]

    # Sessions remain isolated per prospect phone
    sess_maxi = db.query(TenantSession).filter(TenantSession.phone == "5493434001111").first()
    sess_carlos = db.query(TenantSession).filter(TenantSession.phone == "5493434002222").first()
    assert sess_maxi.tenant_slug == "consultorio_avenida"
    assert sess_carlos.tenant_slug == "clinica_san_martin"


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

    # Cleanup: leave test clinic closed so local test DB stays clean
    tenant_service.close_clinic_demo(db, "centro_medico_parque")
    tenant_service.close_clinic_demo(db, "clinica_san_martin")
