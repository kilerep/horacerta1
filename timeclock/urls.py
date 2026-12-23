from django.urls import path
from . import import_views, views

urlpatterns = [
    path("me/", views.employee_dashboard, name="employee_dashboard"),
    path("me/manual-punches/", views.create_manual_punches, name="create_manual_punches"),
    path("me/export/", views.export_default, name="export_default"),
    path("me/export/csv/", views.export_csv, name="export_csv"),
    path("me/export/xlsx/", views.export_xlsx, name="export_xlsx"),
    path("me/export/pdf/", views.export_pdf, name="export_pdf"),
    path("me/importar-horarios/", import_views.hour_import_start, name="hour_import_start"),
    path("me/importar-horarios/planilha-modelo/", import_views.hour_import_template, name="hour_import_template"),
    path("me/importar-horarios/<uuid:import_id>/", import_views.hour_import_preview, name="hour_import_preview"),
    path("me/importar-horarios/<uuid:import_id>/desfazer/", import_views.hour_import_undo, name="hour_import_undo"),
]
