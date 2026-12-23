"""Cenario completo de uso do HoraCerta para os testes de QA.

Usa o seed oficial de demonstracao (prestador com cliente, horas, pedido, servicos,
proposta de evento e catalogo) e completa com o que o seed nao cria: relatorio de
horas com link de conferencia, relatorio de producao, aviso interno, local com QR e
um administrador interno. Os testes de rotas e as jornadas por persona usam isto.
"""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

PASSWORD = "Teste@12345"
MEI_EMAIL = "qa.prestador@horacerta.test"
COMPANY_EMAIL = "demo.cliente@horacerta.test"


def build_world():
    from accounts.models import User
    from companies.models import CompanyAuthorizedLocation, Employee
    from production.models import ProductionEntry, ProductionSheet, ShipmentItem, ShipmentNote, ShipmentRecipient
    from services.models import ServiceItemCatalog, ServiceItemExpense, ServiceJob, ServiceRequest
    from timeclock.models import Contract, InternalNotification, Punch, PunchCorrectionRequest, ServiceReport

    with override_settings(DEBUG=True):
        call_command("seed_local_demo_scenarios", "--email", MEI_EMAIL, "--password", PASSWORD, stdout=StringIO())

    mei = User.objects.get(email=MEI_EMAIL)
    company_user = User.objects.get(email=COMPANY_EMAIL)
    employee = Employee.objects.filter(user=mei).first()
    contract = Contract.objects.filter(employee__user=mei, is_active=True).first()
    company = contract.company

    today = timezone.localdate()
    report = ServiceReport(
        company=company, employee=employee, contract=contract, title="Relatório QA",
        date_from=today - timedelta(days=14), date_to=today,
    )
    from accounts.views._shared import _build_service_report_payload

    report.summary_payload = _build_service_report_payload(contract, report.date_from, report.date_to)
    report.ensure_conference_link()
    report.save()

    sheet = ProductionSheet.objects.create(owner=mei, equipment="Chenlong QA", company_name=company.name,
                                           operator_name="Prestador QA", supervisor_name="Carlos",
                                           supervisor_whatsapp="11988887777")
    entry = ProductionEntry.objects.create(sheet=sheet, item_code="0011-024", destination="IMPLEMENTO",
                                           manual_minutes=90)
    # Nota de envio ja enviada (travada), para a varredura abrir detalhe, PDF, Excel e o link publico.
    shipment = ShipmentNote.objects.create(owner=mei, destination_company="Ensimec QA")
    ShipmentItem.objects.create(note=shipment, production_order="OP-1", drawing_number="DES-1", quantity=3)
    for role, name in ((ShipmentRecipient.Role.ENCARREGADO, "Carlos"), (ShipmentRecipient.Role.SUPERVISOR, "Ana")):
        ShipmentRecipient.objects.create(note=shipment, role=role, name=name, whatsapp="11988887777")
    shipment.send()

    mei_notice = InternalNotification.objects.create(
        recipient_user=mei, audience=InternalNotification.Audience.MEI,
        notification_type=InternalNotification.NotificationType.ADMIN_NOTE_ADDED,
        title="Aviso QA", message="Mensagem de teste.",
    )
    company_notice = InternalNotification.objects.create(
        recipient_company=company, audience=InternalNotification.Audience.COMPANY,
        notification_type=InternalNotification.NotificationType.ADMIN_NOTE_ADDED,
        title="Aviso empresa QA", message="Mensagem de teste.",
    )
    location = CompanyAuthorizedLocation.objects.create(
        company=company, name="Obra QA", qr_token="qa-token-local-1",
    )
    staff = User.objects.create_superuser(username="qa.admin@horacerta.test", email="qa.admin@horacerta.test",
                                          password=PASSWORD)
    punch = Punch.objects.filter(contract=contract).first()
    correction = None
    if punch is not None:
        correction = PunchCorrectionRequest.objects.filter(contract=contract).first()

    # Importacao de horarios em conferencia (rascunho): cobre as telas de "Importar horarios".
    from timeclock.models import HourImport

    hour_import = HourImport.objects.create(
        owner=mei, contract=contract, source=HourImport.Source.TEXT, raw_text="01/12 08:00 12:00",
        rows=[{"line": 1, "source": "01/12 08:00 12:00", "date": "", "times": ["08:00", "12:00"],
               "note": "", "problems": ["Data não reconhecida."], "warnings": []}],
    )

    return {
        "hour_import": hour_import,
        "mei": mei,
        "company_user": company_user,
        "staff": staff,
        "employee": employee,
        "contract": contract,
        "company": company,
        "report": report,
        "sheet": sheet,
        "entry": entry,
        "shipment": shipment,
        "mei_notice": mei_notice,
        "company_notice": company_notice,
        "location": location,
        "punch": punch,
        "correction": correction,
        "job": ServiceJob.objects.filter(professional=mei).order_by("created_at").first(),
        "service_request": ServiceRequest.objects.filter(professional=mei).first(),
        "catalog_item": ServiceItemCatalog.objects.filter(professional=mei).first(),
        "job_item": ServiceItemExpense.objects.filter(service_job__professional=mei).first(),
    }
