"""Importar horários de primeiro uso (dez/2026).

O prestador que começou a usar o HoraCerta no meio do mês traz o que tinha anotado (texto do bloco de
notas/WhatsApp, planilha modelo ou foto do papel lida por IA), confere numa prévia e salva. Depois de
salvo não se edita; a importação inteira pode ser desfeita em até 24 horas se nenhum relatório incluir
esses dias. Também entra pelo cadastro do cliente ("Já trabalha para este cliente?").
"""

import csv
import io
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from companies.models import Company, Employee
from timeclock import hour_import as hi
from timeclock.models import Contract, HourImport, Punch, ServiceReport

User = get_user_model()
BASE = dict(ALLOWED_HOSTS=["testserver", "localhost"], SECURE_SSL_REDIRECT=False, ANTHROPIC_API_KEY="")
FIXED_TODAY = date(2026, 12, 23)


def _row_by_date(rows, iso):
    return next(row for row in rows if row["date"] == iso)


class ParserDeTextoTests(SimpleTestCase):
    def parse(self, text, today=FIXED_TODAY):
        return hi.parse_text(text, today=today)

    def test_linha_basica(self):
        rows = self.parse("05/12 08:00 12:00 13:00 17:00")
        self.assertEqual(rows[0]["date"], "2026-12-05")
        self.assertEqual(rows[0]["times"], ["08:00", "12:00", "13:00", "17:00"])
        self.assertEqual(rows[0]["problems"], [])

    def test_variacoes_comuns(self):
        casos = {
            "5/12 08:00 12:00": ("2026-12-05", ["08:00", "12:00"]),
            "06/12/2026 8h 12h": ("2026-12-06", ["08:00", "12:00"]),
            "07/12/26 08h00 12h30": ("2026-12-07", ["08:00", "12:30"]),
            "08/12 8:00 às 12:00": ("2026-12-08", ["08:00", "12:00"]),
            "09/12 8 a 12": ("2026-12-09", ["08:00", "12:00"]),
            "10/12 08:00-12:00;13:00-17:00": ("2026-12-10", ["08:00", "12:00", "13:00", "17:00"]),
            "11/12 8h/12h, 13h/18h": ("2026-12-11", ["08:00", "12:00", "13:00", "18:00"]),
            "12.12 0800 1200": ("2026-12-12", ["08:00", "12:00"]),
            "seg 14/12 das 8h às 12h e das 13h às 17h": ("2026-12-14", ["08:00", "12:00", "13:00", "17:00"]),
            "15/12: 08h00 - 12h00": ("2026-12-15", ["08:00", "12:00"]),
            "2026-12-16 08:00 12:00": ("2026-12-16", ["08:00", "12:00"]),
            "17-12 7:30 11:45 entrada saída": ("2026-12-17", ["07:30", "11:45"]),
            "18/12 entrada 8:00 saída 12:00 volta 13:00 saída 17:00": ("2026-12-18", ["08:00", "12:00", "13:00", "17:00"]),
        }
        for texto, (esperado_dia, esperado_horas) in casos.items():
            with self.subTest(texto=texto):
                row = self.parse(texto)[0]
                self.assertEqual(row["problems"], [], texto)
                self.assertEqual(row["date"], esperado_dia)
                self.assertEqual(row["times"], esperado_horas)

    def test_observacao_no_fim_inclusive_com_numero(self):
        row = self.parse("05/12 08:00 12:00 reunião com 3 pessoas")[0]
        self.assertEqual(row["times"], ["08:00", "12:00"])
        self.assertEqual(row["note"], "reunião com 3 pessoas")

    def test_linhas_vazias_e_titulos_sao_ignorados(self):
        rows = self.parse("Dezembro\n\n  \nHorários do mês\n05/12 08:00 12:00\n\n06/12 09:00 10:00\n")
        self.assertEqual([r["date"] for r in rows], ["2026-12-05", "2026-12-06"])

    def test_um_a_seis_horarios(self):
        self.assertEqual(self.parse("05/12 08:00")[0]["times"], ["08:00"])
        self.assertEqual(
            self.parse("05/12 07:00 09:00 10:00 12:00 13:00 18:00")[0]["times"],
            ["07:00", "09:00", "10:00", "12:00", "13:00", "18:00"],
        )

    def test_horarios_fora_de_ordem_sao_ordenados_e_repetidos_contam_uma_vez(self):
        row = self.parse("05/12 13:00 08:00 12:00 08:00 17:00")[0]
        self.assertEqual(row["times"], ["08:00", "12:00", "13:00", "17:00"])
        self.assertTrue(row["warnings"])

    def test_horario_invalido_vira_problema(self):
        row = self.parse("05/12 25:00 12:00")[0]
        self.assertIn("Horário inválido: 25:00", row["problems"])
        row = self.parse("05/12 08:61")[0]
        self.assertTrue(row["problems"])

    def test_linha_sem_data(self):
        row = self.parse("08:00 12:00")[0]
        self.assertEqual(row["date"], "")
        self.assertTrue(row["problems"])

    def test_data_invalida(self):
        row = self.parse("31/02 08:00 12:00")[0]
        self.assertIn("Data inválida", row["problems"][0])

    def test_horario_com_barra_nao_vira_data(self):
        row = self.parse("13/12 10:30/11:30")[0]
        self.assertEqual(row["date"], "2026-12-13")
        self.assertEqual(row["times"], ["10:30", "11:30"])

    def test_ano_inferido_na_virada_do_ano(self):
        row = self.parse("28/12 08:00 12:00", today=date(2027, 1, 5))[0]
        self.assertEqual(row["date"], "2026-12-28")

    def test_mesmo_dia_em_duas_linhas_e_juntado(self):
        rows = self.parse("05/12 08:00 12:00\n05/12 13:00 17:00 tarde no cliente")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["times"], ["08:00", "12:00", "13:00", "17:00"])
        self.assertEqual(rows[0]["note"], "tarde no cliente")

    def test_texto_muito_grande_e_recusado(self):
        with self.assertRaises(hi.ImportInputError):
            self.parse("05/12 08:00 12:00\n" * 2000)

    def test_texto_sem_nada_aproveitavel(self):
        with self.assertRaises(hi.ImportInputError):
            self.parse("Dezembro\n\nsem números aqui")

    def test_observacao_nao_vira_formula(self):
        self.assertEqual(hi.clean_note("=HYPERLINK(\"http://x\")"), 'HYPERLINK("http://x")')
        self.assertEqual(hi.clean_note("@SOMA(1)\x07"), "SOMA(1)")
        self.assertEqual(len(hi.clean_note("a" * 500)), hi.MAX_NOTE_CHARS)


def _xlsx_upload(rows, name="horarios.xlsx"):
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return SimpleUploadedFile(name, out.getvalue(),
                              content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


class ParserDePlanilhaTests(SimpleTestCase):
    def test_xlsx_com_datas_e_horas_do_excel(self):
        upload = _xlsx_upload([
            ["Data", "Entrada 1", "Saída 1", "Entrada 2", "Saída 2", "Entrada 3", "Saída 3", "Observação"],
            [datetime(2026, 12, 1), time(8, 0), time(12, 0), None, None, None, None, "Exemplo: apague esta linha"],
            [datetime(2026, 12, 2), time(8, 0), time(12, 0), time(13, 0), time(17, 0), None, None, "Obra A"],
            ["03/12/2026", "08:00", "12:00", None, None, None, None, None],
            [date(2026, 12, 4), datetime(1899, 12, 30, 7, 30), 0.5, None, None, None, None, "=1+1"],
            [None, None, None, None, None, None, None, None],
        ])
        rows, _table = hi.parse_spreadsheet(upload, today=FIXED_TODAY)
        self.assertEqual([r["date"] for r in rows], ["2026-12-02", "2026-12-03", "2026-12-04"])
        self.assertEqual(_row_by_date(rows, "2026-12-02")["times"], ["08:00", "12:00", "13:00", "17:00"])
        self.assertEqual(_row_by_date(rows, "2026-12-02")["note"], "Obra A")
        self.assertEqual(_row_by_date(rows, "2026-12-04")["times"], ["07:30", "12:00"])
        # Fórmula não é executada nem copiada: o arquivo nunca foi calculado, então não há valor.
        self.assertEqual(_row_by_date(rows, "2026-12-04")["note"], "")

    def test_xlsx_sem_cabecalho(self):
        upload = _xlsx_upload([[datetime(2026, 12, 5), time(9, 0), time(11, 0), "visita"]])
        rows, _table = hi.parse_spreadsheet(upload, today=FIXED_TODAY)
        self.assertEqual(rows[0]["times"], ["09:00", "11:00"])
        self.assertEqual(rows[0]["note"], "visita")

    def test_csv_ponto_e_virgula_com_bom(self):
        content = "﻿Data;Entrada 1;Saída 1;Observação\n05/12/2026;08:00;12:00;manhã\n06/12;8h;11h;\n"
        upload = SimpleUploadedFile("h.csv", content.encode("utf-8"), content_type="text/csv")
        rows, _table = hi.parse_spreadsheet(upload, today=FIXED_TODAY)
        self.assertEqual(rows[0]["date"], "2026-12-05")
        self.assertEqual(rows[0]["note"], "manhã")
        self.assertEqual(rows[1]["times"], ["08:00", "11:00"])

    def test_csv_salvo_pelo_excel_com_segundos(self):
        content = "Data;Entrada 1;Saída 1\n2026-12-05 00:00:00;08:00:00;12:30:00\n"
        upload = SimpleUploadedFile("h.csv", content.encode("utf-8"), content_type="text/csv")
        rows, _table = hi.parse_spreadsheet(upload, today=FIXED_TODAY)
        self.assertEqual(rows[0]["date"], "2026-12-05")
        self.assertEqual(rows[0]["times"], ["08:00", "12:30"])
        self.assertEqual(rows[0]["problems"], [])

    def test_csv_virgula_em_cp1252(self):
        content = "Data,Entrada 1,Saída 1,Observação\n05/12/2026,08:00,12:00,reunião\n"
        upload = SimpleUploadedFile("h.csv", content.encode("cp1252"), content_type="text/csv")
        rows, _table = hi.parse_spreadsheet(upload, today=FIXED_TODAY)
        self.assertEqual(rows[0]["note"], "reunião")

    def test_formatos_e_tamanhos_recusados(self):
        with self.assertRaises(hi.ImportInputError):
            hi.parse_spreadsheet(SimpleUploadedFile("velha.xls", b"xx"), today=FIXED_TODAY)
        with self.assertRaises(hi.ImportInputError):
            hi.parse_spreadsheet(SimpleUploadedFile("a.pdf", b"%PDF"), today=FIXED_TODAY)
        with self.assertRaises(hi.ImportInputError):
            hi.parse_spreadsheet(SimpleUploadedFile("falsa.xlsx", b"nao sou zip"), today=FIXED_TODAY)
        grande = SimpleUploadedFile("g.csv", b"0" * (hi.MAX_SHEET_BYTES + 10))
        with self.assertRaises(hi.ImportInputError):
            hi.parse_spreadsheet(grande, today=FIXED_TODAY)

    def test_xlsx_que_descompacta_demais_e_recusado(self):
        upload = _xlsx_upload([["Data", "Entrada 1"], [datetime(2026, 12, 5), time(8, 0)]])
        with mock.patch.object(hi, "MAX_SHEET_UNZIPPED_BYTES", 100):
            with self.assertRaises(hi.ImportInputError):
                hi.parse_spreadsheet(upload, today=FIXED_TODAY)

    def test_limite_de_linhas(self):
        linhas = [["Data", "Entrada 1"]] + [[f"{(i % 28) + 1:02d}/11/2026", "08:00"] for i in range(hi.MAX_ROWS + 5)]
        with self.assertRaises(hi.ImportInputError):
            hi.parse_spreadsheet(_xlsx_upload(linhas), today=FIXED_TODAY)

    def test_planilha_modelo_abre_e_linha_de_exemplo_e_ignorada(self):
        data = hi.build_template_workbook()
        wb = load_workbook(io.BytesIO(data))
        self.assertEqual(wb.active["A1"].value, "Data")
        self.assertEqual(wb.active["H1"].value, "Observação")
        with self.assertRaises(hi.ImportInputError):  # só a linha de exemplo: nada para importar
            hi.parse_spreadsheet(SimpleUploadedFile("modelo.xlsx", data), today=FIXED_TODAY)


def _make_mei(email, *, start_date=None, rate="50.00", name=None):
    user = User.objects.create_user(username=email, email=email, password="Teste@12345", role=User.Role.FUNCIONARIO)
    company = Company.objects.create(owner=user, name=name or f"Cliente {email.split('@')[0]}", email=f"c-{email}")
    employee = Employee.objects.create(user=user, company=company, full_name="Prestador Teste", is_active=True)
    contract = Contract.objects.create(company=company, employee=employee, hourly_rate=Decimal(rate),
                                       start_date=start_date or timezone.localdate(), is_active=True)
    return user, contract


def _punch(contract, day, hhmm, **extra):
    hour, minute = map(int, hhmm.split(":"))
    ts = timezone.make_aware(datetime.combine(day, time(hour, minute)))
    return Punch.objects.create(contract=contract, timestamp=ts, **extra)


@override_settings(**BASE)
class RegrasDePeriodoTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user, self.contract = _make_mei("regras@example.com")

    def rows(self, *items):
        return [hi._make_row(i, "", day, [tuple(map(int, t.split(":"))) for t in times], "", [])
                for i, (day, times) in enumerate(items, 1)]

    def evaluate(self, *items):
        evaluated, summary = hi.evaluate_rows(self.contract, self.rows(*items))
        return evaluated, summary

    def test_cliente_novo_aceita_ate_ontem_e_62_dias(self):
        d = self.today
        evaluated, summary = self.evaluate(
            (d - timedelta(days=1), ["08:00", "12:00"]),
            (d - timedelta(days=62), ["08:00", "12:00"]),
            (d - timedelta(days=63), ["08:00", "12:00"]),
            (d, ["08:00", "12:00"]),
            (d + timedelta(days=1), ["08:00", "12:00"]),
        )
        self.assertEqual([r["status"] for r in evaluated], ["ok", "ok", "recusado", "recusado", "recusado"])
        self.assertIn("62 dias", evaluated[2]["reason"])
        self.assertIn("Registrar horário", evaluated[3]["reason"])
        self.assertIn("futuro", evaluated[4]["reason"])
        self.assertEqual(summary["accepted_days"], 2)
        self.assertEqual(summary["total_hhmm"], "08:00")

    def test_so_dias_antes_do_primeiro_registro_proprio(self):
        d = self.today
        _punch(self.contract, d - timedelta(days=5), "08:00")
        evaluated, _summary = self.evaluate(
            (d - timedelta(days=6), ["08:00", "12:00"]),
            (d - timedelta(days=5), ["13:00", "14:00"]),
            (d - timedelta(days=3), ["08:00", "12:00"]),
        )
        self.assertEqual([r["status"] for r in evaluated], ["ok", "recusado", "recusado"])
        self.assertIn("primeiro registro", evaluated[2]["reason"])

    def test_inicio_do_atendimento_escolhido_pela_pessoa_e_respeitado(self):
        Contract.objects.filter(id=self.contract.id).update(start_date=self.today - timedelta(days=10))
        self.contract.refresh_from_db()
        evaluated, _summary = self.evaluate(
            (self.today - timedelta(days=11), ["08:00", "12:00"]),
            (self.today - timedelta(days=10), ["08:00", "12:00"]),
        )
        self.assertEqual(evaluated[0]["status"], "recusado")
        self.assertIn("início do atendimento", evaluated[0]["reason"])
        self.assertEqual(evaluated[1]["status"], "ok")

    def test_dia_com_horario_e_dia_de_relatorio_sao_recusados(self):
        d = self.today
        Contract.objects.filter(id=self.contract.id).update(start_date=d - timedelta(days=40))
        self.contract.refresh_from_db()
        # Horario de outro cliente nao atrapalha; o deste cliente sim.
        _other_user, other = _make_mei("outro-regras@example.com")
        _punch(other, d - timedelta(days=8), "08:00")
        ServiceReport.objects.create(company=self.contract.company, employee=self.contract.employee,
                                     contract=self.contract, title="Relatório", status=ServiceReport.Status.SENT,
                                     date_from=d - timedelta(days=20), date_to=d - timedelta(days=15))
        imported = HourImport.objects.create(owner=self.user, contract=self.contract, source="TEXT",
                                             status=HourImport.Status.CONFIRMED)
        _punch(self.contract, d - timedelta(days=9), "08:00", hour_import=imported)
        evaluated, _summary = self.evaluate(
            (d - timedelta(days=8), ["08:00", "12:00"]),
            (d - timedelta(days=9), ["13:00", "17:00"]),
            (d - timedelta(days=16), ["08:00", "12:00"]),
        )
        self.assertEqual(evaluated[0]["status"], "ok")
        self.assertIn("já tem horários", evaluated[1]["reason"])
        self.assertIn("relatório", evaluated[2]["reason"])

    def test_relatorio_cancelado_nao_bloqueia(self):
        d = self.today
        ServiceReport.objects.create(company=self.contract.company, employee=self.contract.employee,
                                     contract=self.contract, title="R", status=ServiceReport.Status.CANCELED,
                                     date_from=d - timedelta(days=20), date_to=d - timedelta(days=15))
        evaluated, _summary = self.evaluate((d - timedelta(days=16), ["08:00", "12:00"]))
        self.assertEqual(evaluated[0]["status"], "ok")

    def test_numero_impar_e_incompleto_mas_aceito(self):
        evaluated, summary = self.evaluate((self.today - timedelta(days=2), ["08:00", "12:00", "13:00"]))
        self.assertEqual(evaluated[0]["status"], "incompleto")
        self.assertTrue(evaluated[0]["accepted"])
        self.assertEqual(summary["incomplete_days"], 1)

    def test_dia_repetido_na_lista_e_mais_de_12_horarios(self):
        d = self.today - timedelta(days=3)
        many = [f"{h:02d}:00" for h in range(6, 20)]
        evaluated, _summary = self.evaluate((d, ["08:00", "12:00"]), (d, ["13:00", "17:00"]),
                                            (d - timedelta(days=1), many))
        self.assertEqual(evaluated[0]["status"], "ok")
        self.assertIn("repetido", evaluated[1]["reason"])
        self.assertIn("12 horários", evaluated[2]["reason"])

    def test_virada_de_dia_no_fuso_local(self):
        """23:30 de um dia fica nesse dia (America/Sao_Paulo), mesmo sendo outro dia em UTC."""
        d = self.today - timedelta(days=4)
        evaluated, _summary = self.evaluate((d, ["22:00", "23:30"]))
        self.assertEqual(evaluated[0]["status"], "ok")
        imp = HourImport.objects.create(owner=self.user, contract=self.contract, source="TEXT",
                                        rows=hi.storable_rows(evaluated))
        hi.confirm_import(imp, hi.storable_rows(evaluated), user=self.user,
                          expected_signature=hi.preview_signature(evaluated))
        for punch in Punch.objects.filter(hour_import=imp):
            self.assertEqual(timezone.localtime(punch.timestamp).date(), d)
        # E o dia seguinte continua livre (nao foi "ocupado" pelo horario das 23:30).
        evaluated2, _s = self.evaluate((d + timedelta(days=1), ["08:00", "09:00"]))
        self.assertEqual(evaluated2[0]["status"], "ok")

    def test_link_de_importacao_so_enquanto_ha_dias_vazios(self):
        self.assertTrue(hi.has_import_opportunity(self.contract))
        _user, antigo = _make_mei("antigo@example.com", start_date=self.today - timedelta(days=200))
        _punch(antigo, self.today - timedelta(days=100), "08:00")
        self.assertFalse(hi.has_import_opportunity(antigo))


@override_settings(**BASE)
class FluxoDeImportacaoTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user, self.contract = _make_mei("fluxo@example.com")
        self.client.force_login(self.user)
        self.d1 = self.today - timedelta(days=3)
        self.d2 = self.today - timedelta(days=2)

    def _text(self):
        return f"{self.d1:%d/%m/%Y} 08:00 12:00 13:00 17:00 obra\n{self.d2:%d/%m/%Y} 8h às 12h\n{self.today:%d/%m/%Y} 08:00 09:00"

    def _start(self, text=None):
        response = self.client.post(reverse("hour_import_start"),
                                    {"contract": str(self.contract.id), "import_text": text or self._text()})
        self.assertEqual(response.status_code, 302)
        return HourImport.objects.get(owner=self.user, status=HourImport.Status.DRAFT)

    def _post_from_preview(self, imp, action="confirm", edit=None):
        response = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertEqual(response.status_code, 200)
        rows = response.context["rows"]
        data = {"action": action, "row_count": str(len(rows) + 1), "signature": response.context["summary"]["signature"]}
        for i, row in enumerate(rows):
            data[f"row-{i}-line"] = str(row["line"])
            data[f"row-{i}-date"] = row["date"]
            data[f"row-{i}-times"] = " ".join(row["times"])
            data[f"row-{i}-note"] = row["note"]
        if edit:
            edit(data)
        return self.client.post(reverse("hour_import_preview", args=[imp.id]), data)

    def test_pagina_inicial_e_previa(self):
        response = self.client.get(reverse("hour_import_start"))
        self.assertContains(response, "Importar horários")
        self.assertContains(response, "Colar texto")
        self.assertNotContains(response, "Foto do papel")  # sem ANTHROPIC_API_KEY
        imp = self._start()
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 0)  # prévia não grava
        response = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertContains(response, "Conferir horários de")
        self.assertContains(response, "Hoje você registra normalmente")
        self.assertEqual(response.context["summary"]["accepted_days"], 2)

    def test_confirmar_grava_marcado_e_ajusta_inicio(self):
        imp = self._start()
        response = self._post_from_preview(imp)
        self.assertEqual(response.status_code, 302)
        imp.refresh_from_db()
        self.assertEqual(imp.status, HourImport.Status.CONFIRMED)
        self.assertEqual((imp.days_count, imp.punches_count), (2, 6))
        punches = list(Punch.objects.filter(contract=self.contract).order_by("timestamp"))
        self.assertEqual(len(punches), 6)
        for punch in punches:
            self.assertEqual(punch.hour_import_id, imp.id)
            self.assertEqual(punch.audit_payload["origin"], "import")
            self.assertTrue(punch.is_manual)
            self.assertIn("Importado de anotação anterior em", punch.imported_label)
        self.assertEqual(punches[0].note, "obra")
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.start_date, self.d1)  # início do atendimento passou para o 1º dia
        self.assertEqual(imp.previous_start_date, self.today)
        page = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertContains(page, "Desfazer importação")

    def test_previa_editada_atualiza_e_remove_linhas(self):
        imp = self._start()

        def edit(data):
            data["action"] = "update"
            data["row-0-times"] = "08:00 12:00"
            data["row-1-remove"] = "1"
        response = self._post_from_preview(imp, edit=edit)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["summary"]["accepted_days"], 1)
        self.assertEqual(response.context["summary"]["total_hhmm"], "04:00")
        imp.refresh_from_db()
        self.assertEqual(len(imp.rows), 2)  # a linha removida saiu do rascunho

    def test_horario_invalido_continua_no_campo_ate_ser_corrigido(self):
        response = self.client.post(reverse("hour_import_start"), {
            "contract": str(self.contract.id), "import_text": f"{self.d1:%d/%m} 25:00 12:00"})
        imp = HourImport.objects.get(owner=self.user)
        preview = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertEqual(preview.context["rows"][0]["times_field"], "12:00 25:00")
        self.assertContains(preview, 'value="12:00 25:00"')
        data = {"action": "update", "row_count": "1", "signature": "", "row-0-line": "1",
                "row-0-date": self.d1.isoformat(), "row-0-times": preview.context["rows"][0]["times_field"]}
        again = self.client.post(reverse("hour_import_preview", args=[imp.id]), data)
        self.assertEqual(again.context["rows"][0]["status"], "recusado")  # não some em silêncio

    def test_adicionar_dia_na_previa(self):
        imp = self._start()
        extra = self.today - timedelta(days=6)

        def edit(data):
            data["action"] = "update"
            n = int(data["row_count"]) - 1
            data[f"row-{n}-date"] = extra.isoformat()
            data[f"row-{n}-times"] = "9h 10h"
        response = self._post_from_preview(imp, edit=edit)
        self.assertEqual(response.context["summary"]["accepted_days"], 3)

    def test_previa_adulterada_nao_grava_dia_proibido(self):
        imp = self._start()

        def edit(data):
            data["row-0-date"] = self.today.isoformat()  # hoje: proibido
            forged = hi.evaluate_rows(self.contract, hi.rows_from_post(data, imp.rows))[0]
            for row in forged:
                row["accepted"] = True  # o navegador "diz" que está tudo certo
            data["signature"] = hi.preview_signature(forged)
        response = self._post_from_preview(imp, edit=edit)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 0)
        imp.refresh_from_db()
        self.assertEqual(imp.status, HourImport.Status.DRAFT)

    def test_alterar_sem_atualizar_previa_pede_nova_conferencia(self):
        imp = self._start()

        def edit(data):
            data["row-0-times"] = "08:00 18:00"
        response = self._post_from_preview(imp, edit=edit)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "A prévia mudou", status_code=409)
        self.assertEqual(Punch.objects.count(), 0)

    def test_confirmar_duas_vezes_nao_duplica(self):
        imp = self._start()
        response = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        rows = response.context["rows"]
        data = {"action": "confirm", "row_count": str(len(rows)), "signature": response.context["summary"]["signature"]}
        for i, row in enumerate(rows):
            data.update({f"row-{i}-line": str(row["line"]), f"row-{i}-date": row["date"],
                         f"row-{i}-times": " ".join(row["times"]), f"row-{i}-note": row["note"]})
        self.client.post(reverse("hour_import_preview", args=[imp.id]), data)
        self.client.post(reverse("hour_import_preview", args=[imp.id]), data)
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 6)
        with self.assertRaises(hi.ImportConflict):
            hi.confirm_import(imp, hi.rows_from_post(data, imp.rows), user=self.user,
                              expected_signature=data["signature"])

    def test_duas_importacoes_do_mesmo_dia_nao_duplicam(self):
        primeira = self._start()
        response = self.client.post(reverse("hour_import_start"),
                                    {"contract": str(self.contract.id), "import_text": f"{self.d1:%d/%m} 14:00 15:00"})
        segunda = HourImport.objects.exclude(id=primeira.id).get(status=HourImport.Status.DRAFT)
        self.assertEqual(response.status_code, 302)
        segunda_get = self.client.get(reverse("hour_import_preview", args=[segunda.id]))
        self.assertEqual(self._post_from_preview(primeira).status_code, 302)
        # A segunda prévia foi vista antes da primeira ser salva; ao confirmar, o dia já está ocupado.
        rows = segunda_get.context["rows"]
        data = {"action": "confirm", "row_count": "1", "signature": segunda_get.context["summary"]["signature"],
                "row-0-line": str(rows[0]["line"]), "row-0-date": rows[0]["date"],
                "row-0-times": " ".join(rows[0]["times"]), "row-0-note": ""}
        response = self.client.post(reverse("hour_import_preview", args=[segunda.id]), data)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "já tem horários", status_code=409)
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 6)

    def test_segunda_importacao_pode_ir_mais_para_tras(self):
        """O início que a 1ª importação adiantou não barra dias ainda mais antigos numa 2ª."""
        primeira = self._start()
        self._post_from_preview(primeira)
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.start_date, self.d1)
        antes = self.today - timedelta(days=9)
        self.client.post(reverse("hour_import_start"),
                         {"contract": str(self.contract.id), "import_text": f"{antes:%d/%m} 08:00 10:00"})
        segunda = HourImport.objects.get(status=HourImport.Status.DRAFT)
        response = self._post_from_preview(segunda)
        self.assertEqual(response.status_code, 302)
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.start_date, antes)
        # Desfazer a segunda devolve o início que a primeira tinha gravado.
        self.client.post(reverse("hour_import_undo", args=[segunda.id]))
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.start_date, self.d1)

    def test_descartar_rascunho(self):
        imp = self._start()
        response = self.client.post(reverse("hour_import_preview", args=[imp.id]), {"action": "discard"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(HourImport.objects.filter(id=imp.id).exists())

    def _confirmed(self):
        imp = self._start()
        self._post_from_preview(imp)
        imp.refresh_from_db()
        return imp

    def test_desfazer_dentro_de_24h(self):
        imp = self._confirmed()
        response = self.client.post(reverse("hour_import_undo", args=[imp.id]))
        self.assertEqual(response.status_code, 302)
        imp.refresh_from_db()
        self.assertEqual(imp.status, HourImport.Status.UNDONE)
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 0)
        self.assertEqual(Punch.all_objects.filter(hour_import=imp, is_cancelled=True).count(), 6)
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.start_date, self.today)  # início do atendimento volta
        # Os dias voltam a ficar livres para uma nova importação.
        self.assertTrue(hi.has_import_opportunity(self.contract))
        evaluated, _s = hi.evaluate_rows(self.contract, imp.rows)
        self.assertEqual(sum(1 for r in evaluated if r["accepted"]), 2)

    def test_nao_desfaz_depois_de_24h(self):
        imp = self._confirmed()
        HourImport.objects.filter(id=imp.id).update(confirmed_at=timezone.now() - timedelta(hours=25))
        self.client.post(reverse("hour_import_undo", args=[imp.id]))
        imp.refresh_from_db()
        self.assertEqual(imp.status, HourImport.Status.CONFIRMED)
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 6)
        page = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertContains(page, "prazo de 24 horas")
        self.assertNotContains(page, "Desfazer importação (até")

    def test_nao_desfaz_com_relatorio_gerado(self):
        imp = self._confirmed()
        ServiceReport.objects.create(company=self.contract.company, employee=self.contract.employee,
                                     contract=self.contract, title="Relatório", status=ServiceReport.Status.SENT,
                                     date_from=self.d2, date_to=self.today)
        self.client.post(reverse("hour_import_undo", args=[imp.id]))
        imp.refresh_from_db()
        self.assertEqual(imp.status, HourImport.Status.CONFIRMED)
        self.assertEqual(Punch.objects.filter(contract=self.contract).count(), 6)

    def test_dia_importado_nao_pode_ser_editado_depois(self):
        """Registro manual só hoje: o dia importado continua bloqueado como qualquer dia passado."""
        self._confirmed()
        response = self.client.post(reverse("create_manual_punches"), {
            "contract": str(self.contract.id), "manual_date": self.d1.isoformat(), "times": ["18:00"],
        })
        self.assertEqual(response.status_code, 400)

    def test_marcacao_no_historico_relatorio_pdf_e_planilhas(self):
        imp = self._confirmed()
        label = f"Importado de anotação anterior em {timezone.localdate(imp.confirmed_at):%d/%m/%Y}"
        history = self.client.get(reverse("mei_history"), {
            "contract": str(self.contract.id), "date_from": self.d1.isoformat(), "date_to": self.today.isoformat()})
        self.assertContains(history, label)

        report = ServiceReport(company=self.contract.company, employee=self.contract.employee,
                               contract=self.contract, title="Relatório", date_from=self.d1, date_to=self.today)
        from accounts.views._shared import (_build_service_report_payload, _service_report_pdf_response,
                                            _service_report_xlsx_response)
        report.summary_payload = _build_service_report_payload(self.contract, self.d1, self.today)
        report.ensure_conference_link()
        report.save()
        day = next(d for d in report.summary_payload["days"] if d["date"] == self.d1.isoformat())
        self.assertEqual(day["imported_label"], label)
        today_row = next(d for d in report.summary_payload["days"] if d["date"] == self.today.isoformat())
        self.assertEqual(today_row["imported_label"], "")

        detail = self.client.get(reverse("mei_service_report_detail", args=[report.id]))
        self.assertContains(detail, label)
        self.client.logout()
        public = self.client.get(reverse("public_service_report_conference", args=[report.conference_token]))
        self.assertContains(public, label)

        from accounts import print_theme
        with mock.patch.object(print_theme, "data_table", wraps=print_theme.data_table) as table:
            pdf = _service_report_pdf_response(report)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        rows = table.call_args[0][1]
        self.assertTrue(any(label in row[2] for row in rows))
        xlsx = _service_report_xlsx_response(report)
        self.assertIn(label.encode("utf-8"), _xlsx_text(xlsx.content))

        self.client.force_login(self.user)
        csv_resp = self.client.get(reverse("export_csv"), {"contract": str(self.contract.id)})
        self.assertIn(label, csv_resp.content.decode("utf-8"))
        xlsx_resp = self.client.get(reverse("export_xlsx"), {"contract": str(self.contract.id)})
        ws = load_workbook(io.BytesIO(xlsx_resp.content)).active
        self.assertEqual(ws["E1"].value, "Origem")
        self.assertEqual(ws["E2"].value, label)
        with mock.patch.object(print_theme, "data_table", wraps=print_theme.data_table) as table:
            pdf2 = self.client.get(reverse("export_pdf"), {"contract": str(self.contract.id)})
        self.assertEqual(pdf2.status_code, 200)
        self.assertTrue(any(label in " ".join(map(str, row)) for row in table.call_args[0][1]))

    def test_exportacao_csv_nao_deixa_formula(self):
        Company.objects.filter(id=self.contract.company_id).update(name="=HYPERLINK(1)")
        _punch(self.contract, self.today, "08:00")
        response = self.client.get(reverse("export_csv"), {"contract": str(self.contract.id)})
        first = list(csv.reader(io.StringIO(response.content.decode("utf-8"))))[1]
        self.assertTrue(first[0].startswith("'="))

    def test_link_discreto_no_historico_e_no_cliente(self):
        history = self.client.get(reverse("mei_history"))
        self.assertContains(history, "Importe os horários que você anotou")
        details = self.client.get(reverse("mei_contract") + f"?contract={self.contract.id}")
        self.assertContains(details, "Importar horários anotados")
        # Sem dias vazios elegíveis o link some (cliente antigo, primeiro registro há muito tempo).
        Contract.objects.filter(id=self.contract.id).update(start_date=self.today - timedelta(days=300))
        _punch(self.contract, self.today - timedelta(days=90), "08:00")
        history = self.client.get(reverse("mei_history"))
        self.assertNotContains(history, "Importe os horários que você anotou")

    def test_planilha_modelo_para_baixar(self):
        response = self.client.get(reverse("hour_import_template"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        load_workbook(io.BytesIO(response.content))

    def test_envio_de_planilha_pela_tela(self):
        upload = _xlsx_upload([["Data", "Entrada 1", "Saída 1"], [datetime.combine(self.d1, time()), time(8), time(12)]])
        response = self.client.post(reverse("hour_import_start"), {"contract": str(self.contract.id), "import_sheet": upload})
        self.assertEqual(response.status_code, 302)
        imp = HourImport.objects.get(owner=self.user)
        self.assertEqual(imp.source, HourImport.Source.SPREADSHEET)
        self.assertEqual(imp.filename, "horarios.xlsx")

    def test_erro_de_envio_mostra_mensagem_e_guarda_texto(self):
        response = self.client.post(reverse("hour_import_start"),
                                    {"contract": str(self.contract.id), "import_text": "Dezembro\nsem datas"})
        self.assertContains(response, "Não encontramos nenhuma linha", status_code=400)
        self.assertContains(response, "sem datas", status_code=400)
        self.assertFalse(HourImport.objects.exists())

    def test_linha_sem_data_aparece_recusada_na_previa(self):
        response = self.client.post(reverse("hour_import_start"),
                                    {"contract": str(self.contract.id), "import_text": "anotei 8 horas"})
        imp = HourImport.objects.get(owner=self.user)
        self.assertEqual(response.status_code, 302)
        preview = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertContains(preview, "Data não reconhecida")
        self.assertEqual(preview.context["summary"]["accepted_days"], 0)


@override_settings(**BASE)
class IsolamentoEntreContasTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.owner, self.contract = _make_mei("dono@example.com")
        self.intruder, self.other_contract = _make_mei("intruso@example.com")
        self.imp = HourImport.objects.create(owner=self.owner, contract=self.contract, source="TEXT",
                                             rows=hi.parse_text(f"{self.today - timedelta(days=2):%d/%m} 08:00 12:00"))

    def test_outro_prestador_nao_ve_nem_confirma_nem_desfaz(self):
        self.client.force_login(self.intruder)
        self.assertEqual(self.client.get(reverse("hour_import_preview", args=[self.imp.id])).status_code, 404)
        self.assertEqual(self.client.post(reverse("hour_import_preview", args=[self.imp.id]),
                                          {"action": "discard"}).status_code, 404)
        self.assertEqual(self.client.post(reverse("hour_import_undo", args=[self.imp.id])).status_code, 404)
        self.assertTrue(HourImport.objects.filter(id=self.imp.id).exists())

    def test_nao_aceita_cliente_de_outra_conta(self):
        self.client.force_login(self.intruder)
        response = self.client.post(reverse("hour_import_start"), {
            "contract": str(self.contract.id), "import_text": f"{self.today - timedelta(days=2):%d/%m} 08:00 12:00"})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Escolha um dos seus clientes", status_code=400)
        self.assertFalse(HourImport.objects.filter(owner=self.intruder).exists())
        self.assertNotContains(response, self.contract.company.name, status_code=400)

    def test_login_e_papel_de_prestador(self):
        response = self.client.get(reverse("hour_import_start"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        admin = User.objects.create_user(username="adm@example.com", email="adm@example.com", password="Teste@12345",
                                         role=User.Role.EMPRESA)
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("hour_import_start")).status_code, 302)
        self.assertEqual(self.client.get(reverse("hour_import_preview", args=[self.imp.id])).status_code, 302)

    @override_settings(**{**BASE, "CSRF_COOKIE_SECURE": False})
    def test_csrf_obrigatorio(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.post(reverse("hour_import_undo", args=[self.imp.id]))
        self.assertEqual(response.status_code, 403)
        # As telas de envio checam o CSRF dentro da view (para barrar envio grande antes de ler o corpo).
        day = self.today - timedelta(days=2)
        for url, data in (
            (reverse("hour_import_start"), {"contract": str(self.contract.id), "import_text": f"{day:%d/%m} 08:00"}),
            (reverse("mei_client_create"), {"name": "X", "hourly_rate": "10", "start_date": self.today.isoformat(),
                                            "closure_type": "MONTHLY"}),
            (reverse("hour_import_preview", args=[self.imp.id]), {"action": "discard"}),
        ):
            with self.subTest(url=url):
                self.assertEqual(client.post(url, data).status_code, 403)
        self.assertEqual(HourImport.objects.count(), 1)
        self.assertEqual(Contract.objects.filter(employee__user=self.owner).count(), 1)

    def test_envio_grande_demais_e_barrado_sem_ler_o_corpo(self):
        self.client.force_login(self.owner)
        big = SimpleUploadedFile("g.jpg", b"0" * (hi.MAX_REQUEST_BYTES + 10), content_type="image/jpeg")
        with mock.patch("timeclock.import_views.hi.create_draft") as create_draft:
            response = self.client.post(reverse("hour_import_start"),
                                        {"contract": str(self.contract.id), "import_photo": big})
        self.assertContains(response, "passou do limite", status_code=400)
        create_draft.assert_not_called()
        big.seek(0)
        response = self.client.post(reverse("mei_client_create"), {
            "name": "Grande", "hourly_rate": "10", "start_date": self.today.isoformat(),
            "closure_type": "MONTHLY", "import_photo": big})
        self.assertContains(response, "passou do limite")
        self.assertEqual(Contract.objects.filter(employee__user=self.owner).count(), 1)

    def test_cliente_pausado_nao_confirma(self):
        Contract.objects.filter(id=self.contract.id).update(is_active=False)
        evaluated, summary = hi.evaluate_rows(self.contract, self.imp.rows)
        with self.assertRaises(hi.ImportConflict):
            hi.confirm_import(self.imp, self.imp.rows, user=self.owner, expected_signature=summary["signature"])
        self.assertEqual(Punch.objects.count(), 0)


def _png_upload(name="anotacao.png"):
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(out, format="PNG")
    return SimpleUploadedFile(name, out.getvalue(), content_type="image/png")


def _fake_ai(payload, stop_reason="end_turn"):
    response = SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=json.dumps(payload))])
    client = mock.MagicMock()
    client.beta.messages.create.return_value = response
    return client


@override_settings(**BASE)
class FotoDoPapelTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user, self.contract = _make_mei("foto@example.com")
        self.client.force_login(self.user)
        self.day = self.today - timedelta(days=2)

    def test_sem_chave_a_foto_some_e_o_envio_responde_indisponivel(self):
        page = self.client.get(reverse("hour_import_start"))
        self.assertNotContains(page, 'name="import_photo"')
        response = self.client.post(reverse("hour_import_start"),
                                    {"contract": str(self.contract.id), "import_photo": _png_upload()})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "não está disponível", status_code=400)
        self.assertFalse(HourImport.objects.exists())

    @override_settings(**{**BASE, "ANTHROPIC_API_KEY": "chave-de-teste"})
    def test_com_chave_a_ia_so_preenche_a_previa(self):
        fake = _fake_ai({"days": [{"date": f"{self.day:%d/%m}", "times": ["08:00", "12:00"], "note": "obra"}],
                         "unreadable": ""})
        page = self.client.get(reverse("hour_import_start"))
        self.assertContains(page, 'name="import_photo"')
        with mock.patch.object(hi, "_anthropic_client", return_value=fake):
            response = self.client.post(reverse("hour_import_start"),
                                        {"contract": str(self.contract.id), "import_photo": _png_upload()})
        self.assertEqual(response.status_code, 302)
        imp = HourImport.objects.get(owner=self.user)
        self.assertEqual(imp.source, HourImport.Source.PHOTO)
        self.assertEqual(imp.status, HourImport.Status.DRAFT)
        self.assertEqual(imp.rows[0]["times"], ["08:00", "12:00"])
        self.assertEqual(Punch.objects.count(), 0)  # a IA nunca grava direto
        self.assertFalse(hasattr(imp, "image"))
        kwargs = fake.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "claude-opus-5-5")
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")
        image_block = kwargs["messages"][0]["content"][0]
        self.assertEqual(image_block["type"], "image")
        self.assertEqual(image_block["source"]["media_type"], "image/jpeg")  # reconvertida sem metadados

    @override_settings(**{**BASE, "ANTHROPIC_API_KEY": "chave-de-teste"})
    def test_recusa_ou_foto_vazia_vira_mensagem(self):
        for fake in (_fake_ai({}, stop_reason="refusal"), _fake_ai({"days": [], "unreadable": "foto escura"})):
            with self.subTest(), mock.patch.object(hi, "_anthropic_client", return_value=fake):
                response = self.client.post(reverse("hour_import_start"),
                                            {"contract": str(self.contract.id), "import_photo": _png_upload()})
                self.assertEqual(response.status_code, 400)
        self.assertFalse(HourImport.objects.exists())

    @override_settings(**{**BASE, "ANTHROPIC_API_KEY": "chave-de-teste"})
    def test_arquivo_que_nao_e_imagem_ou_heic_ou_grande(self):
        fake = _fake_ai({"days": [], "unreadable": ""})
        with mock.patch.object(hi, "_anthropic_client", return_value=fake):
            for upload, trecho in (
                (SimpleUploadedFile("x.jpg", b"isto nao e imagem"), "Não foi possível abrir a imagem"),
                (SimpleUploadedFile("x.heic", b"\x00\x00\x00\x18ftypheic"), "HEIC"),
                (SimpleUploadedFile("x.exe", b"MZ"), "JPG, PNG ou WEBP"),
                (SimpleUploadedFile("g.jpg", b"0" * (hi.MAX_PHOTO_BYTES + 1)), "8 MB"),
            ):
                with self.subTest(nome=upload.name):
                    response = self.client.post(reverse("hour_import_start"),
                                                {"contract": str(self.contract.id), "import_photo": upload})
                    self.assertContains(response, trecho, status_code=400)
        fake.beta.messages.create.assert_not_called()


@override_settings(**BASE)
class CadastroDeClienteComImportacaoTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = User.objects.create_user(username="novo@example.com", email="novo@example.com",
                                             password="Teste@12345", role=User.Role.FUNCIONARIO)
        self.client.force_login(self.user)

    def _data(self, **extra):
        data = {"name": "Padaria Nova", "hourly_rate": "60.00", "start_date": self.today.isoformat(),
                "closure_type": "MONTHLY"}
        data.update(extra)
        return data

    def test_formulario_tem_a_secao_opcional(self):
        response = self.client.get(reverse("mei_client_create"))
        self.assertContains(response, "Já trabalha para este cliente? Importe as horas que você anotou")
        self.assertContains(response, 'enctype="multipart/form-data"')
        self.assertContains(response, "Início do atendimento")

    def test_criar_cliente_e_importar_ate_o_fim(self):
        d1, d2 = self.today - timedelta(days=12), self.today - timedelta(days=11)
        text = f"{d1:%d/%m} 08:00 12:00 13:00 17:00\n{d2:%d/%m} 08:00 12:00"
        response = self.client.post(reverse("mei_client_create"), self._data(import_text=text))
        imp = HourImport.objects.get(owner=self.user)
        self.assertRedirects(response, reverse("hour_import_preview", args=[imp.id]), fetch_redirect_response=False)
        contract = Contract.objects.get(employee__user=self.user)
        self.assertEqual(imp.contract, contract)
        preview = self.client.get(reverse("hour_import_preview", args=[imp.id]))
        self.assertEqual(preview.context["summary"]["accepted_days"], 2)
        self.assertContains(preview, "o início do atendimento com este cliente passa para")
        rows = preview.context["rows"]
        data = {"action": "confirm", "row_count": str(len(rows)), "signature": preview.context["summary"]["signature"]}
        for i, row in enumerate(rows):
            data.update({f"row-{i}-line": str(row["line"]), f"row-{i}-date": row["date"],
                         f"row-{i}-times": " ".join(row["times"]), f"row-{i}-note": row["note"]})
        self.client.post(reverse("hour_import_preview", args=[imp.id]), data)
        contract.refresh_from_db()
        self.assertEqual(contract.start_date, d1)
        self.assertEqual(Punch.objects.filter(contract=contract).count(), 6)
        details = self.client.get(reverse("mei_contract") + f"?contract={contract.id}")
        self.assertContains(details, f"{d1:%d/%m/%Y}")

    def test_data_de_inicio_escolhida_e_respeitada(self):
        inicio = self.today - timedelta(days=5)
        antes, depois = self.today - timedelta(days=8), self.today - timedelta(days=3)
        text = f"{antes:%d/%m} 08:00 12:00\n{depois:%d/%m} 08:00 12:00"
        self.client.post(reverse("mei_client_create"), self._data(start_date=inicio.isoformat(), import_text=text))
        imp = HourImport.objects.get(owner=self.user)
        evaluated, summary = hi.evaluate_rows(imp.contract, imp.rows)
        self.assertEqual(_row_by_date(evaluated, antes.isoformat())["status"], "recusado")
        self.assertIn("início do atendimento", _row_by_date(evaluated, antes.isoformat())["reason"])
        self.assertEqual(_row_by_date(evaluated, depois.isoformat())["status"], "ok")
        self.assertFalse(summary["start_will_change"])

    def test_cadastro_invalido_guarda_texto_e_pede_arquivo_de_novo(self):
        text = f"{self.today - timedelta(days=2):%d/%m} 08:00 12:00"
        response = self.client.post(reverse("mei_client_create"), self._data(name="", import_text=text))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, text)
        self.assertFalse(Contract.objects.filter(employee__user=self.user).exists())
        upload = _xlsx_upload([["Data", "Entrada 1"], [datetime.combine(self.today - timedelta(days=2), time()), time(8)]])
        response = self.client.post(reverse("mei_client_create"), self._data(name="", import_sheet=upload))
        self.assertContains(response, "Escolha o arquivo ou a foto de novo")
        self.assertFalse(HourImport.objects.exists())

    def test_foto_sem_chave_nao_cria_cliente(self):
        response = self.client.post(reverse("mei_client_create"), self._data(import_photo=_png_upload()))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "não está disponível")
        self.assertFalse(Contract.objects.filter(employee__user=self.user).exists())

    def test_texto_ilegivel_cria_cliente_e_leva_para_importar_de_novo(self):
        response = self.client.post(reverse("mei_client_create"), self._data(import_text="sem nada útil"))
        contract = Contract.objects.get(employee__user=self.user)
        self.assertRedirects(response, f"{reverse('hour_import_start')}?contract={contract.id}",
                             fetch_redirect_response=False)

    def test_sem_importacao_o_fluxo_antigo_continua(self):
        response = self.client.post(reverse("mei_client_create"), self._data())
        contract = Contract.objects.get(employee__user=self.user)
        self.assertRedirects(response, f"{reverse('employee_dashboard')}?contract={contract.id}",
                             fetch_redirect_response=False)
        self.assertFalse(HourImport.objects.exists())


def _xlsx_text(content):
    """Bytes de todas as partes XML de um .xlsx (para procurar um texto)."""
    import zipfile

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return b"".join(archive.read(name) for name in archive.namelist() if name.endswith(".xml"))
