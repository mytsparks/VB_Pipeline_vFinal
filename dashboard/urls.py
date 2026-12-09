from django.urls import path

from dashboard import views

app_name = "dashboard"
urlpatterns = [
    path("", views.index, name="index"),
    path("status", views.status_fragment, name="status"),
    path("run-now", views.run_now, name="run_now"),
    path("schedule", views.save_schedule, name="schedule"),
    path("writes", views.writes, name="writes"),
    path("approve/<int:match_id>", views.approve_invoice, name="approve"),
    path("connections", views.connection_check, name="connections"),
    path("healthz", views.health, name="health"),
]
