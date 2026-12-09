from django.urls import path

from . import views

app_name = "etudiants"

urlpatterns = [
    path("", views.liste_view, name="liste"),
    path("statistiques/", views.statistiques_view, name="statistiques"),
    path("reglages/", views.reglages_view, name="reglages"),
    path("rattacher/<int:member_id>/", views.rattacher_view, name="rattacher"),
    path("carte-verifiee/<int:profil_id>/", views.verifier_carte_view, name="verifier_carte"),
]
