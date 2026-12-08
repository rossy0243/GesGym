"""
Annulation d'un abonnement par l'administrateur, avec remboursement.

Corriger et annuler sont deux gestes differents (voir ``corrections``).
Corriger repare une vente mal saisie : l'argent n'a jamais existe. Annuler
arrete un abonnement reellement vendu et reellement paye : une partie de
l'argent, ou sa totalite, ou rien, revient au membre.

Ce qui ne bouge jamais : la vente d'origine. Elle a ete comptee dans sa
journee, et cette journee a peut-etre ete contre-signee. Le remboursement est
une ligne de plus, datee du jour ou il est verse, rattachee a la vente qu'il
rend. Les rapports la deduisent des encaissements de ce jour-la, sans la
compter comme une depense : la salle n'a rien achete.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone


ZERO = Decimal("0.00")


def _ventes(subscription):
    """Les recettes de cet abonnement : un geste offert n'en fait pas partie."""
    return subscription.payments.recettes().filter(category="subscription").order_by(
        "created_at", "id"
    )


def montant_encaisse(subscription):
    """
    Ce que la salle a reellement garde pour cet abonnement, en francs.

    Les ventes, moins ce qui en a deja ete retire - une correction de formule
    ou un remboursement anterieur. C'est le plafond d'un remboursement : on ne
    rend pas plus qu'on n'a recu.
    """
    vendu = _ventes(subscription).aggregate(total=Sum("amount_cdf"))["total"] or ZERO
    retire = (
        subscription.payments.contre_recettes().aggregate(total=Sum("amount_cdf"))["total"]
        or ZERO
    )
    return max(vendu - retire, ZERO)


def jours_restants(subscription, aujourd_hui=None):
    """
    Les jours que le membre n'a pas encore consommes.

    Un abonnement a venir n'a rien consomme. Un abonnement en pause s'est
    arrete le jour de sa mise en pause : les jours suivants lui restent dus.
    """
    aujourd_hui = aujourd_hui or timezone.localdate()
    if subscription.is_paused and subscription.paused_at:
        aujourd_hui = min(aujourd_hui, timezone.localtime(subscription.paused_at).date())

    depuis = max(aujourd_hui, subscription.start_date)
    total = max((subscription.end_date - subscription.start_date).days, 0)
    return min(max((subscription.end_date - depuis).days, 0), total), total


def remboursement_propose(subscription, aujourd_hui=None):
    """
    Le prorata des jours non consommes, arrondi au franc.

    C'est une proposition : l'administrateur peut rendre moins, jusqu'a zero.
    Il ne peut pas rendre plus que ``montant_encaisse``.
    """
    encaisse = montant_encaisse(subscription)
    restants, total = jours_restants(subscription, aujourd_hui)
    if not encaisse or not total:
        return ZERO
    return (encaisse * restants / total).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


@dataclass
class Annulation:
    subscription: object
    remboursement: object = None
    montant_rembourse: Decimal = ZERO
    kit_repris: list = field(default_factory=list)
    # Vrai quand des articles du kit avaient deja ete remis : ils ne se
    # reprennent pas, la marchandise est partie.
    kit_conserve: bool = False


def _montant(valeur):
    if valeur in (None, ""):
        return ZERO
    try:
        montant = Decimal(str(valeur).replace(" ", "").replace(",", "."))
    except Exception as exc:
        raise ValidationError("Le montant rembourse est invalide.") from exc
    if not montant.is_finite():
        raise ValidationError("Le montant rembourse est invalide.")
    return montant.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@transaction.atomic
def annuler(subscription, motif, par, montant_rembourse=None, methode=None):
    """
    Arrete l'abonnement, rend l'argent s'il y a lieu, et coupe l'acces.

    ``montant_rembourse`` vaut zero pour une annulation sans remboursement.
    Le remboursement sort de la caisse ouverte du jour, par la methode choisie
    (celle de la vente par defaut) : en especes, il diminue ce que le tiroir
    doit contenir, et la clôture ne montrera pas de faux ecart.
    """
    from pos.models import CashRegister, Payment
    from pos.services import caisse_cible, record_payment

    from access import enrollment
    from . import avantages

    # Verrou : deux clics rapprochés ne doivent pas rembourser deux fois.
    subscription = type(subscription).objects.select_for_update().get(pk=subscription.pk)

    motif = (motif or "").strip()
    if not motif:
        raise ValidationError(
            "Le motif est obligatoire : c'est ce que le proprietaire relira."
        )

    if subscription.is_cancelled:
        raise ValidationError("Cet abonnement est deja annule.")

    montant = _montant(montant_rembourse)
    if montant < 0:
        raise ValidationError("Le montant rembourse ne peut pas etre negatif.")

    plafond = montant_encaisse(subscription)
    if montant > plafond:
        raise ValidationError(
            f"On ne peut pas rendre plus que ce qui a ete encaisse pour cet "
            f"abonnement : {plafond:.0f} CDF au maximum."
        )

    resultat = Annulation(subscription=subscription, montant_rembourse=montant)

    if montant > 0:
        vente = _ventes(subscription).last()
        methode = methode or (vente.method if vente else CashRegister.CASH_METHOD)
        if methode not in dict(Payment.PAYMENT_METHODS):
            raise ValidationError("Methode de remboursement inconnue.")

        caisse = caisse_cible(subscription.gym, par)
        if methode == CashRegister.CASH_METHOD and caisse.expected_total() < montant:
            raise ValidationError(
                f"Le tiroir de la caisse {caisse} ne contient que "
                f"{caisse.expected_total():.0f} CDF : impossible de rendre "
                f"{montant:.0f} CDF en especes."
            )

        resultat.remboursement = record_payment(
            gym=subscription.gym,
            register=caisse,
            amount=montant,
            currency="CDF",
            method=methode,
            transaction_type="out",
            category="subscription_refund",
            member=subscription.member,
            subscription=subscription,
            vente_corrigee=vente,
            description=f"Remboursement d'abonnement : {motif}"[:255],
            created_by=par,
            source_app="subscriptions",
            source_model="MemberSubscription",
            source_id=subscription.id,
        )

    try:
        resultat.kit_repris = avantages.reprendre_kit(
            subscription, motif=f"Annulation d'abonnement : {motif}", par=par
        )
    except ValidationError:
        resultat.kit_conserve = True

    subscription.is_active = False
    subscription.is_paused = False
    subscription.paused_at = None
    subscription.cancelled_at = timezone.now()
    subscription.cancelled_by = par
    subscription.cancellation_reason = motif[:255]
    subscription.save(
        update_fields=[
            "is_active",
            "is_paused",
            "paused_at",
            "cancelled_at",
            "cancelled_by",
            "cancellation_reason",
        ]
    )

    # Le lecteur porte ses propres dates : sans cela, la porte s'ouvrirait
    # encore jusqu'a la prochaine synchronisation.
    enrollment.propager(subscription.member)

    return resultat
