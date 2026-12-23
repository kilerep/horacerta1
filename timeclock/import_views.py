"""Telas de "Importar horarios" (primeiro uso). Regras em timeclock/hour_import.py."""

from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_POST

from accounts.mei_context import mei_contracts_for_user
from accounts.models import User

from . import hour_import as hi
from .models import HourImport


def _only_employee(user):
    return getattr(user, "role", None) == User.Role.FUNCIONARIO


def import_contracts_for(user):
    """Clientes em que o prestador pode importar: so os dele e ativos."""
    return mei_contracts_for_user(user, include_inactive_contracts=False)


def request_too_big(request):
    """Barra envio grande antes de o Django ler o corpo (e gravar arquivo temporario em disco)."""
    try:
        size = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return True
    return size > hi.MAX_REQUEST_BYTES


TOO_BIG_MESSAGE = "O envio passou do limite (foto até 8 MB, planilha até 2 MB). Reduza o arquivo e tente de novo."


def reject_oversized_upload(view):
    """Envio grande demais e barrado antes de qualquer leitura do corpo.

    O CsrfViewMiddleware le request.POST (e com isso grava o arquivo enviado em disco) antes da
    view. Por isso a checagem do CSRF passa para dentro (csrf_protect) e, quando o corpo passa do
    limite, a view roda com request.import_too_big=True sem ler POST/FILES e sem mudar nada.
    """
    protected = csrf_protect(view)

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method == "POST" and request_too_big(request):
            request.import_too_big = True
            return view(request, *args, **kwargs)
        return protected(request, *args, **kwargs)

    return csrf_exempt(wrapper)


def _uploads(request):
    return {
        "sheet": request.FILES.get("import_sheet"),
        "text": (request.POST.get("import_text") or "")[: hi.MAX_TEXT_CHARS + 1],
        "photo": request.FILES.get("import_photo"),
    }


def start_import_for_contract(request, contract):
    """Cria o rascunho a partir do envio e devolve o redirect para a previa (ou None + mensagem)."""
    uploads = _uploads(request)
    try:
        draft = hi.create_draft(owner=request.user, contract=contract, **uploads)
    except hi.ImportInputError as exc:
        return None, str(exc)
    return redirect("hour_import_preview", import_id=draft.id), ""


def _window_rows(contracts):
    rows = []
    for contract in contracts:
        window = hi.import_window(contract)
        rows.append(
            {
                "contract": contract,
                "window": window,
                "open": window.is_open and hi.has_import_opportunity(contract),
            }
        )
    return rows


@login_required
@reject_oversized_upload
def hour_import_start(request):
    if not _only_employee(request.user):
        return redirect("dashboard")
    contracts = list(import_contracts_for(request.user))
    too_big = getattr(request, "import_too_big", False)
    selected_id = ((request.POST.get("contract") if not too_big else "") or request.GET.get("contract") or "").strip()
    selected = next((c for c in contracts if str(c.id) == selected_id), None)
    error = ""
    if too_big:
        error = TOO_BIG_MESSAGE
    elif request.method == "POST":
        if not selected:
            error = "Escolha um dos seus clientes."
        else:
            response, error = start_import_for_contract(request, selected)
            if response:
                return response
    if selected is None and contracts:
        selected = contracts[0]
    imports = (
        HourImport.objects.filter(owner=request.user)
        .select_related("contract", "contract__company")
        .order_by("-created_at")[:30]
    )
    return render(
        request,
        "accounts/mei_hour_import.html",
        {
            "contracts": contracts,
            "selected_contract": selected,
            "window_rows": _window_rows(contracts),
            "imports": imports,
            "error": error,
            "posted_text": request.POST.get("import_text", "") if request.method == "POST" and not too_big else "",
            "photo_enabled": hi.photo_import_enabled(),
            "max_days_back": hi.MAX_DAYS_BACK,
        },
        status=400 if error else 200,
    )


def _get_own_import(request, import_id):
    hour_import = (
        HourImport.objects.select_related("contract", "contract__company", "contract__employee")
        .filter(id=import_id, owner=request.user)
        .first()
    )
    if not hour_import:
        raise Http404("Importação não encontrada.")
    return hour_import


def _preview_context(hour_import, evaluated, summary, **extra):
    context = {
        "hour_import": hour_import,
        "contract": hour_import.contract,
        "rows": evaluated,
        "summary": summary,
        "window": summary["window"] if summary else None,
        "max_days_back": hi.MAX_DAYS_BACK,
    }
    context.update(extra)
    return context


@login_required
def hour_import_preview(request, import_id):
    if not _only_employee(request.user):
        return redirect("dashboard")
    hour_import = _get_own_import(request, import_id)

    if hour_import.status != HourImport.Status.DRAFT:
        # Depois de confirmada a conferencia e so leitura: mostra o que foi gravado.
        punches = list(hour_import.punches.order_by("timestamp")) if hour_import.status == HourImport.Status.CONFIRMED else []
        days = {}
        for punch in punches:
            local = timezone.localtime(punch.timestamp)
            days.setdefault(local.date(), []).append(local.strftime("%H:%M"))
        return render(
            request,
            "accounts/mei_hour_import_done.html",
            {
                "hour_import": hour_import,
                "contract": hour_import.contract,
                "days": sorted(days.items()),
                "undo_blocker": hi.undo_blocker(hour_import),
                "undo_deadline": hour_import.undo_deadline,
            },
        )

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "discard":
            hour_import.delete()
            messages.success(request, "Importação descartada. Nenhum horário foi gravado.")
            return redirect("hour_import_start")
        rows = hi.rows_from_post(request.POST, hour_import.rows)
        if action == "confirm":
            try:
                confirmed, changed = hi.confirm_import(
                    hour_import,
                    rows,
                    user=request.user,
                    expected_signature=(request.POST.get("signature") or "").strip(),
                    request_meta={"user_agent": request.META.get("HTTP_USER_AGENT", "")},
                )
            except hi.ImportConflict as exc:
                messages.warning(request, str(exc))
                return redirect("hour_import_preview", import_id=hour_import.id)
            except HourImport.DoesNotExist:
                raise Http404("Importação não encontrada.")
            if confirmed:
                messages.success(
                    request,
                    f"Importação salva: {confirmed.days_count} dia(s), {confirmed.punches_count} horário(s).",
                )
                return redirect("hour_import_preview", import_id=confirmed.id)
            evaluated, summary = changed
            hour_import.refresh_from_db()
            return render(
                request,
                "accounts/mei_hour_import_preview.html",
                _preview_context(
                    hour_import, evaluated, summary,
                    notice="A prévia mudou desde a última conferência. Revise os dias abaixo e confirme de novo.",
                ),
                status=409,
            )
        # "Atualizar previa": guarda as correcoes e confere de novo.
        evaluated, summary = hi.evaluate_rows(hour_import.contract, rows)
        hour_import.rows = hi.storable_rows(evaluated)
        hour_import.save(update_fields=["rows"])
        return render(
            request,
            "accounts/mei_hour_import_preview.html",
            _preview_context(hour_import, evaluated, summary, notice="Prévia atualizada."),
        )

    evaluated, summary = hi.evaluate_rows(hour_import.contract, hour_import.rows or [])
    return render(request, "accounts/mei_hour_import_preview.html", _preview_context(hour_import, evaluated, summary))


@login_required
@require_POST
def hour_import_undo(request, import_id):
    if not _only_employee(request.user):
        return redirect("dashboard")
    hour_import = _get_own_import(request, import_id)
    try:
        hi.undo_import(hour_import, user=request.user)
    except hi.ImportConflict as exc:
        messages.warning(request, str(exc))
    else:
        messages.success(request, "Importação desfeita. Os horários importados foram retirados.")
    return redirect("hour_import_preview", import_id=hour_import.id)


@login_required
def hour_import_template(request):
    if not _only_employee(request.user):
        return redirect("dashboard")
    response = HttpResponse(
        hi.build_template_workbook(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="horacerta_planilha_modelo_horarios.xlsx"'
    return response


def import_link_for(contract):
    """URL discreta de importacao para telas de historico/cliente (None se nao ha dias vazios)."""
    if contract is None or not contract.is_active or not hi.has_import_opportunity(contract):
        return None
    return f"{reverse('hour_import_start')}?contract={contract.id}"
