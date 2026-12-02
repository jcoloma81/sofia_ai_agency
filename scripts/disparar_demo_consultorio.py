#!/usr/bin/env python3
"""
Script de disparo y gestión Multi-Consultorio: Sofía AI
Permite lanzar demos aisladas para cualquier consultorio/clínica, listar demos activas
y cerrar demos terminadas para evitar avisos innecesarios.

Ejemplos de uso:
  # Disparar demo Consultorio Avenida (Maxi / Dra. Pesutto)
  venv/bin/python scripts/disparar_demo_consultorio.py --phone 549343XXXXXXX --name Maxi

  # Disparar demo aislada para otro consultorio
  venv/bin/python scripts/disparar_demo_consultorio.py --phone 549343XXXXXXX --name Carlos \
      --clinic "Clínica San Martín" --doctor "Dr. Juan Pérez" --specialty "Odontología" \
      --obras-sociales "Iosper,OSDE,Swiss Medical,Particular"

  # Listar todos los consultorios/demos
  venv/bin/python scripts/disparar_demo_consultorio.py --listar

  # Cerrar y silenciar una demo terminada
  venv/bin/python scripts/disparar_demo_consultorio.py --cerrar clinica_san_martin

  # Reactivar una demo cerrada
  venv/bin/python scripts/disparar_demo_consultorio.py --activar clinica_san_martin
"""

import sys
import os
import asyncio
import argparse

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import get_db
from app.services.tenant_service import tenant_service


async def main():
    parser = argparse.ArgumentParser(description="Gestor y disparador de demos Multi-Consultorio (Sofía AI)")
    parser.add_argument("--phone", help="Número de WhatsApp del destinatario (ej: 549343XXXXXXX)")
    parser.add_argument("--name", default="Maxi", help="Nombre del destinatario (ej: Maxi)")
    parser.add_argument("--clinic", default="Consultorio Avenida", help="Nombre del consultorio o clínica")
    parser.add_argument("--doctor", default="Dra. Gabriela Pesutto", help="Nombre del profesional")
    parser.add_argument("--specialty", default="Médica Clínica (PAMI)", help="Especialidad")
    parser.add_argument("--hour", default="10:30", help="Horario del turno de prueba (ej: 10:30)")
    parser.add_argument("--slug", default=None, help="Slug explícito (si se omite, se genera desde --clinic)")
    parser.add_argument("--obras-sociales", default=None, help="Lista separada por comas (ej: 'PAMI,Iosper,OSDE')")
    parser.add_argument("--owner-phone", default=None, help="Teléfono de secretaría (por defecto tu número de agencia)")
    parser.add_argument("--sin-espera", action="store_true", help="No cargar candidato ficticio en lista de espera")
    parser.add_argument("--listar", action="store_true", help="Listar todos los consultorios y demos registrados")
    parser.add_argument("--cerrar", metavar="SLUG", help="Desactivar y limpiar una demo terminada")
    parser.add_argument("--activar", metavar="SLUG", help="Reactivar un consultorio o demo")

    args = parser.parse_args()
    db = next(get_db())

    if args.listar:
        print("\n" + tenant_service.list_clinic_demos(db) + "\n")
        return

    if args.cerrar:
        res = tenant_service.close_clinic_demo(db, args.cerrar)
        print("\n" + res["message"] + "\n")
        return

    if args.activar:
        res = tenant_service.activate_clinic_demo(db, args.activar)
        print("\n" + res["message"] + "\n")
        return

    if not args.phone:
        parser.error("Debés indicar --phone para disparar una demo, o usar --listar / --cerrar / --activar.")

    os_list = [x.strip() for x in args.obras_sociales.split(",") if x.strip()] if args.obras_sociales else None

    print(f"\n🚀 Iniciando demo aislada para {args.clinic} → {args.name} (+{args.phone})...")
    res = await tenant_service.setup_clinic_demo(
        db=db,
        target_phone=args.phone,
        contact_name=args.name,
        clinic_name=args.clinic,
        doctor_name=args.doctor,
        specialty=args.specialty,
        appointment_hour=args.hour,
        slug=args.slug,
        obras_sociales=os_list,
        owner_phone=args.owner_phone,
        include_waitlist=not args.sin_espera,
    )

    print("\n" + "=" * 60)
    print("✅ DEMOSTRACIÓN MULTI-CONSULTORIO CONFIGURADA Y DISPARADA")
    print("=" * 60)
    print(f"🏥 Consultorio:   {res.get('clinic')} (slug: {res.get('tenant_slug')})")
    print(f"🔗 Deep Link:     {res.get('deep_link_keyword')}")
    print(f"👩‍⚕️ Profesional:   {res.get('doctor')} ({res.get('specialty')})")
    print(f"👤 Destinatario:  {res.get('patient_name')} (+{res.get('patient_phone')})")
    print(f"🗓 Turno fecha:   {res.get('date_display')}")
    print(f"📲 Envío Meta:    {'ENVIADO CON ÉXITO' if res.get('sent') else 'SIMULADO / EN COLA'}")
    print("=" * 60)
    print(f"\n💡 Cuando termine esta demo, apagala con:")
    print(f"   #demo cerrar {res.get('tenant_slug')}  (por WhatsApp)")
    print(f"   o: venv/bin/python scripts/disparar_demo_consultorio.py --cerrar {res.get('tenant_slug')}\n")


if __name__ == "__main__":
    asyncio.run(main())
