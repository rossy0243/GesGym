from django.urls import path

from . import views

app_name = "parrainage"

urlpatterns = [
    path("", views.codes_view, name="codes"),
    path("codes/nouveau/", views.code_view, name="code_nouveau"),
    path("codes/<int:code_id>/", views.code_view, name="code_modifier"),
    path("codes/<int:code_id>/basculer/", views.basculer_view, name="code_basculer"),
    path("coachs/", views.suivi_view, name="suivi"),
    path("coachs/nouveau/", views.partenaire_view, name="partenaire_nouveau"),
    path("coachs/<int:partenaire_id>/", views.partenaire_view, name="partenaire_modifier"),
    path("verifier/", views.verifier_view, name="verifier"),
]
