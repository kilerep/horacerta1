from datetime import datetime
import uuid
from django.db import models, transaction
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from companies.models import Company, CompanyAuthorizedLocation, Employee


class Contract(models.Model):
    """
    Liga um MEI (User com role FUNCIONARIO) a uma Company.
    Aqui ficam regras de valor/hora e futuras regras de sabado/feriado.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class ClosureType(models.TextChoices):
        WEEKLY = "WEEKLY", "Semanal"
        BIWEEKLY = "BIWEEKLY", "Quinzenal"
        MONTHLY = "MONTHLY", "Mensal"
        CUSTOM = "CUSTOM", "Personalizado"

    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="contracts",
        null=False,
        blank=False,
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="contracts",
        null=False,
        blank=False,
    )

    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    contract_file = models.FileField(upload_to="contracts/", null=True, blank=True)
    start_date = models.DateField(default=timezone.localdate)
    end_date = models.DateField(null=True, blank=True)
    closure_type = models.CharField(
        max_length=20,
        choices=ClosureType.choices,
        default=ClosureType.MONTHLY,
    )
    notes = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["company__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "employee"],
                condition=models.Q(is_active=True),
                name="unique_active_contract_per_company_employee",
            ),
        ]

    def __str__(self):
        return f"Contract<{self.id}> company={self.company_id} employee={self.employee_id} (R$ {self.hourly_rate}/h)"

    def clean(self):
        errors = {}
        if not self.employee_id:
            errors["employee"] = "Cliente precisa de um prestador válido."
        if not self.company_id:
            errors["company"] = "Cliente precisa de uma empresa válida."
        if self.employee_id and self.company_id and not Employee.objects.filter(
            id=self.employee_id,
            company_id=self.company_id,
        ).exists():
            errors["employee"] = "O profissional precisa pertencer ao cliente informado."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        with transaction.atomic():
            if self.is_active and self.company_id and self.employee_id:
                (
                    Contract.objects.select_for_update()
                    .filter(
                        company_id=self.company_id,
                        employee_id=self.employee_id,
                        is_active=True,
                    )
                    .exclude(pk=self.pk)
                    .update(is_active=False)
                )
            super().save(*args, **kwargs)


class ActivePunchManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_cancelled=False)


class Punch(models.Model):
    class ValidationMethod(models.TextChoices):
        FREE_POLICY = "FREE_POLICY", "Política livre"
        GEOLOCATION = "GEOLOCATION", "Geolocalização"  # legado: GPS desativado em 2026-11
        PRESENTIAL_QR_PENDING = "PRESENTIAL_QR_PENDING", "Presencial com QR (pendente)"

    # legado: GPS desativado em 2026-11. Novos registros sempre usam FREE;
    # os demais valores ficam so para ler registros antigos.
    class ConfidenceStatus(models.TextChoices):
        FREE = "FREE", "Livre"
        ON_SITE = "ON_SITE", "No local"
        OUT_OF_RADIUS = "OUT_OF_RADIUS", "Fora do raio"
        NO_LOCATION = "NO_LOCATION", "Sem localização"
        IMPRECISE = "IMPRECISE", "Localização imprecisa"

    class QrConfirmationStatus(models.TextChoices):
        NOT_REQUIRED = "NOT_REQUIRED", "Não exigido"
        CONFIRMED = "CONFIRMED", "Confirmado por QR"
        REQUIRED_MISSING = "REQUIRED_MISSING", "QR exigido e não confirmado"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    audit_event_id = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)

    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="punches",
    )

    timestamp = models.DateTimeField(default=timezone.now, editable=False)
    note = models.TextField(blank=True, default="")
    is_manual = models.BooleanField(default=False)
    # legado: GPS desativado em 2026-11 (campos mantidos so para nao apagar dados antigos)
    geo_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    geo_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    geo_accuracy_m = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    # legado: GPS desativado em 2026-11
    validated_location = models.ForeignKey(
        CompanyAuthorizedLocation,
        on_delete=models.SET_NULL,
        related_name="validated_punches",
        null=True,
        blank=True,
    )
    # legado: GPS desativado em 2026-11
    distance_to_location_m = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    validation_method = models.CharField(
        max_length=30,
        choices=ValidationMethod.choices,
        default=ValidationMethod.FREE_POLICY,
    )
    confidence_status = models.CharField(
        max_length=20,
        choices=ConfidenceStatus.choices,
        default=ConfidenceStatus.FREE,
    )
    qr_confirmation_status = models.CharField(
        max_length=20,
        choices=QrConfirmationStatus.choices,
        default=QrConfirmationStatus.NOT_REQUIRED,
    )
    qr_confirmed_location = models.ForeignKey(
        CompanyAuthorizedLocation,
        on_delete=models.SET_NULL,
        related_name="qr_confirmed_punches",
        null=True,
        blank=True,
    )
    qr_confirmed_at = models.DateTimeField(null=True, blank=True)
    confidence_checked_at = models.DateTimeField(null=True, blank=True)
    audit_payload = models.JSONField(default=dict, blank=True)
    # Horario trazido pela "Importar horarios" de primeiro uso (anotacao anterior em papel/celular).
    # Nulo para tudo que foi registrado no proprio sistema.
    hour_import = models.ForeignKey(
        "HourImport",
        on_delete=models.PROTECT,
        related_name="punches",
        null=True,
        blank=True,
    )
    is_cancelled = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="cancelled_punches",
        null=True,
        blank=True,
    )
    admin_note = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)

    objects = ActivePunchManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self):
        return f"{self.contract.company.name} - {self.timestamp:%d/%m/%Y %H:%M}"

    def save(self, *args, **kwargs):
        if self.timestamp is None:
            self.timestamp = timezone.now()
        elif isinstance(self.timestamp, datetime) and timezone.is_naive(self.timestamp):
            self.timestamp = timezone.make_aware(
                self.timestamp,
                timezone.get_current_timezone(),
            )
        elif not isinstance(self.timestamp, datetime):
            raise ValueError("Punch.timestamp must be a datetime instance.")

        if not self.validation_method:
            self.validation_method = self.ValidationMethod.FREE_POLICY
        if not self.confidence_status:
            self.confidence_status = self.ConfidenceStatus.FREE
        if not self.qr_confirmation_status:
            self.qr_confirmation_status = self.QrConfirmationStatus.NOT_REQUIRED
        if not self.confidence_checked_at:
            self.confidence_checked_at = timezone.now()

        super().save(*args, **kwargs)

    @property
    def qr_tone(self):
        if self.qr_confirmation_status == self.QrConfirmationStatus.CONFIRMED:
            return "success"
        if self.qr_confirmation_status == self.QrConfirmationStatus.REQUIRED_MISSING:
            return "warn"
        return "neutral"

    @property
    def audit_method_label(self):
        if self.qr_confirmation_status == self.QrConfirmationStatus.CONFIRMED:
            return "QR presencial"
        if self.validation_method == self.ValidationMethod.PRESENTIAL_QR_PENDING:
            return "QR presencial (pendente)"
        return "Livre"

    @property
    def imported_label(self):
        """Texto discreto mostrado ao prestador e ao cliente para horario importado ("" se nao for)."""
        if not self.hour_import_id:
            return ""
        return imported_label_for((self.audit_payload or {}).get("imported_on"))


def imported_label_for(imported_on_iso):
    """'Importado de anotação anterior em dd/mm/aaaa' a partir da data ISO gravada no horario."""
    try:
        imported_on = datetime.strptime(str(imported_on_iso or ""), "%Y-%m-%d").date()
    except ValueError:
        return "Importado de anotação anterior"
    return f"Importado de anotação anterior em {imported_on:%d/%m/%Y}"


class HourImport(models.Model):
    """Importacao de horarios de primeiro uso: o prestador traz o que anotou (papel, celular,
    planilha) dos dias anteriores ao inicio do uso do sistema. Fica em rascunho ate conferir a
    previa; depois de confirmada nao se edita, so pode ser desfeita inteira em ate 24 horas."""

    UNDO_WINDOW_HOURS = 24

    class Source(models.TextChoices):
        SPREADSHEET = "SPREADSHEET", "Planilha"
        TEXT = "TEXT", "Texto colado"
        PHOTO = "PHOTO", "Foto do papel"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Em conferência"
        CONFIRMED = "CONFIRMED", "Confirmada"
        UNDONE = "UNDONE", "Desfeita"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="hour_imports")
    contract = models.ForeignKey(Contract, on_delete=models.PROTECT, related_name="hour_imports")
    source = models.CharField(max_length=20, choices=Source.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    # Texto colado ou extraido (planilha/foto), limitado. A imagem da foto nunca e guardada.
    raw_text = models.TextField(blank=True, default="")
    filename = models.CharField(max_length=255, blank=True, default="")
    # Linhas da previa enquanto em conferencia: [{"date": "AAAA-MM-DD"|"", "times": ["08:00"], "note": "", ...}]
    rows = models.JSONField(default=list, blank=True)
    days_count = models.PositiveIntegerField(default=0)
    punches_count = models.PositiveIntegerField(default=0)
    first_day = models.DateField(null=True, blank=True)
    last_day = models.DateField(null=True, blank=True)
    # Inicio do atendimento antes da confirmacao, quando a importacao o adiantou (para desfazer).
    previous_start_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["owner", "-created_at"]), models.Index(fields=["contract", "status"])]

    def __str__(self):
        return f"HourImport<{self.id}> {self.get_status_display()} {self.contract_id}"

    @property
    def undo_deadline(self):
        if not self.confirmed_at:
            return None
        from datetime import timedelta

        return self.confirmed_at + timedelta(hours=self.UNDO_WINDOW_HOURS)


class PunchCorrectionLog(models.Model):
    class ActionType(models.TextChoices):
        TIME_CHANGED = "time_changed", "Horário corrigido"
        CANCELLED = "cancelled", "Cancelado"
        RESTORED = "restored", "Restaurado"
        ADMIN_NOTE_ADDED = "admin_note_added", "Observação administrativa"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    punch = models.ForeignKey(
        Punch,
        on_delete=models.PROTECT,
        related_name="correction_logs",
    )
    admin_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="punch_correction_logs",
    )
    action_type = models.CharField(max_length=30, choices=ActionType.choices)
    old_datetime = models.DateTimeField(null=True, blank=True)
    new_datetime = models.DateTimeField(null=True, blank=True)
    old_status = models.CharField(max_length=30, blank=True, default="")
    new_status = models.CharField(max_length=30, blank=True, default="")
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["punch", "-created_at"]),
            models.Index(fields=["action_type", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.get_action_type_display()} - {self.punch_id}"


class WorkdayChangeLog(models.Model):
    class ChangeType(models.TextChoices):
        EDIT = "edit", "Edição"
        ADD = "add", "Adição"
        REMOVE = "remove", "Remoção"
        CLIENT_CHANGED = "client_changed", "Troca de cliente"
        MIXED = "mixed", "Alteração mista"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="workday_change_logs",
    )
    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="workday_change_logs",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="workday_change_logs",
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="workday_change_logs",
    )
    edited_date = models.DateField()
    before_data = models.JSONField(default=dict, blank=True)
    after_data = models.JSONField(default=dict, blank=True)
    change_type = models.CharField(max_length=30, choices=ChangeType.choices)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True, default="")
    note = models.TextField(blank=True, default="")
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-changed_at"]
        indexes = [
            models.Index(fields=["edited_date", "-changed_at"]),
            models.Index(fields=["employee", "-changed_at"]),
            models.Index(fields=["company", "-changed_at"]),
            models.Index(fields=["change_type", "-changed_at"]),
        ]

    def __str__(self):
        return f"{self.get_change_type_display()} - {self.employee_id} - {self.edited_date:%d/%m/%Y}"


class PunchCorrectionRequest(models.Model):
    class ProblemType(models.TextChoices):
        EXTRA_PUNCH = "extra_punch", "Registro a mais"
        MISSED_PUNCH = "missed_punch", "Esqueci de registrar um horário"
        WRONG_TIME = "wrong_time", "Horário errado"
        DUPLICATED_PUNCH = "duplicated_punch", "Registro duplicado"
        OTHER = "other", "Outro"

    class Status(models.TextChoices):
        OPEN = "open", "Aberta"
        IN_REVIEW = "in_review", "Em análise"
        CORRECTED = "corrected", "Corrigida"
        REJECTED = "rejected", "Recusada"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="punch_correction_requests",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="punch_correction_requests",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="punch_correction_requests",
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="punch_correction_requests",
        null=True,
        blank=True,
    )
    punch = models.ForeignKey(
        Punch,
        on_delete=models.SET_NULL,
        related_name="correction_requests",
        null=True,
        blank=True,
    )
    problem_date = models.DateField()
    problem_type = models.CharField(max_length=30, choices=ProblemType.choices)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    admin_response = models.TextField(blank=True, default="")
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="resolved_punch_correction_requests",
        null=True,
        blank=True,
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["company", "status"]),
            models.Index(fields=["employee", "-created_at"]),
            models.Index(fields=["problem_date"]),
        ]

    def __str__(self):
        return f"{self.employee.full_name} - {self.get_problem_type_display()} ({self.get_status_display()})"


class InternalNotification(models.Model):
    class Audience(models.TextChoices):
        INTERNAL_ADMIN = "internal_admin", "Admin interno"
        COMPANY = "company", "Empresa"
        MEI = "mei", "Prestador/MEI"

    class NotificationType(models.TextChoices):
        CORRECTION_REQUEST_CREATED = "correction_request_created", "Solicitação de correção criada"
        CORRECTION_REQUEST_STATUS_CHANGED = "correction_request_status_changed", "Status de solicitação alterado"
        PUNCH_CORRECTED = "punch_corrected", "Horário corrigido"
        PUNCH_CANCELLED = "punch_cancelled", "Registro cancelado"
        PUNCH_RESTORED = "punch_restored", "Registro restaurado"
        ADMIN_NOTE_ADDED = "admin_note_added", "Observação administrativa adicionada"
        COMPANY_ACKNOWLEDGED = "company_acknowledged", "Ciência da empresa registrada"
        SHIPMENT_NOTE = "shipment_note", "Romaneio de envio"
        SERVICE_REMINDER = "service_reminder", "Lembrete de serviço"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="internal_notifications",
        null=True,
        blank=True,
    )
    recipient_company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="internal_notifications",
        null=True,
        blank=True,
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="created_internal_notifications",
        null=True,
        blank=True,
    )
    audience = models.CharField(
        max_length=30,
        choices=Audience.choices,
        default=Audience.INTERNAL_ADMIN,
        db_index=True,
    )
    notification_type = models.CharField(max_length=50, choices=NotificationType.choices)
    title = models.CharField(max_length=180)
    message = models.TextField()
    target_url = models.CharField(max_length=500, blank=True, default="")
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    company_acknowledged = models.BooleanField(default=False)
    company_acknowledged_at = models.DateTimeField(null=True, blank=True)
    company_acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="company_acknowledged_notifications",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recipient_user", "is_read", "-created_at"]),
            models.Index(fields=["recipient_company", "is_read", "-created_at"]),
            models.Index(fields=["notification_type", "-created_at"]),
            models.Index(fields=["company_acknowledged", "-created_at"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"{self.get_notification_type_display()} - {self.title}"


class ActivityReportRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pendente"
        RESPONDED = "RESPONDED", "Respondida"
        REVIEWED = "REVIEWED", "Revisada"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="activity_report_requests",
    )
    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="activity_report_requests",
        null=False,
        blank=False,
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="activity_report_requests",
        null=True,
        blank=True,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_activity_report_requests",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_activity_report_requests",
        null=True,
        blank=True,
    )
    response_report = models.ForeignKey(
        "ServiceReport",
        on_delete=models.SET_NULL,
        related_name="linked_activity_report_requests",
        null=True,
        blank=True,
    )

    date_from = models.DateField(null=True, blank=True)
    date_to = models.DateField(null=True, blank=True)
    subject = models.CharField(max_length=160, blank=True, default="")
    instruction = models.TextField(blank=True, default="")
    message = models.TextField(blank=True, default="")
    response_text = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )

    is_answered = models.BooleanField(default=False)
    requested_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at"]

    def clean(self):
        errors = {}
        if not self.employee_id:
            errors["employee"] = "Solicitação precisa de um prestador válido."
        if not self.company_id:
            errors["company"] = "Solicitação precisa de uma empresa válida."
        if self.employee_id and self.company_id and not Employee.objects.filter(
            id=self.employee_id,
            company_id=self.company_id,
        ).exists():
            errors["employee"] = "O prestador da solicitação precisa pertencer à empresa."
        if self.contract_id:
            contract = Contract.objects.select_related("employee", "company").filter(id=self.contract_id).first()
            if not contract:
                errors["contract"] = "Cliente informado não existe."
            else:
                if self.company_id and contract.company_id != self.company_id:
                    errors["company"] = "Empresa da solicitação difere da empresa do cliente."
                if self.employee_id and contract.employee_id != self.employee_id:
                    errors["employee"] = "Profissional da solicitação difere do profissional do cliente."
        if self.date_from and self.date_to and self.date_from > self.date_to:
            errors["date_to"] = "Data final não pode ser anterior à data inicial."
        if self.status in {self.Status.RESPONDED, self.Status.REVIEWED} and not self.response_report_id:
            errors["response_report"] = "Solicitação respondida precisa de relatório ligado a ela."
        if self.status == self.Status.REVIEWED and not self.reviewed_by_id:
            errors["reviewed_by"] = "Solicitação revisada precisa de usuário revisor."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.subject and self.message:
            self.subject = (self.message[:157] + "...") if len(self.message) > 160 else self.message
        if not self.instruction and self.message:
            self.instruction = self.message

        self.is_answered = self.status in {self.Status.RESPONDED, self.Status.REVIEWED}
        if self.status == self.Status.PENDING:
            self.responded_at = None
            self.reviewed_at = None
            self.reviewed_by = None
        elif self.status in {self.Status.RESPONDED, self.Status.REVIEWED} and not self.responded_at:
            self.responded_at = timezone.now()
        if self.status == self.Status.REVIEWED and not self.reviewed_at:
            self.reviewed_at = timezone.now()

        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"ActivityReportRequest<{self.id}> {self.company.name} -> {self.employee.full_name}"


class ServiceReport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Rascunho"
        SENT = "SENT", "Enviado"
        VIEWED = "VIEWED", "Visualizado"
        REVIEWED = "REVIEWED", "Conferido"
        DIVERGENT = "DIVERGENT", "Com divergência"
        PAID = "PAID", "Conferido pelo cliente"  # legado: valor gravado continua PAID
        CANCELED = "CANCELED", "Cancelado"

    class ConferenceStatus(models.TextChoices):
        PENDING = "PENDING", "Aguardando conferência"
        VIEWED = "VIEWED", "Visualizado"
        REVIEWED = "REVIEWED", "Conferido"
        DIVERGENT = "DIVERGENT", "Com divergência"
        REVOKED = "REVOKED", "Link revogado"
        EXPIRED = "EXPIRED", "Link expirado"

    class PaymentStatus(models.TextChoices):
        PENDING = "pending", "Pendente"
        PAID = "paid", "Conferido pelo cliente"  # legado: valor gravado continua paid

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="service_reports",
    )
    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="service_reports",
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        related_name="service_reports",
    )

    report_date = models.DateField(default=timezone.localdate)
    date_from = models.DateField(null=True, blank=True)
    date_to = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    summary_payload = models.JSONField(default=dict, blank=True)
    conference_token = models.UUIDField(null=True, blank=True, unique=True)
    conference_link_created_at = models.DateTimeField(null=True, blank=True)
    conference_first_viewed_at = models.DateTimeField(null=True, blank=True)
    conference_reviewed_at = models.DateTimeField(null=True, blank=True)
    conference_comment = models.TextField(blank=True, default="")
    conference_final_status = models.CharField(
        max_length=20,
        choices=ConferenceStatus.choices,
        default=ConferenceStatus.PENDING,
    )
    conference_revoked_at = models.DateTimeField(null=True, blank=True)
    conference_expires_at = models.DateTimeField(null=True, blank=True)
    whatsapp_sent_attempted_at = models.DateTimeField(null=True, blank=True)
    payment_status = models.CharField(max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.PENDING)
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_note = models.TextField(blank=True, default="")
    # Cancelamento pelo prestador (ex.: cliente contestou): libera os dias do
    # periodo para edicao. O relatorio nao e apagado - fica no historico.
    canceled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-report_date", "-created_at"]
        indexes = [
            models.Index(fields=["company", "report_date"]),
            models.Index(fields=["employee", "report_date"]),
            models.Index(fields=["contract", "report_date"]),
            models.Index(fields=["employee", "status", "report_date"]),
            models.Index(fields=["conference_token"]),
        ]

    def clean(self):
        errors = {}
        if not self.company_id:
            errors["company"] = "Relatório precisa de uma empresa válida."
        if not self.employee_id:
            errors["employee"] = "Relatório precisa de um profissional válido."
        if not self.contract_id:
            errors["contract"] = "Relatório precisa de um cliente válido."

        if self.contract_id:
            contract = Contract.objects.select_related("employee", "company").filter(id=self.contract_id).first()
            if not contract:
                errors["contract"] = "Cliente informado não existe."
            else:
                if self.company_id and contract.company_id != self.company_id:
                    errors["company"] = "Empresa do relatório difere da empresa do cliente."
                if self.employee_id and contract.employee_id != self.employee_id:
                    errors["employee"] = "Profissional do relatório difere do profissional do cliente."
                if self.company_id and self.employee_id and contract.employee.company_id != self.company_id:
                    errors["employee"] = "Profissional informado não pertence à empresa."

        if self.date_from and self.date_to and self.date_from > self.date_to:
            errors["date_to"] = "Data final não pode ser anterior à data inicial."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    @property
    def conference_is_expired(self):
        return bool(self.conference_expires_at and self.conference_expires_at <= timezone.now())

    @property
    def conference_is_revoked(self):
        return bool(self.conference_revoked_at)

    @property
    def conference_is_accessible(self):
        return bool(self.conference_token and not self.conference_is_revoked and not self.conference_is_expired)

    def ensure_conference_link(self, expires_at=None):
        if not self.conference_token or self.conference_is_revoked or self.conference_is_expired:
            self.conference_token = uuid.uuid4()
            self.conference_first_viewed_at = None
            self.conference_reviewed_at = None
            self.conference_comment = ""
        self.conference_link_created_at = timezone.now()
        self.conference_revoked_at = None
        self.conference_expires_at = expires_at
        self.conference_final_status = self.ConferenceStatus.PENDING
        if self.status == self.Status.DRAFT:
            self.status = self.Status.SENT

    @property
    def can_be_canceled(self):
        return self.status != self.Status.CANCELED and self.status != self.Status.PAID and (
            self.payment_status != self.PaymentStatus.PAID
        )

    def cancel(self, reason=""):
        """Cancela o relatorio: libera os dias e desativa o link publico."""
        now = timezone.now()
        self.status = self.Status.CANCELED
        self.canceled_at = now
        self.cancel_reason = (reason or "").strip()[:255]
        if self.conference_token and not self.conference_revoked_at:
            self.conference_revoked_at = now
            self.conference_final_status = self.ConferenceStatus.REVOKED

    def revoke_conference_link(self):
        self.conference_revoked_at = timezone.now()
        self.conference_final_status = self.ConferenceStatus.REVOKED

    def __str__(self):
        return f"ServiceReport<{self.id}> {self.report_date:%d/%m/%Y} {self.title}"



class DayOff(models.Model):
    """Dia sem trabalho marcado pelo prestador (folga ou feriado): aparece no Historico e no fechamento,
    para o cliente entender por que nao ha horas naquele dia. Vale para todos os clientes."""

    class Kind(models.TextChoices):
        FOLGA = "FOLGA", "Folga"
        FERIADO = "FERIADO", "Feriado"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="days_off")
    date = models.DateField("Dia")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.FOLGA)
    note = models.CharField("Observação", max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date"]
        constraints = [models.UniqueConstraint(fields=["owner", "date"], name="one_day_off_per_date")]

    def __str__(self):
        return f"{self.get_kind_display()} {self.date:%d/%m/%Y}"

    @property
    def label(self):
        return f"{self.get_kind_display()}" + (f" · {self.note}" if self.note else "")


class OfflineReceipt(models.Model):
    """Recibo de cada acao feita sem internet e ja aplicada (Offline 2.0, etapa 3).

    O aparelho manda cada acao com um client_ref unico. Se a mesma acao chegar de novo
    (internet caiu no meio do envio), o recibo mostra que ja foi feita e nada duplica.
    object_id guarda o que foi criado (ex.: cliente novo) para outras acoes da fila
    apontarem para ele antes mesmo de existir no servidor.
    """

    client_ref = models.UUIDField(primary_key=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="offline_receipts")
    kind = models.CharField(max_length=30)
    object_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["owner", "kind"])]

    def __str__(self):
        return f"{self.kind} {self.client_ref}"
