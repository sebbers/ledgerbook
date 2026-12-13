from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import api

router = DefaultRouter()
router.register("accounts", api.AccountViewSet, basename="account")
router.register("entries", api.EntryViewSet, basename="entry")
router.register("periods", api.PeriodViewSet, basename="period")
router.register("audit-events", api.AuditEventViewSet, basename="audit-event")

urlpatterns = [
    path("reports/trial-balance/", api.trial_balance_view, name="api-trial-balance"),
    path("reports/income-statement/", api.income_statement_view, name="api-income-statement"),
    path("reports/balance-sheet/", api.balance_sheet_view, name="api-balance-sheet"),
    path("", include(router.urls)),
]
