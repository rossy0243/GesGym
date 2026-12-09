from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.audit import log_sensitive_action
from members.models import Member
from smartclub.access_control import (
    MEMBER_WRITE_ROLES,
    REPORT_ROLES,
    SUBSCRIPTION_ROLES,
    has_role,
)
from smartclub.decorators import module_required
from subscriptions.models import SubscriptionPlan

from . import services, statistiques
from .forms import PeriodeForm, UniversiteForm
from .models import FormuleEtudiant, ProfilEtudiant, ReglageEtudiant, Universite

PAGE_ETUDIANTS = 50


def _exiger(request, roles):
    if not getattr(request, "gym", None) or not has_role(request, roles):
        raise PermissionDenied


def _retour(request, defaut):
    """Revenir la ou l'on etait (page, filtre, recherche) apres une action."""
    suivant = request.POST.get("next") or request.GET.get("next")
    if suivant and url_has_allowed_host_and_scheme(
        suivant, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(suivant)
    return redirect(defaut)


def _nom(member):
    return f"{member.first_name} {member.last_name}".strip()


# ---------------------------------------------------------------------------
# Periode du rapport
# ---------------------------------------------------------------------------


def _periode(request, aujourdhui):
    form = PeriodeForm(request.GET or None)
    choix = "mois"
    debut = fin = None
    if form.is_valid():
        choix = form.cleaned_data.get("periode") or "mois"
        debut = form.cleaned_data.get("debut")
        fin = form.cleaned_data.get("fin")

    premier_du_mois = aujourdhui.replace(day=1)
    if choix == "mois_precedent":
        fin = premier_du_mois - timedelta(days=1)
        debut = fin.replace(day=1)
    elif choix == "trimestre":
        debut, fin = aujourdhui - timedelta(days=89), aujourdhui
    elif choix == "annee":
        debut, fin = date(aujourdhui.year, 1, 1), aujourdhui
    elif choix == "perso" and debut and fin:
        if debut > fin:
            debut, fin = fin, debut
    else:
        choix = "mois"
        debut, fin = premier_du_mois, aujourdhui
    return choix, debut, fin


# ---------------------------------------------------------------------------
# Statistiques par universite
# ---------------------------------------------------------------------------


@login_required
@module_required("MEMBERS")
def statistiques_view(request):
    _exiger(request, REPORT_ROLES)
    gym = request.gym
    aujourdhui = timezone.localdate()
    choix, debut, fin = _periode(request, aujourdhui)

    lignes, total = statistiques.calculer(gym, debut, fin, aujourdhui=aujourdhui)

    return render(
        request,
        "etudiants/statistiques.html",
        {
            "nav_active": "rapports",
            "nav_sub": "etudiants",
            "lignes": lignes,
            "total": total,
            "debut": debut,
            "fin": fin,
            "choix_periode": choix,
            "periodes": PeriodeForm.PRESETS,
            "formules": FormuleEtudiant.objects.filter(gym=gym).select_related("plan"),
            "nb_a_rattacher": statistiques.a_rattacher(gym).count(),
            "delai_renouvellement": statistiques.DELAI_RENOUVELLEMENT_JOURS,
            "aujourdhui": aujourdhui,
        },
    )


# ---------------------------------------------------------------------------
# Liste des etudiants et rattachement
# ---------------------------------------------------------------------------


@login_required
@module_required("MEMBERS")
def liste_view(request):
    _exiger(request, MEMBER_WRITE_ROLES)
    gym = request.gym
    recherche = (request.GET.get("q") or "").strip()
    filtre_universite = request.GET.get("universite") or ""
    filtre_carte = request.GET.get("carte") or ""

    a_rattacher = statistiques.a_rattacher(gym)
    profils = ProfilEtudiant.objects.filter(gym=gym).select_related(
        "member", "universite", "carte_verifiee_par"
    )
    if recherche:
        condition = (
            Q(first_name__icontains=recherche)
            | Q(last_name__icontains=recherche)
            | Q(phone__icontains=recherche)
        )
        a_rattacher = a_rattacher.filter(condition)
        profils = profils.filter(
            Q(member__first_name__icontains=recherche)
            | Q(member__last_name__icontains=recherche)
            | Q(member__phone__icontains=recherche)
            | Q(matricule__icontains=recherche)
        )
    if filtre_universite.isdigit():
        profils = profils.filter(universite_id=int(filtre_universite))
    if filtre_carte == "non":
        profils = profils.filter(carte_verifiee_le__isnull=True)
    elif filtre_carte == "oui":
        profils = profils.filter(carte_verifiee_le__isnull=False)
    elif filtre_carte == "expiree":
        profils = profils.filter(carte_valide_jusquau__lt=timezone.localdate())

    profils = profils.order_by("member__first_name", "member__last_name")

    return render(
        request,
        "etudiants/liste.html",
        {
            "nav_active": "clients",
            "nav_sub": "etudiants",
            "a_rattacher": a_rattacher[:PAGE_ETUDIANTS],
            "nb_a_rattacher": a_rattacher.count(),
            "profils": profils[:PAGE_ETUDIANTS * 4],
            "nb_profils": profils.count(),
            "universites": services.universites_proposees(gym),
            "toutes_universites": Universite.objects.filter(gym=gym).order_by("nom"),
            "recherche": recherche,
            "filtre_universite": filtre_universite,
            "filtre_carte": filtre_carte,
            "a_des_formules": FormuleEtudiant.objects.filter(gym=gym).exists(),
            "peut_regler": has_role(request, SUBSCRIPTION_ROLES),
            "carte_obligatoire": services.carte_obligatoire(gym),
            "url_courante": request.get_full_path(),
        },
    )


@login_required
@module_required("MEMBERS")
@require_POST
def rattacher_view(request, member_id):
    _exiger(request, MEMBER_WRITE_ROLES)
    member = get_object_or_404(Member, pk=member_id, gym=request.gym)
    universite_id = request.POST.get("universite")
    if not (universite_id or "").isdigit():
        messages.error(request, "Choisissez une universite.")
        return _retour(request, "etudiants:liste")
    universite = get_object_or_404(Universite, pk=int(universite_id), gym=request.gym, est_active=True)

    ancien = services.profil_de(member)
    ancienne_universite = ancien.universite if ancien else None
    try:
        champs = services.champs_carte(request.POST)
        services.verifier_carte_obligatoire(
            gym=request.gym,
            matricule=champs.get("matricule", ancien.matricule if ancien else ""),
            carte_valide_jusquau=champs.get(
                "carte_valide_jusquau", ancien.carte_valide_jusquau if ancien else None
            ),
        )
        profil = services.rattacher(
            member=member,
            universite=universite,
            par=request.user,
            carte_verifiee=request.POST.get("carte_verifiee") == "on",
            **champs,
        )
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return _retour(request, "etudiants:liste")

    log_sensitive_action(
        request,
        "etudiant.rattache",
        "ProfilEtudiant",
        _nom(member),
        metadata={
            "member_id": member.id,
            "universite_id": universite.id,
            "ancienne_universite_id": ancienne_universite.id if ancienne_universite else None,
            "carte_verifiee": profil.carte_verifiee,
            "matricule": profil.matricule,
            "carte_valide_jusquau": profil.carte_valide_jusquau.isoformat() if profil.carte_valide_jusquau else None,
        },
    )
    if ancienne_universite and ancienne_universite != universite:
        messages.success(
            request,
            f"{_nom(member)} passe de {ancienne_universite.libelle} a {universite.libelle}. "
            "Ses chiffres suivent sa nouvelle universite.",
        )
    else:
        messages.success(request, f"{_nom(member)} est rattache(e) a {universite.libelle}.")
    return _retour(request, "etudiants:liste")


@login_required
@module_required("MEMBERS")
@require_POST
def verifier_carte_view(request, profil_id):
    _exiger(request, MEMBER_WRITE_ROLES)
    profil = get_object_or_404(ProfilEtudiant, pk=profil_id, gym=request.gym)
    services.marquer_carte_verifiee(profil, par=request.user)
    log_sensitive_action(
        request,
        "etudiant.carte_verifiee",
        "ProfilEtudiant",
        _nom(profil.member),
        metadata={"member_id": profil.member_id, "universite_id": profil.universite_id},
    )
    messages.success(request, f"Carte d'etudiant de {_nom(profil.member)} notee comme verifiee.")
    return _retour(request, "etudiants:liste")


# ---------------------------------------------------------------------------
# Reglages : universites et formules etudiant
# ---------------------------------------------------------------------------


@login_required
@module_required("MEMBERS")
def reglages_view(request):
    _exiger(request, SUBSCRIPTION_ROLES)
    gym = request.gym
    form = UniversiteForm(gym=gym)

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "ajouter_universite":
            form = UniversiteForm(request.POST, gym=gym)
            if form.is_valid():
                universite = form.save()
                log_sensitive_action(
                    request, "etudiant.universite_ajoutee", "Universite", universite.libelle,
                    metadata={"universite_id": universite.id},
                )
                messages.success(request, f"Universite ajoutee : {universite.libelle}.")
                return redirect("etudiants:reglages")

        elif action == "modifier_universite":
            universite = get_object_or_404(Universite, pk=request.POST.get("universite_id"), gym=gym)
            modif = UniversiteForm(request.POST, instance=universite, gym=gym)
            if modif.is_valid():
                modif.save()
                messages.success(request, f"Universite modifiee : {universite.libelle}.")
            else:
                for erreurs in modif.errors.values():
                    messages.error(request, erreurs[0])
            return redirect("etudiants:reglages")

        elif action == "basculer_universite":
            universite = get_object_or_404(Universite, pk=request.POST.get("universite_id"), gym=gym)
            universite.est_active = not universite.est_active
            universite.save()
            log_sensitive_action(
                request, "etudiant.universite_basculee", "Universite", universite.libelle,
                metadata={"universite_id": universite.id, "est_active": universite.est_active},
            )
            if universite.est_active:
                messages.success(request, f"{universite.libelle} est de nouveau proposee a la vente.")
            else:
                messages.success(
                    request,
                    f"{universite.libelle} n'est plus proposee a la vente. Ses etudiants et "
                    "ses chiffres sont conserves.",
                )
            return redirect("etudiants:reglages")

        elif action == "carte_obligatoire":
            reglage, _ = ReglageEtudiant.objects.get_or_create(gym=gym)
            reglage.carte_obligatoire = request.POST.get("carte_obligatoire") == "on"
            reglage.modifie_par = request.user
            reglage.save()
            log_sensitive_action(
                request, "etudiant.carte_obligatoire", "ReglageEtudiant", gym.name,
                metadata={"carte_obligatoire": reglage.carte_obligatoire},
            )
            if reglage.carte_obligatoire:
                messages.success(
                    request,
                    "Matricule et carte valide sont maintenant obligatoires pour vendre une formule etudiant.",
                )
            else:
                messages.success(request, "Matricule et validite de la carte sont maintenant facultatifs.")
            return redirect("etudiants:reglages")

        elif action == "formules":
            choisies = {
                int(pk) for pk in request.POST.getlist("formules") if str(pk).isdigit()
            }
            plans = SubscriptionPlan.objects.filter(gym=gym)
            valides = set(plans.filter(pk__in=choisies).values_list("pk", flat=True))
            actuelles = set(FormuleEtudiant.objects.filter(gym=gym).values_list("plan_id", flat=True))
            with transaction.atomic():
                FormuleEtudiant.objects.filter(gym=gym, plan_id__in=actuelles - valides).delete()
                for plan in plans.filter(pk__in=valides - actuelles):
                    FormuleEtudiant.objects.create(gym=gym, plan=plan, created_by=request.user)
            log_sensitive_action(
                request, "etudiant.formules_modifiees", "FormuleEtudiant", gym.name,
                metadata={
                    "ajoutees": sorted(valides - actuelles),
                    "retirees": sorted(actuelles - valides),
                },
            )
            messages.success(request, "Formules etudiant enregistrees.")
            return redirect("etudiants:reglages")

    formules_etudiant = set(FormuleEtudiant.objects.filter(gym=gym).values_list("plan_id", flat=True))
    universites = list(Universite.objects.filter(gym=gym).order_by("-est_active", "nom"))
    effectifs = {}
    for profil in ProfilEtudiant.objects.filter(gym=gym).values_list("universite_id", flat=True):
        effectifs[profil] = effectifs.get(profil, 0) + 1
    for universite in universites:
        universite.nb_etudiants = effectifs.get(universite.pk, 0)

    return render(
        request,
        "etudiants/reglages.html",
        {
            "nav_active": "clients",
            "nav_sub": "etudiants",
            "form": form,
            "universites": universites,
            "plans": SubscriptionPlan.objects.filter(gym=gym).order_by("-is_active", "name"),
            "formules_etudiant": formules_etudiant,
            "carte_obligatoire": services.carte_obligatoire(gym),
        },
    )
