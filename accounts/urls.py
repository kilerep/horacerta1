from django.contrib.auth import views as auth_views
from django.urls import path, re_path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path("signup/", views.signup, name="signup"),
    path("cadastro/", views.signup_mei, name="signup_mei"),
    path("conta/email/", views.change_email, name="change_email"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path(
        "password-reset/",
        views.RenderAwarePasswordResetView.as_view(
            template_name="registration/password_reset_form.html",
            email_template_name="registration/password_reset_email.txt",
            html_email_template_name="registration/password_reset_email.html",
            subject_template_name="registration/password_reset_subject.txt",
        ),
        name="password_reset",
    ),
    path(
        "password-reset/done/",
        auth_views.PasswordResetDoneView.as_view(
            template_name="registration/password_reset_done.html",
        ),
        name="password_reset_done",
    ),
    path(
        "reset/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="registration/password_reset_confirm.html",
        ),
        name="password_reset_confirm",
    ),
    path(
        "reset/done/",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="registration/password_reset_complete.html",
        ),
        name="password_reset_complete",
    ),

    path("interno/", views.internal_dashboard, name="internal_dashboard"),
    path("interno/funil/", views.internal_funnel, name="internal_funnel"),
    path("interno/email/", views.internal_email, name="internal_email"),
    path("interno/saude/", views.internal_health, name="internal_health"),
    path("interno/empresas/", views.internal_companies, name="internal_companies"),
    path("interno/empresas/<uuid:company_id>/", views.internal_company_detail, name="internal_company_detail"),
    path("interno/funcionarios/", views.internal_employees, name="internal_employees"),
    path("interno/funcionarios/<uuid:employee_id>/", views.internal_employee_detail, name="internal_employee_detail"),
    path("interno/registros/", views.internal_punches, name="internal_punches"),
    path("interno/registros/<uuid:punch_id>/", views.internal_punch_detail, name="internal_punch_detail"),
    path("interno/solicitacoes/", views.internal_correction_requests, name="internal_correction_requests"),
    path("interno/solicitacoes/<uuid:request_id>/", views.internal_correction_request_detail, name="internal_correction_request_detail"),
    path("interno/auditoria/", views.internal_audit, name="internal_audit"),
    path("interno/alteracoes-horarios/", views.internal_workday_changes, name="internal_workday_changes"),
    path("interno/notificacoes/", views.internal_notifications, name="internal_notifications"),
    path("interno/correcoes/", views.internal_correction_requests, name="internal_corrections"),
    path("", views.dashboard),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("dashboard/funcionario/", views.dashboard_employee, name="dashboard_employee"),
    # Area de empresa removida (out/2026): o HoraCerta e so para prestadores. Endereços antigos
    # (favoritos, links em e-mails) levam para o inicio, que manda cada um para a tela certa.
    re_path(r"^empresa(?:/.*)?$", RedirectView.as_view(pattern_name="dashboard", permanent=False)),
    re_path(r"^dashboard/(?:profile|history)/$", RedirectView.as_view(pattern_name="dashboard", permanent=False)),

    path("me/painel/", views.mei_panel, name="mei_panel"),
    path("me/tour/dispensar/", views.mei_dismiss_tour, name="mei_dismiss_tour"),
    path("me/profile/", views.mei_profile, name="mei_profile"),
    path("me/historico/", views.mei_history, name="mei_history"),
    path("me/folgas/", views.mei_day_off, name="mei_day_off"),
    path("me/editar-horarios-hoje/", views.mei_edit_today_punches, name="mei_edit_today_punches"),
    path("me/reportar-problema-horario/", views.mei_punch_correction_request, name="mei_punch_correction_request"),
    re_path(r"^me/reportar-problema-ponto/$", RedirectView.as_view(pattern_name="mei_punch_correction_request", permanent=True)),
    path("me/notificacoes/", views.mei_notifications, name="mei_notifications"),
    path("me/notificacoes/acao/", views.mei_notifications_bulk_action, name="mei_notifications_bulk_action"),
    path("me/notificacoes/<uuid:notification_id>/acao/", views.mei_notification_action, name="mei_notification_action"),
    path("me/exportar/", views.mei_export, name="mei_export"),
    path("me/contract/", views.mei_contract, name="mei_contract_en"),
    path("me/contrato/", views.mei_contract, name="mei_contract"),
    path("me/clientes/novo/", views.mei_client_create, name="mei_client_create"),
    path("me/clientes/<uuid:contract_id>/editar/", views.mei_client_edit, name="mei_client_edit"),
    path("me/clientes/<uuid:contract_id>/excluir/", views.mei_client_delete, name="mei_client_delete"),
    path("me/clientes/<uuid:contract_id>/relatorio-servico/", views.mei_service_report_prepare, name="mei_service_report_prepare"),
    path("me/clients/new/", views.mei_client_create, name="mei_client_create_en"),
    path("me/clients/<uuid:contract_id>/edit/", views.mei_client_edit, name="mei_client_edit_en"),
    path("me/relatorios/", views.mei_reports, name="mei_reports"),
    path("me/relatorios/<uuid:report_id>/", views.mei_service_report_detail, name="mei_service_report_detail"),
    path("me/relatorios/<uuid:report_id>/whatsapp/", views.mei_service_report_whatsapp, name="mei_service_report_whatsapp"),
    path("me/relatorios/<uuid:report_id>/pdf/", views.mei_service_report_pdf, name="mei_service_report_pdf"),
    path(
        "me/relatorios/solicitacoes/<uuid:request_id>/",
        views.mei_service_report_request_detail,
        name="mei_service_report_request_detail",
    ),
    path("conferencia/relatorio/<uuid:token>/", views.public_service_report_conference, name="public_service_report_conference"),
    path("conferencia/relatorio/<uuid:token>/responder/", views.public_service_report_respond, name="public_service_report_respond"),
    path("conferencia/relatorio/<uuid:token>/pdf/", views.public_service_report_pdf, name="public_service_report_pdf"),
    path("conferencia/relatorio/<uuid:token>/excel/", views.public_service_report_xlsx, name="public_service_report_xlsx"),

    path("help/", views.help_view, name="help"),
    path("terms/", views.terms_view, name="terms"),
    path("privacy/", views.privacy_view, name="privacy"),
    # Avaliacao para empresas saiu (so prestadores usam o HoraCerta): endereco antigo leva ao cadastro.
    path("avaliacao/", RedirectView.as_view(pattern_name="signup_mei", permanent=True), name="public_evaluation"),
    path("avaliacao/proximo-passo/", RedirectView.as_view(pattern_name="signup_mei", permanent=True),
         name="public_evaluation_next_step"),
]
