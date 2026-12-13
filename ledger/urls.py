from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("accounts/", views.account_list, name="accounts"),
    path("accounts/<str:code>/", views.account_detail, name="account-detail"),
    path("entries/", views.entry_list, name="entries"),
    path("entries/<int:pk>/", views.entry_detail, name="entry-detail"),
    path("entries/<int:pk>/reverse/", views.entry_reverse, name="entry-reverse"),
    path("reports/trial-balance/", views.report_trial_balance, name="report-tb"),
    path("reports/income-statement/", views.report_income_statement, name="report-pl"),
    path("reports/balance-sheet/", views.report_balance_sheet, name="report-bs"),
    path("periods/", views.periods, name="periods"),
    path("audit/", views.audit_log, name="audit"),
]
