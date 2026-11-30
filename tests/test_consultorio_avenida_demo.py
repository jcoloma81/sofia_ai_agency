import pytest
from datetime import datetime, timezone, timedelta
from app.database import get_db
from app.models.tenant import Tenant, TenantSession, Appointment, WaitlistEntry
from app.services.tenant_service import tenant_service
from app.services.tenant_dispatcher import tenant_dispatcher
from app.services.boss_mode import process_boss_message

@pytest.mark.asyncio
async def test_setup_consultorio_avenida_demo():
    db = next(get_db())

    target_phone = "5493434112233"
    contact_name = "Carlos Directivo"

    res = await tenant_service.setup_consultorio_avenida_demo(
        db=db,
        target_phone=target_phone,
        contact_name=contact_name,
        doctor_name="Dra. Gabriela Pesutto",
        specialty="Médica Clínica (PAMI)",
        clinic_name="Consultorio Avenida"
    )

    assert res["status"] == "success"
    assert res["clinic"] == "Consultorio Avenida"
    assert res["doctor"] == "Dra. Gabriela Pesutto"
    assert res["patient_name"] == contact_name
    assert res["patient_phone"] == target_phone

    # Verify tenant in DB
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None
    assert tenant.name == "Consultorio Avenida"
    assert tenant.owner_name == "Dra. Gabriela Pesutto"
    assert "PAMI" in tenant.knowledge_base

    # Verify Appointment in DB
    apt = db.query(Appointment).filter(Appointment.id == res["appointment_id"]).first()
    assert apt is not None
    assert apt.patient_name == contact_name
    assert apt.patient_phone == target_phone
    assert apt.status == "recordatorio_24h"

    # Verify TenantSession in DB
    session = db.query(TenantSession).filter(TenantSession.phone == target_phone).first()
    assert session is not None
    assert session.tenant_slug == "consultorio_avenida"

@pytest.mark.asyncio
async def test_boss_mode_demo_enviar_command():
    db = next(get_db())
    boss_phone = "5493434536447"

    handled, reply, action = await process_boss_message(
        db=db,
        sender_phone=boss_phone,
        text="#demo enviar 5493439998877 Juan Sindicato"
    )

    assert handled is True
    assert action == "consultorio_avenida_demo_dispatched"
    assert "DEMOSTRACIÓN ENVIADA CON ÉXITO" in reply
    assert "Consultorio Avenida" in reply
    assert "Dra. Gabriela Pesutto" in reply
    assert "Juan Sindicato" in reply

@pytest.mark.asyncio
async def test_consultorio_avenida_patient_confirmation():
    db = next(get_db())
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None

    phone = "5493439998877"
    # Find appointment
    apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_phone == phone
    ).first()
    assert apt is not None

    # Simulate patient confirming via button payload or text
    handled, reply = await tenant_dispatcher.process_tenant_message(
        db=db,
        tenant=tenant,
        phone=phone,
        message="SÍ, CONFIRMO",
        interactive_button_id=f"confirm_apt_{apt.id}"
    )

    assert handled is True
    db.refresh(apt)
    assert apt.status == "confirmado"

@pytest.mark.asyncio
async def test_consultorio_avenida_patient_cancellation_and_reschedule():
    db = next(get_db())
    tenant = db.query(Tenant).filter(Tenant.slug == "consultorio_avenida").first()
    assert tenant is not None

    phone = "5493439998877"
    apt = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.patient_phone == phone
    ).first()
    assert apt is not None

    # Simulate patient clicking "NO, REPROGRAMAR" or "No podré asistir"
    handled, reply = await tenant_dispatcher.process_tenant_message(
        db=db,
        tenant=tenant,
        phone=phone,
        message="No podré asistir",
        interactive_button_id=f"cancel_apt_{apt.id}"
    )

    assert handled is True
    db.refresh(apt)
    assert apt.status == "cancelado"

    # Waitlist candidate should have been offered the gap
    from app.models.tenant import WaitlistEntry
    wl = db.query(WaitlistEntry).filter(
        WaitlistEntry.tenant_id == tenant.id,
        WaitlistEntry.offered_appointment_id == apt.id
    ).first()
    assert wl is not None
    assert wl.status == "notificado_oferta"
