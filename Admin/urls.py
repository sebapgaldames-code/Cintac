from django.urls import path
from . import views

app_name = "access"

urlpatterns = [
    path("", views.panel, name="admin_dashboard"),
    path("cotizaciones/", views.quote_history, name="quote_history"),
]
