import pytest
from datetime import datetime, timezone, timedelta
from fastapi.testclient import TestClient

from main import app
from app.models.tenant import Tenant, Appointment, WaitlistEntry
from app.services.appointment_service import appointment_service

client = TestClient(app)

@pytest.fixture
def doctor_report_tenant(db):
    """Creates a sample clinic with today's and tomorrow's appointments."""
    t = db.query(Tenant).filter(Tenant.slug == "clinica_report_demo").first()
    if not t:
        t = Tenant(
            slug="clinica_report_demo",
            name="Consultorios San Martín",
            business_type="salud",
            owner_phone="5493434556677",
            owner_name="Dr. Federico Rossi",
            active=True
        )
        db.add(t)
        db.commit()
        db.refresh(t)

    # Clean old appointments for this tenant
    db.query(Appointment).filter(Appointment.tenant_id == t.id).delete()
    db.commit()

    now_utc = datetime.now(timezone.utc)
    # Today appointment (confirmed)
    apt1 = Appointment(
        tenant_id=t.id,
        patient_name="Ana Benítez",
        patient_phone="5493434111111",
        doctor_or_service="Dr. Rossi",
        appointment_date=now_utc,
        status="confirmado",
        notes="Control anual"
    )
    # Today appointment (gap rescued)
    apt2 = Appointment(
        tenant_id=t.id,
        patient_name="Carlos Méndez",
        patient_phone="5493434222222",
        doctor_or_service="Dr. Rossi",
        appointment_date=now_utc,
        status="rellenado_con_exito",
        notes="Rescatado de lista de espera"
    )
    # Tomorrow appointment
    apt3 = Appointment(
        tenant_id=t.id,
        patient_name="Valeria Fontana",
        patient_phone="5493434333333",
        doctor_or_service="Dr. Rossi",
        appointment_date=now_utc + timedelta(days=1),
        status="agendado",
        notes="Primera consulta"
    )
    db.add_all([apt1, apt2, apt3])

    # Waitlist candidate
    wl = WaitlistEntry(
        tenant_id=t.id,
        patient_name="Lucas Pereyra",
        patient_phone="5493434444444",
        doctor_or_service="Dr. Rossi",
        status="activa"
    )
    db.add(wl)
    db.commit()

    return t

@pytest.mark.asyncio
async def test_send_doctor_daily_closing_report(db, doctor_report_tenant):
    """Verifies that the daily closing report calculates metrics and dispatches WhatsApp alert without duplicating Dr./a."""
    from unittest.mock import AsyncMock, patch
    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
        ok = await appointment_service.send_doctor_daily_closing_report(db, doctor_report_tenant.id)
        assert ok is True
        mock_wa.assert_called_once()
        sent_text = mock_wa.call_args.kwargs.get("text", "")
        assert "Dr. Federico Rossi" in sent_text
        assert "Dr./a Dr." not in sent_text

@pytest.mark.asyncio
async def test_skip_empty_doctor_daily_closing_report(db):
    """Verifies that clinics with 0 appointments today and 0 tomorrow do NOT receive noisy closing reports."""
    from unittest.mock import AsyncMock, patch
    empty_t = db.query(Tenant).filter(Tenant.slug == "clinica_empty_report_test").first()
    if not empty_t:
        empty_t = Tenant(
            slug="clinica_empty_report_test",
            name="Clínica Vacía Test",
            business_type="salud",
            owner_phone="5493434556699",
            owner_name="Dra. Laura Demo",
            active=True
        )
        db.add(empty_t)
        db.commit()
        db.refresh(empty_t)
    db.query(Appointment).filter(Appointment.tenant_id == empty_t.id).delete()
    db.commit()

    with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
        ok = await appointment_service.send_doctor_daily_closing_report(db, empty_t.id)
        assert ok is False
        mock_wa.assert_not_called()

def test_cron_endpoint_daily_doctor_report(doctor_report_tenant):
    """Verifies POST /api/tenants/cron/run-daily-doctor-report triggers successfully."""
    response = client.post(f"/api/tenants/cron/run-daily-doctor-report?tenant_id={doctor_report_tenant.id}")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["results"]["tenants_processed"] == 1
    assert data["results"]["reports_sent"] == 1


@pytest.mark.asyncio
async def test_closing_report_excludes_cancelled_from_active_count_and_skips_cancelled_only(db):
    """Cancelled tomorrow appointments must NOT show as 'Turnos programados: 1 (0 confirmados · 0 sin confirmar)'."""
    from unittest.mock import AsyncMock, patch

    slug = "clinica_cancelled_closing_test"
    t = db.query(Tenant).filter(Tenant.slug == slug).first()
    if t:
        db.delete(t)
        db.commit()

    t = Tenant(
        slug=slug,
        name="Clínica Cierre Exacto",
        business_type="salud",
        owner_phone="5493434556688",
        owner_name="Dra. Gabriela Pesutto",
        active=True
    )
    db.add(t)
    db.commit()
    db.refresh(t)

    try:
        now_utc = datetime.now(timezone.utc)
        local_now = now_utc - timedelta(hours=3)
        tomorrow_noon_utc = (local_now + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(hours=3)

        # Case A: ONLY a cancelled appointment for tomorrow -> skip empty closing report
        apt_cancel = Appointment(
            tenant_id=t.id,
            patient_name="Jorge Cáceres",
            patient_phone="5493435001122",
            doctor_or_service="Dra. Gabriela Pesutto",
            appointment_date=tomorrow_noon_utc,
            status="cancelado",
        )
        db.add(apt_cancel)
        db.commit()

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
            ok = await appointment_service.send_doctor_daily_closing_report(db, t.id)
            assert ok is False
            mock_wa.assert_not_called()

        # Case B: 1 confirmed + 1 cancelled for tomorrow -> shows 1 active (1 confirmed · 0 pending) + 1 cancelled
        apt_ok = Appointment(
            tenant_id=t.id,
            patient_name="María Pérez",
            patient_phone="5493435001133",
            doctor_or_service="Dra. Gabriela Pesutto",
            appointment_date=tomorrow_noon_utc + timedelta(hours=1),
            status="confirmado",
        )
        db.add(apt_ok)
        db.commit()

        with patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
            ok = await appointment_service.send_doctor_daily_closing_report(db, t.id)
            assert ok is True
            sent_text = mock_wa.call_args.kwargs.get("text", "")
            assert "Turnos programados: *1* (*1* confirmados · *0* sin confirmar)" in sent_text
            assert "Cancelaciones / espacios libres: *1*" in sent_text
    finally:
        db.delete(t)
        db.commit()


@pytest.mark.asyncio
async def test_waitlist_timeout_sweeper_skips_night_hours(db):
    """At 21:00 ART (00:00 UTC), waitlist timeout sweeper must NOT disturb doctors or patients."""
    from unittest.mock import AsyncMock, patch

    slug = "clinica_night_sweeper_test"
    t = db.query(Tenant).filter(Tenant.slug == slug).first()
    if t:
        db.delete(t)
        db.commit()

    t = Tenant(
        slug=slug,
        name="Clínica Silencio Nocturno",
        business_type="salud",
        owner_phone="5493434556670",
        owner_name="Dra. Paz",
        active=True,
        is_paused=False,
    )
    db.add(t)
    db.commit()
    db.refresh(t)

    try:
        # Simulate 21:00 ART (= 00:00 UTC next day)
        fake_now_utc = datetime(2026, 12, 4, 0, 0, 0, tzinfo=timezone.utc)
        apt = Appointment(
            tenant_id=t.id,
            patient_name="Paciente Libre",
            patient_phone="5493435002211",
            doctor_or_service="Dra. Paz",
            appointment_date=fake_now_utc + timedelta(hours=14),
            status="cancelado",
        )
        db.add(apt)
        db.commit()
        db.refresh(apt)

        wl = WaitlistEntry(
            tenant_id=t.id,
            patient_name="Laura Espera",
            patient_phone="5493435002222",
            doctor_or_service="Dra. Paz",
            status="notificado_oferta",
            offered_appointment_id=apt.id,
            expires_at=fake_now_utc - timedelta(minutes=10),
        )
        db.add(wl)
        db.commit()
        db.refresh(wl)

        with patch("app.services.appointment_service.utc_now", return_value=fake_now_utc), \
             patch("app.services.appointment_service.AppointmentService.offer_slot_to_next_candidate", new_callable=AsyncMock) as mock_offer, \
             patch("app.services.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_wa:
            res = await appointment_service.scan_and_send_appointment_reminders(db)
            assert res["timeouts_processed"] == 0
            mock_offer.assert_not_called()
            mock_wa.assert_not_called()
            db.refresh(wl)
            assert wl.status == "notificado_oferta"
    finally:
        db.delete(t)
        db.commit()

