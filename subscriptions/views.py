from datetime import timedelta
from itertools import zip_longest

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from core.audit import log_sensitive_action
from pos.services import record_subscription_payment
from smartclub.access_control import (
    ACCESS_ROLES,
    SETTINGS_ORGANIZATION_ROLES,
    SUBSCRIPTION_ROLES,
    has_role,
)
from smartclub.decorators import module_required

from etudiants import services as etudiants_services
from subscriptions import avantages
from products.models import Product
from members.models import Member
from . import annulations, corrections
from .forms import MemberSubscriptionForm, SubscriptionOfferForm, SubscriptionPlanForm
from .models import BenefitMovement, MemberSubscription, SubscriptionCorrection, SubscriptionOffer, SubscriptionPlan
from .services import (
    bulk_pause_subscriptions,
    bulk_resume_subscriptions,
    pausable_subscriptions,
    resumable_subscriptions,
)
from smartclub.navigation import rester_sur_la_page

logger = logging.getLogger("subscriptions")


PLAN_MANAGEMENT_ROLES = SUBSCRIPTION_ROLES
SUBSCRIPTION_MANAGEMENT_ROLES = SUBSCRIPTION_ROLES


def _require_gym_role(request, allowed_roles):
    if not getattr(request, "gym", None):
        raise PermissionDenied

    if not has_role(request, allowed_roles):
        raise PermissionDenied


def _wants_json(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _plan_list_context(request, form=None):
    today = timezone.now().date()
    active_subscriptions = MemberSubscription.objects.filter(
        gym=request.gym,
        is_active=True,
        start_date__lte=today,
        end_date__gte=today,
        is_paused=False,
    )
    plans = SubscriptionPlan.objects.filter(gym=request.gym).prefetch_related("offers").annotate(
        active_members_count=Count(
            "subscriptions",
            filter=Q(
                subscriptions__gym=request.gym,
                subscriptions__is_active=True,
                subscriptions__start_date__lte=today,
                subscriptions__end_date__gte=today,
                subscriptions__is_paused=False,
            ),
            distinct=True,
        ),
        total_sales_count=Count(
            "subscriptions",
            filter=Q(subscriptions__gym=request.gym),
            distinct=True,
        ),
    ).order_by("-is_active", "name")
    top_sales_count = max((plan.total_sales_count for plan in plans), default=0)

    return {
        "plans": plans,
        "form": form or SubscriptionPlanForm(gym=request.gym),
        "offer_form": SubscriptionOfferForm(gym=request.gym, prefix="offer"),
        "offers_catalog": SubscriptionOffer.objects.filter(gym=request.gym)
        .prefetch_related("items__product")
        .order_by("-is_active", "name"),
        # Les articles qu'une offre peut remettre avec une formule.
        "produits_stock": Product.objects.filter(gym=request.gym, is_active=True).order_by("name"),
        "top_sales_count": top_sales_count,
        "active_plans_count": plans.filter(is_active=True).count(),
        "active_subscriptions_count": active_subscriptions.count(),
        "auto_renew_count": active_subscriptions.filter(auto_renew=True).count(),
        "expiring_7_count": active_subscriptions.filter(end_date__lte=today + timedelta(days=7)).count(),
        "expiring_30_count": active_subscriptions.filter(end_date__lte=today + timedelta(days=30)).count(),
        "expired_active_count": MemberSubscription.objects.filter(
            gym=request.gym,
            is_active=True,
            end_date__lt=today,
        ).count(),
        "upcoming_renewals": active_subscriptions.select_related("member", "plan").order_by("end_date")[:10],
    }


@login_required
@module_required("SUBSCRIPTIONS")
def plan_list(request):
    _require_gym_role(request, PLAN_MANAGEMENT_ROLES)
    return render(request, "subscriptions/subscription_plan_list.html", _plan_list_context(request))


@login_required
@module_required("SUBSCRIPTIONS")
def create_plan(request):
    _require_gym_role(request, PLAN_MANAGEMENT_ROLES)

    if request.method == "POST":
        form = SubscriptionPlanForm(request.POST, gym=request.gym)
        if form.is_valid():
            plan = form.save(commit=False)
            plan.gym = request.gym
            try:
                plan.save()
                form.save_m2m()
                log_sensitive_action(
                    request,
                    "subscription.plan_created",
                    "SubscriptionPlan",
                    plan.name,
                    metadata={"plan_id": plan.id, "price": str(plan.price)},
                )
            except IntegrityError as exc:
                logger.warning(
                    "Création de formule refusée par la base | salle=%s | "
                    "nom=%r | cause=%s",
                    getattr(request.gym, "id", None),
                    form.cleaned_data.get("name"),
                    exc,
                )
                if _wants_json(request):
                    return JsonResponse(
                        {
                            "success": False,
                            "errors": {"name": [
                                "La base a refusé ce nom : une formule "
                                "l'utilise déjà dans cette salle. Rechargez la "
                                "page, elle a peut-être été créée entre-temps."
                            ]},
                        },
                        status=400,
                    )
                # Formulation distincte de celle du formulaire : les deux
                # chemins ne disaient pas un mot de difference, et rien ne
                # permettait de savoir lequel avait refuse.
                messages.error(
                    request,
                    "La base a refusé ce nom : une formule l'utilise déjà dans "
                    "cette salle. Rechargez la page, elle a peut-être été créée "
                    "entre-temps.",
                )
                return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

            messages.success(request, "Formule créée avec succès.")
            if _wants_json(request):
                return JsonResponse({"success": True, "message": "Formule créée avec succès."})
            return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

        if _wants_json(request):
            return JsonResponse({"success": False, "errors": form.errors}, status=400)
    else:
        form = SubscriptionPlanForm(gym=request.gym)

    return render(request, "subscriptions/subscription_plan_list.html", _plan_list_context(request, form=form))


@login_required
@module_required("SUBSCRIPTIONS")
def edit_plan(request, plan_id):
    _require_gym_role(request, PLAN_MANAGEMENT_ROLES)
    plan = get_object_or_404(SubscriptionPlan, id=plan_id, gym=request.gym)

    if request.method == "POST":
        form = SubscriptionPlanForm(request.POST, instance=plan, gym=request.gym)
        if form.is_valid():
            try:
                form.save()
                log_sensitive_action(
                    request,
                    "subscription.plan_updated",
                    "SubscriptionPlan",
                    plan.name,
                    metadata={"plan_id": plan.id},
                )
                return JsonResponse({"success": True, "message": "Formule modifiée avec succès."})
            except IntegrityError as exc:
                logger.warning(
                    "Modification de formule refusée par la base | formule=%s "
                    "| cause=%s", plan.id, exc,
                )
                return JsonResponse(
                    {
                        "success": False,
                        "errors": {"name": [
                            "La base a refusé ce nom : une autre formule "
                            "l'utilise déjà dans cette salle."
                        ]},
                    },
                    status=400,
                )

        return JsonResponse({"success": False, "errors": form.errors}, status=400)

    return JsonResponse(
        {
            "id": plan.id,
            "name": plan.name,
            "duration_days": plan.duration_days,
            "price": float(plan.price),
            "description": plan.description or "",
            "guest_invites_per_month": plan.guest_invites_per_month,
            "guest_sessions_per_invite": plan.guest_sessions_per_invite,
            "offer_ids": list(plan.offers.values_list("id", flat=True)),
            "coaching_mode": plan.coaching_mode,
            "coaching_level": plan.coaching_level,
            "is_active": plan.is_active,
        }
    )


@login_required
@require_POST
@module_required("SUBSCRIPTIONS")
def delete_plan(request, plan_id):
    _require_gym_role(request, PLAN_MANAGEMENT_ROLES)
    plan = get_object_or_404(SubscriptionPlan, id=plan_id, gym=request.gym)

    if request.method == "POST":
        has_history = MemberSubscription.objects.filter(gym=request.gym, plan=plan).exists()
        if has_history:
            plan.is_active = False
            plan.save(update_fields=["is_active"])
            log_sensitive_action(
                request,
                "subscription.plan_deactivated",
                "SubscriptionPlan",
                plan.name,
                metadata={"plan_id": plan.id},
            )
            messages.success(request, "Formule désactivée pour conserver l'historique.")
            return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

        plan_name = plan.name
        plan_id_value = plan.id
        plan.delete()
        log_sensitive_action(
            request,
            "subscription.plan_deleted",
            "SubscriptionPlan",
            plan_name,
            metadata={"plan_id": plan_id_value},
        )
        messages.success(request, "Formule supprimée.")
        return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

    return rester_sur_la_page(request, "subscriptions:subscription_plan_list")


@login_required
@module_required("SUBSCRIPTIONS")
def create_offer(request):
    _require_gym_role(request, PLAN_MANAGEMENT_ROLES)

    if request.method != "POST":
        return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

    form = SubscriptionOfferForm(request.POST, gym=request.gym, prefix="offer")
    if form.is_valid():
        try:
            # L'offre et son kit naissent ensemble : un article invalide annule
            # tout, plutot que de laisser une offre sans les articles prevus.
            with transaction.atomic():
                offer = form.save(commit=False)
                offer.gym = request.gym
                offer.save()
                if request.POST.get("kit_present"):
                    avantages.definir_articles(offer, _articles_du_formulaire(request))
        except ValidationError as exc:
            message = exc.messages[0]
            if _wants_json(request):
                return JsonResponse({"success": False, "errors": {"kit": [message]}}, status=400)
            messages.error(request, message)
            return rester_sur_la_page(request, "subscriptions:subscription_plan_list")
        log_sensitive_action(
            request,
            "subscription.offer_created",
            "SubscriptionOffer",
            offer.name,
            metadata={"offer_id": offer.id, "category": offer.category},
        )
        if _wants_json(request):
            return JsonResponse({"success": True, "message": "Offre créée avec succès."})
        messages.success(request, "Offre créée avec succès.")
        return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

    if _wants_json(request):
        return JsonResponse({"success": False, "errors": form.errors}, status=400)
    return render(request, "subscriptions/subscription_plan_list.html", _plan_list_context(request, form=SubscriptionPlanForm(gym=request.gym)))


@login_required
@module_required("SUBSCRIPTIONS")
def edit_offer(request, offer_id):
    _require_gym_role(request, PLAN_MANAGEMENT_ROLES)
    offer = get_object_or_404(SubscriptionOffer, id=offer_id, gym=request.gym)

    if request.method == "POST":
        form = SubscriptionOfferForm(request.POST, instance=offer, gym=request.gym, prefix="offer")
        if form.is_valid():
            try:
                with transaction.atomic():
                    form.save()
                    if request.POST.get("kit_present"):
                        # N'agit que sur les paiements futurs : les soldes deja
                        # credites appartiennent aux membres.
                        avantages.definir_articles(offer, _articles_du_formulaire(request))
            except ValidationError as exc:
                message = exc.messages[0]
                if _wants_json(request):
                    return JsonResponse({"success": False, "errors": {"kit": [message]}}, status=400)
                messages.error(request, message)
                return rester_sur_la_page(request, "subscriptions:subscription_plan_list")
            log_sensitive_action(
                request,
                "subscription.offer_updated",
                "SubscriptionOffer",
                offer.name,
                metadata={"offer_id": offer.id},
            )
            if _wants_json(request):
                return JsonResponse({"success": True, "message": "Offre modifiée avec succès."})
            messages.success(request, "Offre modifiée avec succès.")
            return rester_sur_la_page(request, "subscriptions:subscription_plan_list")

        if _wants_json(request):
            return JsonResponse({"success": False, "errors": form.errors}, status=400)
        return render(request, "subscriptions/subscription_plan_list.html", _plan_list_context(request, form=SubscriptionPlanForm(gym=request.gym)))

    return JsonResponse(
        {
            "id": offer.id,
            "name": offer.name,
            "category": offer.category,
            "description": offer.description or "",
            "grants_individual_coaching": offer.grants_individual_coaching,
            "grants_group_coaching": offer.grants_group_coaching,
            "is_active": offer.is_active,
            "items": [
                {
                    "product_id": article.product_id,
                    "quantity": article.quantity,
                    "frequency": article.frequency,
                }
                for article in offer.items.all()
            ],
        }
    )


@login_required
@module_required("SUBSCRIPTIONS")
def create_subscription(request):
    _require_gym_role(request, SUBSCRIPTION_MANAGEMENT_ROLES)

    # La case de confirmation n'apparait qu'une fois le refus tombe : la
    # proposer d'emblee inviterait a la cocher sans lire.
    periode_close = False

    if request.method == "POST":
        form = MemberSubscriptionForm(request.POST, gym=request.gym)
        if form.is_valid():
            member = form.cleaned_data["member"]
            plan = form.cleaned_data["plan"]
            start_date = form.cleaned_data["start_date"]
            auto_renew = form.cleaned_data["auto_renew"]
            payment_method = form.cleaned_data["payment_method"]
            currency = form.cleaned_data["currency"]

            try:
                # Formule etudiant : l'universite est exigee avant d'encaisser,
                # et le rattachement se fait dans la meme transaction.
                vente_etudiant = etudiants_services.preparer_vente(
                    gym=request.gym,
                    member=member,
                    plan=plan,
                    post=request.POST,
                )
                with transaction.atomic():
                    subscription, payment = record_subscription_payment(
                        gym=request.gym,
                        member=member,
                        plan=plan,
                        currency=currency,
                        method=payment_method,
                        start_date=start_date,
                        auto_renew=auto_renew,
                        confirm_closed_period=form.cleaned_data.get(
                            "confirm_closed_period", False
                        ),
                        created_by=request.user,
                        code_promo=request.POST.get("code_promo", ""),
                    )
                    etudiants_services.appliquer_vente(
                        member=member,
                        preparation=vente_etudiant,
                        par=request.user,
                    )
            except ValidationError as exc:
                # Double-clic : la premiere requete a deja tout enregistre.
                # Le navigateur affiche la reponse de la seconde ; on y montre
                # le meme ecran qu'apres un succes, plutot qu'une erreur qui
                # pousserait a ressaisir.
                if getattr(exc, "code", None) == "doublon_abonnement":
                    messages.info(request, exc.messages[0])
                    return redirect("members:member_list")
                periode_close = getattr(exc, "code", None) == "periode_close"
                form.add_error(None, exc.messages[0] if getattr(exc, "messages", None) else str(exc))
            else:
                log_sensitive_action(
                    request,
                    "subscription.created",
                    "MemberSubscription",
                    f"{subscription.member.first_name} {subscription.member.last_name}".strip(),
                    metadata={
                        "subscription_id": subscription.id,
                        "plan_id": subscription.plan_id,
                        "payment_id": payment.id,
                        "code_promo": request.POST.get("code_promo", ""),
                        "currency": payment.currency,
                        "amount": str(payment.amount),
                    },
                )

                messages.success(
                    request,
                    f"Abonnement enregistré avec succès et paiement POS créé : {payment.amount} {payment.currency}.",
                )

                # Les jours restants de l'abonnement precedent ont ete reportes :
                # l'agent doit pouvoir l'expliquer au membre qui voit une
                # echeance plus lointaine que la duree de la formule.
                # Fin incluse : la periode couvre (fin - debut) + 1 jours.
                carried_over = (
                    subscription.end_date - subscription.start_date
                ).days + 1 - plan.duration_days
                if carried_over > 0:
                    messages.info(
                        request,
                        f"{carried_over} jour(s) restant(s) de l'abonnement précédent "
                        f"ont été reportés. Échéance au "
                        f"{subscription.end_date:%d/%m/%Y}.",
                    )

                # Encaisser ne leve pas la suspension : sans ce rappel, le
                # membre repartirait en pensant pouvoir entrer.
                if member.status == "suspended":
                    messages.warning(
                        request,
                        f"{member.first_name} {member.last_name} est toujours "
                        "suspendu et n'aura pas accès à la salle. Réactivez son "
                        "compte depuis sa fiche membre.",
                    )

                return rester_sur_la_page(request, "members:member_list")
    else:
        form = MemberSubscriptionForm(gym=request.gym)

    formules_etudiant_ids = etudiants_services.ids_formules_etudiant(request.gym)
    return render(
        request,
        "subscriptions/create_subscription.html",
        {
            "form": form,
            "periode_close": periode_close,
            "formules_etudiant": SubscriptionPlan.objects.filter(pk__in=formules_etudiant_ids),
            "universites": etudiants_services.universites_proposees(request.gym)
            if formules_etudiant_ids else [],
            "code_promo": request.POST.get("code_promo", ""),
            "universite_choisie": request.POST.get("universite", ""),
            "carte_obligatoire": etudiants_services.carte_obligatoire(request.gym),
        },
    )


# ---------------------------------------------------------------------------
# Correction de la periode d'un abonnement
# ---------------------------------------------------------------------------


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def correct_subscription(request, subscription_id):
    """
    Repose la periode d'un abonnement mal date.

    Le membre a paye : l'argent ne bouge pas, seule la periode se deplace. La
    correction prend effet aussitot - le membre retrouve son acces sans
    attendre que quiconque valide.
    """
    # Réservé au proprietaire. Le gerant pouvait corriger, sous le controle d'un
    # bandeau ; le client a prefere retirer ce geste a tout autre que lui.
    _require_gym_role(request, SETTINGS_ORGANIZATION_ROLES)

    abonnement = get_object_or_404(
        MemberSubscription, id=subscription_id, gym=request.gym
    )

    debut = parse_date((request.POST.get("start_date") or "").strip())
    motif = request.POST.get("reason") or ""

    try:
        # Seul le proprietaire corrige : il n'a pas a s'accuser reception a
        # lui-même, la correction est donc acquittee d'office.
        trace = corrections.corriger(
            abonnement, debut, motif, request.user, acquitte=True
        )
    except ValidationError as exc:
        message = exc.messages[0]
        if _wants_json(request):
            return JsonResponse({"success": False, "error": message}, status=400)
        messages.error(request, message)
        return redirect(request.META.get("HTTP_REFERER", "members:member_list"))

    log_sensitive_action(
        request,
        "subscription.period_corrected",
        "MemberSubscription",
        f"{abonnement.member.first_name} {abonnement.member.last_name}",
        metadata={
            "subscription_id": abonnement.id,
            "avant": f"{trace.previous_start} -> {trace.previous_end}",
            "apres": f"{trace.new_start} -> {trace.new_end}",
            "motif": trace.reason,
        },
    )

    reussite = (
        f"Période corrigée : du {trace.new_start:%d/%m/%Y} au "
        f"{trace.new_end:%d/%m/%Y}."
    )
    if _wants_json(request):
        return JsonResponse({"success": True, "message": reussite})

    messages.success(request, reussite)
    return redirect(request.META.get("HTTP_REFERER", "members:member_list"))


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def correct_subscription_plan(request, subscription_id):
    """
    Repose la formule d'un abonnement vendu sous la mauvaise.

    Une annuelle saisie pour une mensuelle a inscrit une recette que personne
    n'a versee : le montant vient de la formule, pas du tiroir. La vente
    d'origine n'est pas reecrite - elle a ete comptee dans sa journee - une
    ligne de correction retire la difference.
    """
    _require_gym_role(request, SETTINGS_ORGANIZATION_ROLES)

    abonnement = get_object_or_404(
        MemberSubscription, id=subscription_id, gym=request.gym
    )
    plan = SubscriptionPlan.objects.filter(
        id=(request.POST.get("plan") or "").strip() or 0, gym=request.gym
    ).first()
    motif = request.POST.get("reason") or ""

    try:
        trace = corrections.corriger_formule(
            abonnement, plan, motif, request.user, acquitte=True,
            complement_methode=(request.POST.get("complement_method") or "").strip() or None,
            complement_devise=request.POST.get("complement_currency") or "USD",
        )
    except ValidationError as exc:
        message = exc.messages[0]
        if _wants_json(request):
            return JsonResponse({"success": False, "error": message}, status=400)
        messages.error(request, message)
        return redirect(request.META.get("HTTP_REFERER", "members:member_list"))

    correction_de_caisse = getattr(trace, "correction_de_caisse", None)
    complement = trace.complement
    log_sensitive_action(
        request,
        "subscription.plan_corrected",
        "MemberSubscription",
        f"{abonnement.member.first_name} {abonnement.member.last_name}",
        metadata={
            "subscription_id": abonnement.id,
            "avant": trace.previous_plan.name if trace.previous_plan else "",
            "apres": trace.new_plan.name if trace.new_plan else "",
            "fin": f"{trace.previous_end} -> {trace.new_end}",
            "correction_caisse": (
                str(correction_de_caisse.amount_cdf) if correction_de_caisse else "0"
            ),
            "complement_encaisse": str(complement.amount_cdf) if complement else "0",
            "reste_a_encaisser": str(getattr(trace, "reste_a_encaisser", 0)),
            "motif": trace.reason,
        },
    )

    reussite = (
        f"Formule corrigée : {trace.new_plan.name}, jusqu'au "
        f"{trace.new_end:%d/%m/%Y}."
    )
    if correction_de_caisse is not None:
        reussite += (
            f" {correction_de_caisse.amount_cdf:.0f} CDF de trop ont été retirés "
            "des comptes."
        )
    elif complement is not None:
        reussite += (
            f" Complément de {complement.amount} {complement.currency} encaissé "
            f"dans la caisse {complement.cash_register}."
        )
    elif getattr(trace, "reste_a_encaisser", 0) > 0:
        reussite += (
            f" Il reste {trace.reste_a_encaisser:.0f} CDF à encaisser : le "
            "complément attend à la caisse, dans « Compléments à encaisser »."
        )

    if _wants_json(request):
        return JsonResponse({"success": True, "message": reussite})

    messages.success(request, reussite)
    return redirect(request.META.get("HTTP_REFERER", "members:member_list"))


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def cancel_subscription(request, subscription_id):
    """
    Annule l'abonnement d'un membre, avec ou sans remboursement.

    Réservé au proprietaire, comme les corrections : rendre de l'argent est un
    geste qui touche la caisse. La vente d'origine reste dans sa journee ; le
    remboursement est une sortie datee d'aujourd'hui.
    """
    _require_gym_role(request, SETTINGS_ORGANIZATION_ROLES)

    abonnement = get_object_or_404(
        MemberSubscription, id=subscription_id, gym=request.gym
    )

    try:
        resultat = annulations.annuler(
            abonnement,
            request.POST.get("reason"),
            request.user,
            montant_rembourse=request.POST.get("refund_amount"),
            methode=(request.POST.get("refund_method") or "").strip() or None,
        )
    except ValidationError as exc:
        message = exc.messages[0]
        if _wants_json(request):
            return JsonResponse({"success": False, "error": message}, status=400)
        messages.error(request, message)
        return redirect(request.META.get("HTTP_REFERER", "members:member_list"))

    remboursement = resultat.remboursement
    log_sensitive_action(
        request,
        "subscription.cancelled",
        "MemberSubscription",
        f"{abonnement.member.first_name} {abonnement.member.last_name}",
        metadata={
            "subscription_id": abonnement.id,
            "formule": abonnement.plan.name if abonnement.plan else "",
            "rembourse_cdf": str(resultat.montant_rembourse),
            "methode": remboursement.method if remboursement else "",
            "caisse": str(remboursement.cash_register) if remboursement else "",
            "motif": abonnement.cancellation_reason,
        },
    )

    reussite = "Abonnement annulé : le membre n'a plus accès à la salle."
    if remboursement is not None:
        reussite += (
            f" {remboursement.amount_cdf:.0f} CDF rembourses "
            f"({remboursement.get_method_display()}), enregistrés dans la caisse "
            f"{remboursement.cash_register}."
        )
    else:
        reussite += " Aucun remboursement."
    if resultat.kit_conserve:
        reussite += " Des articles du kit avaient déjà été remis : le kit reste au solde du membre."

    if _wants_json(request):
        return JsonResponse({"success": True, "message": reussite})

    messages.success(request, reussite)
    return redirect(request.META.get("HTTP_REFERER", "members:member_list"))


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def acknowledge_correction(request, correction_id):
    """
    Le proprietaire declare avoir vu une correction.

    Elle quitte alors son bandeau. Rien d'autre ne change : la correction avait
    deja pris effet, cet accuse informe, il n'autorise pas.
    """
    if not has_role(request, SETTINGS_ORGANIZATION_ROLES):
        return HttpResponseForbidden("Accès réservé au propriétaire")

    correction = get_object_or_404(
        SubscriptionCorrection, id=correction_id, gym=request.gym
    )
    corrections.accuser_reception(correction, request.user)

    log_sensitive_action(
        request,
        "subscription.correction_acknowledged",
        "SubscriptionCorrection",
        str(correction.subscription.member),
        metadata={"correction_id": correction.id},
    )

    if _wants_json(request):
        return JsonResponse({"success": True})
    return redirect(request.META.get("HTTP_REFERER", "core:dashboard_redirect"))


def _articles_du_formulaire(request):
    """Les lignes du kit saisies dans le formulaire d'offre : article et quantite."""
    return list(
        zip_longest(
            request.POST.getlist("kit_product"),
            request.POST.getlist("kit_quantity"),
            # Un envoi sans rythme (ancien formulaire) garde le credit a chaque
            # paiement.
            request.POST.getlist("kit_frequency"),
            fillvalue="",
        )
    )


# ---------------------------------------------------------------------------
# Les articles offerts, au comptoir
# ---------------------------------------------------------------------------


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def remettre_avantage(request, member_id):
    """
    Remet au comptoir un article du solde d'un membre.

    Le geste de l'accueil ou de la caisse, apres le scan ou sur la fiche. Le
    stock baisse, le journal garde la trace, et aucun paiement n'est cree.
    """
    if not has_role(request, ACCESS_ROLES):
        return JsonResponse({"success": False, "error": "Accès refusé."}, status=403)

    membre = get_object_or_404(Member, id=member_id, gym=request.gym)
    # Le droit quotidien (une bouteille par jour) et le solde du kit sont deux
    # gestes distincts : le premier ne touche jamais au solde.
    quotidien = request.POST.get("quotidien") == "1"
    remettre = avantages.remettre_du_jour if quotidien else avantages.remettre
    try:
        remise = remettre(
            membre,
            request.POST.get("product_id"),
            request.POST.get("quantite", 1),
            par=request.user,
        )
    except ValidationError as exc:
        return JsonResponse(
            {"success": False, "error": exc.messages[0], "avantages": avantages.etat(membre)},
            status=400,
        )

    log_sensitive_action(
        request,
        "subscription.benefit_given",
        "Member",
        f"{membre.first_name} {membre.last_name}".strip(),
        metadata={
            "movement_id": remise.id,
            "product": remise.product.name,
            "quantity": -remise.quantity,
            "quotidien": quotidien,
        },
    )
    return JsonResponse({
        "success": True,
        "message": f"{-remise.quantity} {remise.product.name} remis.",
        "avantages": avantages.etat(membre),
    })


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def annuler_avantage(request, movement_id):
    """
    Corrige une remise saisie par erreur, le jour meme et avec un motif.

    L'article revient en stock et au solde. La remise et son annulation restent
    toutes deux au journal : on sait ce qui s'est passe, et qui l'a corrige.
    """
    if not has_role(request, ACCESS_ROLES):
        return JsonResponse({"success": False, "error": "Accès refusé."}, status=403)

    remise = get_object_or_404(
        BenefitMovement.objects.select_related("member", "product"),
        id=movement_id,
        gym=request.gym,
    )
    try:
        avantages.annuler(remise, request.POST.get("motif"), par=request.user)
    except ValidationError as exc:
        return JsonResponse(
            {"success": False, "error": exc.messages[0], "avantages": avantages.etat(remise.member)},
            status=400,
        )

    log_sensitive_action(
        request,
        "subscription.benefit_cancelled",
        "Member",
        f"{remise.member.first_name} {remise.member.last_name}".strip(),
        metadata={
            "movement_id": remise.id,
            "product": remise.product.name,
            "motif": (request.POST.get("motif") or "").strip(),
        },
    )
    return JsonResponse({
        "success": True,
        "message": "Remise annulée : l'article revient en stock et au solde.",
        "avantages": avantages.etat(remise.member),
    })


def _propager_aux_lecteurs(subscriptions):
    """
    Les lecteurs faciaux gardent localement la periode de validite de chaque
    membre : on leur pousse le nouvel etat (pause = fiche fermee, reprise =
    nouvelle echeance). propager() ne leve jamais.
    """
    from access import enrollment

    if not subscriptions or not enrollment.lecteurs_de(subscriptions[0].gym):
        return 0
    echecs = 0
    for subscription in subscriptions:
        resultats = enrollment.propager(subscription.member)
        if any(not resultat["ok"] for resultat in resultats):
            echecs += 1
    return echecs


def _selected_subscription_ids(request):
    ids = []
    for raw_id in request.POST.getlist("subscription_ids"):
        try:
            ids.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    return ids


@login_required
@module_required("SUBSCRIPTIONS")
def bulk_pause_page(request):
    _require_gym_role(request, SUBSCRIPTION_MANAGEMENT_ROLES)
    today = timezone.localdate()
    pausable = (
        pausable_subscriptions(request.gym, today=today)
        .select_related("member", "plan")
        .order_by("member__last_name", "member__first_name")
    )
    resumable = list(
        resumable_subscriptions(request.gym)
        .select_related("member", "plan")
        .order_by("member__last_name", "member__first_name")
    )
    for subscription in resumable:
        subscription.pending_extension_days = subscription.paused_days(today)
        subscription.projected_end_date = subscription.end_date + timedelta(days=subscription.pending_extension_days)
    return render(
        request,
        "subscriptions/bulk_pause.html",
        {
            "pausable_subscriptions": pausable,
            "resumable_subscriptions": resumable,
            "today": today,
        },
    )


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def bulk_pause(request):
    _require_gym_role(request, SUBSCRIPTION_MANAGEMENT_ROLES)
    ids = _selected_subscription_ids(request)
    if not ids:
        messages.warning(request, "Sélectionnez au moins un abonnement à suspendre.")
        return redirect("subscriptions:bulk_pause_page")

    paused = bulk_pause_subscriptions(request.gym, ids)
    sync_failures = _propager_aux_lecteurs(paused)
    if sync_failures:
        messages.warning(
            request,
            f"{sync_failures} membre(s) n'ont pas pu être mis à jour sur les lecteurs d'accès. "
            "Vérifiez que les lecteurs sont joignables.",
        )
    if paused:
        log_sensitive_action(
            request,
            "subscription.bulk_paused",
            "MemberSubscription",
            f"{len(paused)} abonnement(s)",
            metadata={
                "subscription_ids": [subscription.pk for subscription in paused],
                "reason": (request.POST.get("reason") or "").strip()[:255],
            },
        )
        messages.success(
            request,
            f"{len(paused)} abonnement{'s' if len(paused) > 1 else ''} suspendu{'s' if len(paused) > 1 else ''}. "
            "Les jours de pause seront ajoutés à la date de fin lors de la reprise.",
        )
    skipped = len(set(ids)) - len(paused)
    if skipped:
        messages.info(request, f"{skipped} abonnement(s) ignoré(s) : déjà en pause, expiré(s) ou introuvable(s).")
    return redirect("subscriptions:bulk_pause_page")


@login_required
@module_required("SUBSCRIPTIONS")
@require_POST
def bulk_resume(request):
    _require_gym_role(request, SUBSCRIPTION_MANAGEMENT_ROLES)
    ids = _selected_subscription_ids(request)
    if not ids:
        messages.warning(request, "Sélectionnez au moins un abonnement à reprendre.")
        return redirect("subscriptions:bulk_pause_page")

    today = timezone.localdate()
    # Calcule les prolongations avant la reprise pour l'audit.
    extensions = {
        subscription.pk: subscription.paused_days(today)
        for subscription in resumable_subscriptions(request.gym).filter(pk__in=ids)
    }
    resumed = bulk_resume_subscriptions(request.gym, ids, today=today)
    sync_failures = _propager_aux_lecteurs(resumed)
    if sync_failures:
        messages.warning(
            request,
            f"{sync_failures} membre(s) n'ont pas pu être mis à jour sur les lecteurs d'accès. "
            "Vérifiez que les lecteurs sont joignables, puis resynchronisez ces membres.",
        )
    if resumed:
        log_sensitive_action(
            request,
            "subscription.bulk_resumed",
            "MemberSubscription",
            f"{len(resumed)} abonnement(s)",
            metadata={
                "subscription_ids": [subscription.pk for subscription in resumed],
                "extension_days": {str(pk): extensions.get(pk, 0) for pk in (s.pk for s in resumed)},
            },
        )
        messages.success(
            request,
            f"{len(resumed)} abonnement{'s' if len(resumed) > 1 else ''} repris. "
            "Les dates de fin ont été prolongées de la durée de la pause.",
        )
    skipped = len(set(ids)) - len(resumed)
    if skipped:
        messages.info(request, f"{skipped} abonnement(s) ignoré(s) : déjà repris, membre suspendu ou introuvable(s).")
    return redirect("subscriptions:bulk_pause_page")
