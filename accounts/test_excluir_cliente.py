"""2026-12-23: o prestador consegue excluir clientes (criados por engano, de teste ou que nao atende mais)."""

from datetime import date
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from companies.models import Company, Employee
from services.models import ServiceCategory, ServiceJob, ServiceRequest, ServiceWorkLog
from timeclock.models import Contract, HourImport, Punch, ServiceReport
from writtenreports.models import WrittenReport

BASE = dict(ALLOWED_HOSTS=["testserver", "localhost"], SECURE_SSL_REDIRECT=False)


def make_client(user, name):
    company = Company.objects.create(owner=user, name=name)
    employee = Employee.objects.create(user=user, company=company, full_name="Rita", is_active=True)
    return Contract.objects.create(company=company, employee=employee, hourly_rate=Decimal("60"),
                                   start_date=date(2026, 1, 1), is_active=True)


def fill_with_records(contract):
    user = contract.employee.user
    Punch.objects.create(contract=contract)
    cancelled = Punch.objects.create(contract=contract)
    Punch.all_objects.filter(pk=cancelled.pk).update(is_cancelled=True)
    job = ServiceJob.objects.create(
        professional=user, contract=contract, client=contract.company,
        category=ServiceCategory.objects.get(slug="eletrica"), title="Quadro",
        status=ServiceJob.Status.PLANNED, start_date=timezone.localdate(),
        billing_mode=ServiceJob.BillingMode.HOURLY, hourly_rate_snapshot=Decimal("60"))
    from datetime import time
    ServiceWorkLog.objects.create(service_job=job, work_date=timezone.localdate(), start_time=time(8, 0))
    ServiceRequest.objects.create(professional=user, contract=contract, client=contract.company, title="Pedido",
                                  client_name=contract.company.name, category=job.category)
    today = timezone.localdate()
    ServiceReport.objects.create(company=contract.company, employee=contract.employee, contract=contract,
                                 report_date=today, date_from=today, date_to=today, title="Horas")
    HourImport.objects.create(owner=user, contract=contract, source="TEXT")
    return WrittenReport.objects.create(owner=user, title="Relatório escrito", contract=contract,
                                        client_name=contract.company.name, service_name="Quadro")


@override_settings(**BASE)
class ExcluirClienteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="exc@horacerta.test", email="exc@horacerta.test",
                                             password="Teste@12345", role=User.Role.FUNCIONARIO)
        self.client.force_login(self.user)

    def url(self, contract):
        return reverse("mei_client_delete", args=[contract.id])

    def test_edit_page_has_delete_button(self):
        contract = make_client(self.user, "Teste A")
        html = self.client.get(reverse("mei_client_edit", args=[contract.id])).content.decode()
        self.assertIn(self.url(contract), html)
        self.assertIn("Excluir cliente", html)

    def test_client_without_records_deletes_with_simple_confirmation(self):
        contract = make_client(self.user, "Cadastro por engano")
        page = self.client.get(self.url(contract)).content.decode()
        self.assertNotIn("confirm_name", page)

        response = self.client.post(self.url(contract))

        self.assertRedirects(response, reverse("mei_contract"), fetch_redirect_response=False)
        self.assertFalse(Contract.objects.filter(pk=contract.pk).exists())
        self.assertFalse(Company.objects.filter(name="Cadastro por engano").exists())
        self.assertFalse(Employee.objects.filter(company_id=contract.company_id).exists())

    def test_client_with_records_needs_the_name_and_then_deletes_everything(self):
        contract = make_client(self.user, "Padaria Sol")
        written = fill_with_records(contract)
        page = self.client.get(self.url(contract)).content.decode()
        self.assertIn("2 horários registrados", page)
        self.assertIn("confirm_name", page)

        wrong = self.client.post(self.url(contract), {"confirm_name": "Padaria"})
        self.assertEqual(wrong.status_code, 200)
        self.assertTrue(Contract.objects.filter(pk=contract.pk).exists())

        self.client.post(self.url(contract), {"confirm_name": "  padaria   SOL "})

        self.assertFalse(Contract.objects.filter(pk=contract.pk).exists())
        self.assertFalse(Punch.all_objects.filter(contract_id=contract.pk).exists())
        self.assertFalse(ServiceJob.objects.filter(contract_id=contract.pk).exists())
        self.assertFalse(ServiceReport.objects.filter(contract_id=contract.pk).exists())
        self.assertFalse(Company.objects.filter(pk=contract.company_id).exists())
        written.refresh_from_db()  # relatorio escrito continua, sem o vinculo
        self.assertIsNone(written.contract_id)
        self.assertEqual(written.client_name, "Padaria Sol")

    def test_other_clients_and_other_accounts_are_untouched(self):
        keep = make_client(self.user, "Fica")
        fill_with_records(keep)
        other_user = User.objects.create_user(username="outro@horacerta.test", email="outro@horacerta.test",
                                              password="Teste@12345", role=User.Role.FUNCIONARIO)
        others = make_client(other_user, "Cliente do outro")
        gone = make_client(self.user, "Sai")

        self.client.post(self.url(gone))

        self.assertTrue(Contract.objects.filter(pk=keep.pk).exists())
        self.assertEqual(Punch.all_objects.filter(contract=keep).count(), 2)
        self.assertTrue(Contract.objects.filter(pk=others.pk).exists())

    def test_cannot_delete_another_accounts_client(self):
        other_user = User.objects.create_user(username="dono@horacerta.test", email="dono@horacerta.test",
                                              password="Teste@12345", role=User.Role.FUNCIONARIO)
        others = make_client(other_user, "Alheio")
        self.assertEqual(self.client.get(self.url(others)).status_code, 404)
        self.assertEqual(self.client.post(self.url(others)).status_code, 404)
        self.assertTrue(Contract.objects.filter(pk=others.pk).exists())

    def test_company_shared_with_another_person_is_kept(self):
        contract = make_client(self.user, "Compartilhada")
        other_user = User.objects.create_user(username="socio@horacerta.test", email="socio@horacerta.test",
                                              password="Teste@12345", role=User.Role.FUNCIONARIO)
        other_employee = Employee.objects.create(user=other_user, company=contract.company, full_name="Sócio")
        Contract.objects.create(company=contract.company, employee=other_employee, start_date=date(2026, 1, 1))

        self.client.post(self.url(contract))

        self.assertFalse(Contract.objects.filter(pk=contract.pk).exists())
        self.assertTrue(Company.objects.filter(pk=contract.company_id).exists())

    def test_get_does_not_delete(self):
        contract = make_client(self.user, "Só olhando")
        self.client.get(self.url(contract))
        self.assertTrue(Contract.objects.filter(pk=contract.pk).exists())
