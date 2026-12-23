"""Excluir cliente (pedido do dono em 2026-12-23: clientes criados por engano ou de teste nao saiam da lista).

O banco protege tudo que esta ligado a um cliente (horarios, servicos, relatorios), entao a
exclusao apaga, numa unica transacao e nesta ordem, so o que pertence AQUELE cliente do PROPRIO
prestador. A empresa/cliente (Company) so e apagada quando e do proprio usuario e ninguem mais
esta ligado a ela. Relatorios de servico escritos (writtenreports) continuam guardados: o vinculo
com o cliente vira vazio (SET_NULL) e eles mantem o nome do cliente digitado neles.
"""

from django.db import transaction


def client_usage(contract):
    """Quantos registros vao junto com o cliente (para a tela de confirmacao)."""
    from services.models import ServiceJob, ServiceRequest
    from timeclock.models import HourImport, Punch, ServiceReport

    return {
        "punches": Punch.all_objects.filter(contract=contract).count(),
        "jobs": ServiceJob.objects.filter(contract=contract).count(),
        "requests": ServiceRequest.objects.filter(contract=contract).count(),
        "reports": ServiceReport.objects.filter(contract=contract).count(),
        "imports": HourImport.objects.filter(contract=contract).count(),
    }


def has_records(usage):
    return any(usage.values())


def delete_client(contract, user):
    """Apaga o cliente e tudo dele. `contract` precisa ser do proprio `user` (a view garante)."""
    from companies.models import Company, Employee, EmployeeRelationshipAuditLog
    from services.models import ServiceJob, ServiceRequest
    from timeclock.models import (
        ActivityReportRequest,
        Contract,
        HourImport,
        Punch,
        PunchCorrectionLog,
        PunchCorrectionRequest,
        ServiceReport,
        WorkdayChangeLog,
    )

    with transaction.atomic():
        contract = Contract.objects.select_for_update().select_related("company", "employee").get(pk=contract.pk)
        company, employee = contract.company, contract.employee

        ServiceRequest.objects.filter(contract=contract).delete()
        ServiceJob.objects.filter(contract=contract).delete()
        PunchCorrectionLog.objects.filter(punch__contract=contract).delete()
        PunchCorrectionRequest.objects.filter(contract=contract).delete()
        ActivityReportRequest.objects.filter(contract=contract).delete()
        ServiceReport.objects.filter(contract=contract).delete()
        WorkdayChangeLog.objects.filter(contract=contract).delete()
        Punch.all_objects.filter(contract=contract).delete()
        HourImport.objects.filter(contract=contract).delete()
        contract.delete()

        # vinculo do prestador com essa empresa: some se nao tiver mais nenhum cliente nela
        if employee.user_id == user.id and not Contract.objects.filter(employee=employee).exists():
            EmployeeRelationshipAuditLog.objects.filter(employee=employee).delete()
            WorkdayChangeLog.objects.filter(employee=employee).delete()
            PunchCorrectionRequest.objects.filter(employee=employee).delete()
            ActivityReportRequest.objects.filter(employee=employee).delete()
            ServiceReport.objects.filter(employee=employee).delete()
            employee.delete()

        # a empresa do cliente: so se for do proprio usuario e mais ninguem estiver ligado a ela
        company = Company.objects.select_for_update().get(pk=company.pk)
        still_used = (
            company.owner_id != user.id
            or Contract.objects.filter(company=company).exists()
            or Employee.objects.filter(company=company).exists()
        )
        if not still_used:
            ServiceRequest.objects.filter(client=company, professional=user).delete()
            ServiceJob.objects.filter(client=company, professional=user).delete()
            EmployeeRelationshipAuditLog.objects.filter(company=company).delete()
            other_refs = (
                ServiceRequest.objects.filter(client=company).exists()
                or ServiceJob.objects.filter(client=company).exists()
                or WorkdayChangeLog.objects.filter(company=company).exists()
                or PunchCorrectionRequest.objects.filter(company=company).exists()
                or ActivityReportRequest.objects.filter(company=company).exists()
                or ServiceReport.objects.filter(company=company).exists()
            )
            if not other_refs:
                company.delete()
