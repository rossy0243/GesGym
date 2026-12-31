from django.contrib import admin

from .models import CodePromo, Partenaire, UtilisationCode


@admin.register(Partenaire)
class PartenaireAdmin(admin.ModelAdmin):
    list_display = ("nom", "telephone", "gym")
    list_filter = ("gym",)
    search_fields = ("nom", "telephone")


@admin.register(CodePromo)
class CodePromoAdmin(admin.ModelAdmin):
    list_display = ("code", "gym", "partenaire", "type_reduction", "valeur", "debut", "fin", "est_actif")
    list_filter = ("gym", "est_actif")
    search_fields = ("code", "libelle")


@admin.register(UtilisationCode)
class UtilisationCodeAdmin(admin.ModelAdmin):
    list_display = ("code", "member", "reduction_usd", "gym", "created_at")
    list_filter = ("gym",)
    raw_id_fields = ("member", "subscription", "payment")
