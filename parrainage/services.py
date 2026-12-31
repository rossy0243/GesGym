"""
Les regles des codes promo, en un seul endroit.

L'apercu de la caisse et l'encaissement appellent la meme verification : le
montant annonce au client est celui qui est encaisse.
"""

from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.utils import timezone

from subscriptions.models import MemberSubscription

from .models import CodePromo, UtilisationCode, calculer_reduction, normaliser_code

ZERO = Decimal("0.00")


@dataclass
class Remise:
    code: CodePromo
    prix_normal: Decimal
    reduction: Decimal

    @property
    def prix(self):
        return self.prix_normal - self.reduction


def utilisations_valables(queryset=None):
    """Un abonnement annule libere son code et ne compte plus pour le coach."""
    queryset = UtilisationCode.objects.all() if queryset is None else queryset
    return queryset.filter(subscription__cancelled_at__isnull=True)


def _verifier_public(code, member):
    if code.public == CodePromo.PUBLIC_TOUS:
        return
    sexe = getattr(member, "sex", "") or ""
    if not sexe:
        raise ValidationError(
            f"Le code {code.code} est réservé aux "
            f"{'femmes' if code.public == CodePromo.PUBLIC_FEMMES else 'hommes'} et le sexe "
            "de ce membre n'est pas renseigné. Complétez sa fiche, puis réessayez."
        )
    if sexe != code.public:
        raise ValidationError(
            f"Le code {code.code} est réservé aux "
            f"{'femmes' if code.public == CodePromo.PUBLIC_FEMMES else 'hommes'}."
        )


def _verifier_moment(code, member, today):
    if code.moment == CodePromo.MOMENT_NOUVEAU:
        deja = MemberSubscription.objects.filter(
            gym_id=code.gym_id, member=member, cancelled_at__isnull=True
        ).exists()
        if deja:
            raise ValidationError(
                f"Le code {code.code} est réservé au premier abonnement."
            )
    elif code.moment == CodePromo.MOMENT_REABONNEMENT:
        en_cours = (
            MemberSubscription.objects.filter(
                gym_id=code.gym_id, member=member, is_active=True, end_date__gte=today
            )
            .order_by("-end_date")
            .first()
        )
        if en_cours is None:
            raise ValidationError(
                f"Le code {code.code} est réservé au réabonnement avant la fin de "
                "l'abonnement en cours : ce membre n'a pas d'abonnement en cours."
            )
        restants = (en_cours.end_date - today).days
        if code.jours_avant_fin and restants > code.jours_avant_fin:
            raise ValidationError(
                f"Le code {code.code} s'utilise dans les {code.jours_avant_fin} "
                f"derniers jours : il reste {restants} jours à ce membre."
            )


def verifier(*, gym, member, plan, code, today=None, verrouiller=False):
    """
    Dit si ce code vaut pour cette vente, et ce qu'il retire.

    ``verrouiller`` : a l'encaissement, dans la transaction de la vente. Deux
    caisses ne peuvent pas prendre ensemble la derniere utilisation d'un code.
    """
    today = today or timezone.localdate()
    texte = normaliser_code(code)
    codes = CodePromo.objects.filter(gym=gym, code=texte)
    if verrouiller:
        codes = codes.select_for_update()
    promo = codes.first()

    if promo is None:
        raise ValidationError(f"Le code « {texte} » n'existe pas.")
    if not promo.est_actif:
        raise ValidationError(f"Le code {texte} est désactivé.")
    if today < promo.debut:
        raise ValidationError(f"Le code {texte} n'est valable qu'à partir du {promo.debut:%d/%m/%Y}.")
    if promo.fin and today > promo.fin:
        raise ValidationError(f"Le code {texte} a expiré le {promo.fin:%d/%m/%Y}.")

    if not _couvre(promo, plan):
        raise ValidationError(f"Le code {texte} ne vaut pas pour la formule {plan.name}.")

    _verifier_public(promo, member)
    _verifier_moment(promo, member, today)

    utilisations = utilisations_valables(promo.utilisations.all())
    if promo.une_fois_par_membre and utilisations.filter(member=member).exists():
        raise ValidationError(f"Ce membre a déjà utilisé le code {texte}.")
    if promo.limite_utilisations and utilisations.count() >= promo.limite_utilisations:
        raise ValidationError(
            f"Le code {texte} a atteint son maximum de "
            f"{promo.limite_utilisations} utilisation(s)."
        )

    remise = Remise(
        code=promo,
        prix_normal=plan.price,
        reduction=calculer_reduction(promo.type_reduction, promo.valeur, plan.price),
    )
    # Une vente a zero est un abonnement offert : il a son propre circuit.
    if remise.prix <= 0:
        raise ValidationError(
            f"La réduction du code {texte} couvre tout le prix de {plan.name} : "
            "il ne peut pas s'appliquer à cette formule."
        )
    return remise


def enregistrer(remise, *, subscription, payment, par=None):
    """A appeler dans la transaction de la vente, apres l'encaissement."""
    return UtilisationCode.objects.create(
        gym=subscription.gym,
        code=remise.code,
        member=subscription.member,
        subscription=subscription,
        payment=payment,
        type_reduction=remise.code.type_reduction,
        valeur=remise.code.valeur,
        prix_normal_usd=remise.prix_normal,
        reduction_usd=remise.reduction,
        created_by=par,
    )


def _couvre(code, plan):
    ids = set(code.formules.values_list("pk", flat=True))
    return not ids or plan.pk in ids


def prix_du(subscription, plan):
    """
    Le prix de ``plan`` en dollars pour cet abonnement, reduction comprise.

    Sert au changement de formule : sans cela, la reduction accordee a la vente
    passerait pour une somme que le membre doit encore. Un code reserve a
    certaines formules ne suit pas vers une formule qu'il ne couvre pas.
    """
    # Relation inverse, gardee en memoire par Django : la fiche membre appelle
    # cette fonction une fois par formule.
    utilisation = getattr(subscription, "utilisation_code", None)
    if utilisation is None or not _couvre(utilisation.code, plan):
        return plan.price
    return plan.price - calculer_reduction(
        utilisation.type_reduction, utilisation.valeur, plan.price
    )


def encaisse_par_abonnement(subscription_ids):
    """
    Ce que la salle a garde pour chaque abonnement, en francs.

    Corrections de formule et remboursements deduits : un coach n'est pas
    credite d'un argent que la salle a rendu.
    """
    from pos.models import Payment

    paiements = Payment.objects.filter(subscription_id__in=subscription_ids)
    totaux = {}
    for lignes, signe in (
        (paiements.recettes().filter(category="subscription"), 1),
        (paiements.contre_recettes(), -1),
    ):
        for pk, total in lignes.values_list("subscription_id").annotate(t=Sum("amount_cdf")).order_by():
            totaux[pk] = totaux.get(pk, ZERO) + signe * total
    return totaux


def etat(code, nb_utilisations, today=None):
    """(libelle, couleur) de l'etat d'un code, pour l'ecran."""
    today = today or timezone.localdate()
    if not code.est_actif:
        return "Désactivé", "secondary"
    if today < code.debut:
        return "À venir", "info"
    if code.fin and today > code.fin:
        return "Expiré", "secondary"
    if code.limite_utilisations and nb_utilisations >= code.limite_utilisations:
        return "Épuisé", "warning"
    return "Actif", "success"
