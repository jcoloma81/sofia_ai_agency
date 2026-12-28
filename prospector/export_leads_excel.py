"""
Exportador oficial de base de datos de prospección a Excel (.xlsx y .csv)
Mantiene un registro ordenado y actualizado de todos los comercios para seguimiento y control.
"""
import os
import sys
import csv
from datetime import datetime
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import SessionLocal
from app.models.prospect import Prospect

STATUS_TRANSLATIONS = {
    "pending": "Pendiente de Envío",
    "email_contacted": "Email Enviado (Elegible WA)",
    "whatsapp_contacted": "WhatsApp Enviado",
    "contacted": "Mensaje Enviado",
    "demo_requested": "Pide Demo / Link",
    "meeting_scheduled": "Pide Hablar con Javier",
    "closed_won": "Venta Cerrada (Cliente)",
    "closed_lost": "No Interesado",
    "baja": "Dado de Baja"
}

STATUS_COLORS = {
    "pending": "F1F5F9",             # Gris claro
    "email_contacted": "E0F2FE",     # Celeste suave
    "whatsapp_contacted": "DBEAFE",  # Azul suave
    "contacted": "DBEAFE",           # Azul suave
    "demo_requested": "FEF08A",       # Amarillo suave
    "meeting_scheduled": "FDE047",    # Amarillo fuerte / Alerta
    "closed_won": "BBF7D0",          # Verde suave
    "closed_lost": "FEE2E2",         # Rojo suave
    "baja": "E2E8F0"                 # Gris oscuro
}

def export_leads_to_excel(output_path: str = None, campaign: str = "actualizador_pro") -> str:
    """Exports prospects for the specified campaign to a clean, styled Excel sheet."""
    is_clinicas = (campaign == "sofia_clinicas")
    if not output_path:
        output_path = "control_prospeccion_clinicas.xlsx" if is_clinicas else "control_prospeccion_actualizador.xlsx"

    db = SessionLocal()
    try:
        leads = db.query(Prospect).filter(
            Prospect.campaign == campaign
        ).order_by(Prospect.id.asc()).all()

        wb = Workbook()
        ws = wb.active
        ws.title = "Centros Médicos Sofía AI" if is_clinicas else "Comercios Actualizador PRO"

        # Headers
        if is_clinicas:
            headers = [
                "ID", "Fecha Carga",
                "Centro Médico / Consultorio",
                "Especialidad / Contacto",
                "Prioridad / Señal Digital",
                "Ciudad", "Teléfono WhatsApp", "Email", "Estado Actual",
                "Última Actualización", "Notas / Seguimiento Manual"
            ]
        else:
            headers = [
                "ID", "Fecha Carga",
                "Comercio / Razón Social",
                "Contacto",
                "Ciudad", "Teléfono WhatsApp", "Email", "Estado Actual",
                "Última Actualización", "Notas / Seguimiento Manual"
            ]
        ws.append(headers)

        # Style header row
        header_fill = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        thin_border = Border(
            left=Side(style='thin', color='CBD5E1'),
            right=Side(style='thin', color='CBD5E1'),
            top=Side(style='thin', color='CBD5E1'),
            bottom=Side(style='thin', color='CBD5E1')
        )

        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        ws.row_dimensions[1].height = 28

        def _extract_digital_signal(notes_text: str) -> str:
            if not notes_text:
                return "-"
            parts = [p.strip() for p in notes_text.split("|")]
            prio = next((p.replace("Prioridad:", "").strip() for p in parts if p.startswith("Prioridad:")), "")
            tools = next((p.replace("Herramientas:", "").strip() for p in parts if p.startswith("Herramientas:")), "")
            if prio and tools:
                return f"{prio} · {tools}"
            return prio or tools or "-"

        # Data rows
        for row_idx, lead in enumerate(leads, start=2):
            created_str = lead.created_at.strftime("%d/%m/%Y") if lead.created_at else "-"
            updated_str = lead.updated_at.strftime("%d/%m/%Y %H:%M") if lead.updated_at else "-"
            status_text = STATUS_TRANSLATIONS.get(lead.status, lead.status or "Pendiente")
            status_color = STATUS_COLORS.get(lead.status, "FFFFFF")

            contact_or_type = (
                lead.business_type or lead.contact_name or "Dirección / Recepción"
                if is_clinicas
                else (lead.contact_name or "Titular / Encargado")
            )

            if is_clinicas:
                row_data = [
                    lead.id,
                    created_str,
                    lead.name or "S/D",
                    contact_or_type,
                    _extract_digital_signal(lead.notes),
                    lead.city or "S/D",
                    lead.phone or "-",
                    lead.email or "-",
                    status_text,
                    updated_str,
                    ""
                ]
                status_col = 9
                center_cols = [1, 2, 7, 9, 10]
            else:
                row_data = [
                    lead.id,
                    created_str,
                    lead.name or "S/D",
                    contact_or_type,
                    lead.city or "S/D",
                    lead.phone or "-",
                    lead.email or "-",
                    status_text,
                    updated_str,
                    "" # Espacio para notas manuales de Javier
                ]
                status_col = 8
                center_cols = [1, 2, 6, 8, 9]
            ws.append(row_data)

            # Style data row
            for col_idx in range(1, len(row_data) + 1):
                cell = ws.cell(row=row_idx, column=col_idx)
                cell.font = Font(name="Calibri", size=10)
                cell.border = thin_border
                cell.alignment = Alignment(vertical="center")

                # Center align specific columns
                if col_idx in center_cols:
                    cell.alignment = Alignment(horizontal="center", vertical="center")

                # Color badge for status
                if col_idx == status_col:
                    cell.fill = PatternFill(start_color=status_color, end_color=status_color, fill_type="solid")
                    cell.font = Font(name="Calibri", size=10, bold=True, color="1E293B")

            ws.row_dimensions[row_idx].height = 22

        # Auto-fit column widths
        for col in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in col)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 45)

        # Extra width for notes column
        ws.column_dimensions["K" if is_clinicas else "J"].width = 30

        wb.save(output_path)
        entity_label = "centros médicos" if is_clinicas else "comercios"
        print(f"✅ Excel generado exitosamente con {len(leads)} {entity_label} en: {output_path}")

        # Export CSV copy as well
        csv_path = output_path.replace(".xlsx", ".csv")
        with open(csv_path, mode="w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for lead in leads:
                created_str = lead.created_at.strftime("%d/%m/%Y") if lead.created_at else "-"
                updated_str = lead.updated_at.strftime("%d/%m/%Y %H:%M") if lead.updated_at else "-"
                status_text = STATUS_TRANSLATIONS.get(lead.status, lead.status or "Pendiente")
                contact_or_type = (
                    lead.business_type or lead.contact_name or "Dirección / Recepción"
                    if is_clinicas
                    else (lead.contact_name or "Titular / Encargado")
                )
                if is_clinicas:
                    writer.writerow([
                        lead.id,
                        created_str,
                        lead.name or "S/D",
                        contact_or_type,
                        _extract_digital_signal(lead.notes),
                        lead.city or "S/D",
                        lead.phone or "-",
                        lead.email or "-",
                        status_text,
                        updated_str,
                        ""
                    ])
                else:
                    writer.writerow([
                        lead.id,
                        created_str,
                        lead.name or "S/D",
                        contact_or_type,
                        lead.city or "S/D",
                        lead.phone or "-",
                        lead.email or "-",
                        status_text,
                        updated_str,
                        ""
                    ])
        print(f"✅ Copia CSV generada en: {csv_path}")

        return output_path
    finally:
        db.close()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Exporta prospectos de la DB a Excel/CSV")
    parser.add_argument("--campaign", type=str, default="actualizador_pro", choices=["actualizador_pro", "sofia_clinicas"])
    args = parser.parse_args()
    export_leads_to_excel(campaign=args.campaign)
