from datetime import datetime, time, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from core.audit import log_sensitive_action
from etudiants.forms import PeriodeForm
from etudiants.views import _periode as lire_periode
from members.models import Member
from smartclub.access_control import POS_CASHIER_ROLES, PROMO_ROLES
from smartclub.decorators import module_required, role_required
from subscriptions.models import SubscriptionPlan

from . import services
from .forms import CodePromoForm, PartenaireForm
from .models import CodePromo, Partenaire, UtilisationCode

NAV = {"nav_active": "abonnements", "nav_sub": "parrainage"}
VENTES_AFFICHEES = 200


@login_required
@module_required("SUBSCRIPTIONS")
@role_required(PROMO_ROLES)
def codes_view(request):
    codes = list(
        CodePromo.objects.filter(gym=request.gym)
        .select_related("partenaire")
        .prefetch_related("formules")
        .annotate(
            nb=Count(
                "utilisations",
                filter=Q(utilisations__subscription__cancelled_at__isnull=True),
                distinct=True,
            )
        )
    )
    for code in codes:
        code.etat, code.couleur = services.etat(code, code.nb)
    return render(request, "parrainage/codes.html", {**NAV, "onglet": "codes", "codes": codes})


@login_required
@module_required("SUBSCRIPTIONS")
@role_required(PROMO_ROLES)
def code_view(request, code_id=None):
    code = get_object_or_404(CodePromo, pk=code_id, gym=request.gym) if code_id else None
    if request.method == "POST":
        form = CodePromoForm(request.POST, instance=code, gym=request.gym)
        if form.is_valid():
            if code is None:
                form.instance.created_by = request.user
            enregistre = form.save()
            log_sensitive_action(
                request,
                "promo.code_updated" if code_id else "promo.code_created",
                "CodePromo",
                enregistre.code,
                metadata={
                    "code_id": enregistre.pk,
                    "reduction": enregistre.reduction_affichee,
                    "partenaire": str(enregistre.partenaire or ""),
                },
            )
            messages.success(request, f"Code {enregistre.code} enregistré.")
            return redirect("parrainage:codes")
    else:
        initial = {}
        if not code_id and (request.GET.get("coach") or "").isdigit():
            initial["partenaire"] = request.GET["coach"]
        form = CodePromoForm(instance=code, gym=request.gym, initial=initial)
    return render(
        request,
        "parrainage/code_form.html",
        {**NAV, "onglet": "codes", "form": form, "existant": bool(code_id)},
    )


@login_required
@module_required("SUBSCRIPTIONS")
@role_required(PROMO_ROLES)
@require_POST
def basculer_view(request, code_id):
    code = get_object_or_404(CodePromo, pk=code_id, gym=request.gym)
    code.est_actif = not code.est_actif
    code.save(update_fields=["est_actif"])
    log_sensitive_action(
        request,
        "promo.code_enabled" if code.est_actif else "promo.code_disabled",
        "CodePromo",
        code.code,
        metadata={"code_id": code.pk},
    )
    messages.success(
        request, f"Code {code.code} {'réactivé' if code.est_actif else 'désactivé'}."
    )
    return redirect("parrainage:codes")


@login_required
@module_required("SUBSCRIPTIONS")
@role_required(PROMO_ROLES)
def suivi_view(request):
    """Ce que chaque coach, et la salle elle-meme, ont amene sur une periode."""
    choix, debut, fin = lire_periode(request, timezone.localdate())
    fuseau = timezone.get_current_timezone()
    utilisations = list(
        UtilisationCode.objects.filter(
            gym=request.gym,
            created_at__gte=timezone.make_aware(datetime.combine(debut, time.min), fuseau),
            created_at__lt=timezone.make_aware(
                datetime.combine(fin + timedelta(days=1), time.min), fuseau
            ),
        ).select_related("code__partenaire", "member", "subscription__plan")
    )
    encaisse = services.encaisse_par_abonnement([u.subscription_id for u in utilisations])

    def ligne(partenaire=None):
        return {
            "partenaire": partenaire, "ventes": 0, "clients": set(),
            "reduction": services.ZERO, "encaisse": services.ZERO,
        }

    lignes = {p.pk: ligne(p) for p in Partenaire.objects.filter(gym=request.gym)}
    salle = ligne()
    for u in utilisations:
        u.encaisse = encaisse.get(u.subscription_id, services.ZERO)
        u.annulee = u.subscription.is_cancelled
        # Une vente annulee reste visible dans le detail, sans etre comptee.
        if u.annulee:
            continue
        cible = lignes.get(u.code.partenaire_id, salle)
        cible["ventes"] += 1
        cible["clients"].add(u.member_id)
        cible["reduction"] += u.reduction_usd
        cible["encaisse"] += u.encaisse

    return render(
        request,
        "parrainage/suivi.html",
        {
            **NAV,
            "onglet": "suivi",
            "lignes": sorted(lignes.values(), key=lambda l: -l["ventes"]) + [salle],
            "ventes": utilisations[:VENTES_AFFICHEES],
            "nb_ventes": len(utilisations),
            "debut": debut,
            "fin": fin,
            "choix_periode": choix,
            "periodes": PeriodeForm.PRESETS,
        },
    )


@login_required
@module_required("SUBSCRIPTIONS")
@role_required(PROMO_ROLES)
def partenaire_view(request, partenaire_id=None):
    partenaire = (
        get_object_or_404(Partenaire, pk=partenaire_id, gym=request.gym)
        if partenaire_id else None
    )
    form = PartenaireForm(request.POST or None, instance=partenaire, gym=request.gym)
    if request.method == "POST" and form.is_valid():
        enregistre = form.save()
        log_sensitive_action(
            request,
            "promo.partner_updated" if partenaire_id else "promo.partner_created",
            "Partenaire",
            enregistre.nom,
            metadata={"partenaire_id": enregistre.pk},
        )
        messages.success(request, f"{enregistre.nom} enregistré.")
        return redirect("parrainage:suivi")
    return render(
        request,
        "parrainage/partenaire_form.html",
        {**NAV, "onglet": "suivi", "form": form, "existant": bool(partenaire_id)},
    )


@login_required
@role_required(POS_CASHIER_ROLES)
@module_required("POS")
@require_GET
def verifier_view(request):
    """Apercu pour la caisse. La vente refait la meme verification."""
    member = Member.objects.filter(
        gym=request.gym, is_active=True, pk=_entier(request.GET.get("member"))
    ).first()
    plan = SubscriptionPlan.objects.filter(
        gym=request.gym, pk=_entier(request.GET.get("plan"))
    ).first()
    if member is None or plan is None:
        return JsonResponse(
            {"ok": False, "message": "Choisissez d'abord le client et la formule."}
        )
    try:
        remise = services.verifier(
            gym=request.gym, member=member, plan=plan, code=request.GET.get("code")
        )
    except ValidationError as exc:
        return JsonResponse({"ok": False, "message": exc.messages[0]})
    origine = remise.code.partenaire.nom if remise.code.partenaire else "la salle"
    return JsonResponse(
        {
            "ok": True,
            "code": remise.code.code,
            "reduction_usd": str(remise.reduction),
            "message": (
                f"{remise.code.code} ({origine}) : {remise.code.reduction_affichee}, "
                f"{remise.prix} USD au lieu de {remise.prix_normal} USD."
            ),
        }
    )


def _entier(valeur):
    return int(valeur) if (valeur or "").isascii() and (valeur or "").isdigit() else 0
