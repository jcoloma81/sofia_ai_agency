#!/usr/bin/env python3
"""
Script de disparo oficial: Demostración Consultorio Avenida (Dra. Gabriela Pesutto - PAMI)
Permite enviar con un solo comando el recordatorio interactivo oficial de Sofía
al responsable del sindicato o directivo para la prueba en vivo.

Uso:
  venv/bin/python scripts/disparar_demo_consultorio.py --phone 549343XXXXXXX --name Carlos
"""

import sys
import os
import asyncio
import argparse

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import get_db
from app.services.tenant_service import tenant_service

async def main():
    parser = argparse.ArgumentParser(description="Disparar demo interactiva de Consultorio Avenida")
    parser.add_argument("--phone", required=True, help="Número de WhatsApp del destinatario (ej: 549343XXXXXXX)")
    parser.add_argument("--name", default="Director", help="Nombre del destinatario (ej: Carlos)")
    parser.add_argument("--doctor", default="Dra. Gabriela Pesutto", help="Nombre del profesional")
    parser.add_argument("--specialty", default="Médica Clínica (PAMI)", help="Especialidad")
    parser.add_argument("--clinic", default="Consultorio Avenida", help="Nombre del consultorio")
    parser.add_argument("--hour", default="10:30", help="Horario del turno de prueba (ej: 10:30)")

    args = parser.parse_args()

    db = next(get_db())

    print(f"\n🚀 Iniciando configuración de demo para {args.name} (+{args.phone})...")
    res = await tenant_service.setup_consultorio_avenida_demo(
        db=db,
        target_phone=args.phone,
        contact_name=args.name,
        doctor_name=args.doctor,
        specialty=args.specialty,
        clinic_name=args.clinic,
        appointment_hour=args.hour
    )

    print("\n" + "="*60)
    print("✅ DEMOSTRACIÓN CONFIGURADA Y DISPARADA")
    print("="*60)
    print(f"🏥 Consultorio:   {res.get('clinic')}")
    print(f"👩‍⚕️ Profesional:   {res.get('doctor')}")
    print(f"👤 Destinatario:  {res.get('patient_name')} (+{res.get('patient_phone')})")
    print(f"🗓 Turno fecha:   {res.get('date_display')}")
    print(f"📲 Envío Meta:    {'ENVIADO CON ÉXITO' if res.get('sent') else 'SIMULADO / EN COLA'}")
    print("="*60)
    print("\n💡 Cuando el destinatario presione un botón o responda por WhatsApp,")
    print("   Sofía le responderá como la recepcionista médica oficial y")
    print("   notificará en tiempo real al teléfono del dueño/Javier.\n")

if __name__ == "__main__":
    asyncio.run(main())
