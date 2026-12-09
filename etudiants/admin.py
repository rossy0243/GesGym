from django.contrib import admin

from .models import FormuleEtudiant, ProfilEtudiant, ReglageEtudiant, Universite


@admin.register(Universite)
class UniversiteAdmin(admin.ModelAdmin):
    list_display = ("nom", "sigle", "gym", "est_active")
    list_filter = ("gym", "est_active")
    search_fields = ("nom", "sigle")


@admin.register(FormuleEtudiant)
class FormuleEtudiantAdmin(admin.ModelAdmin):
    list_display = ("plan", "gym", "created_at")
    list_filter = ("gym",)


@admin.register(ProfilEtudiant)
class ProfilEtudiantAdmin(admin.ModelAdmin):
    list_display = ("member", "universite", "gym", "carte_verifiee_le")
    list_filter = ("gym", "universite")
    search_fields = ("member__first_name", "member__last_name", "member__phone")
    raw_id_fields = ("member",)


@admin.register(ReglageEtudiant)
class ReglageEtudiantAdmin(admin.ModelAdmin):
    list_display = ("gym", "carte_obligatoire", "updated_at")
