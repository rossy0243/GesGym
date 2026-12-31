"""
Le complement dû apres un changement de formule plus chere.

Un membre a paye la formule étudiant, on decouvre qu'il n'est pas étudiant, et
on corrige sa formule en standard : il doit la difference. La correction
n'inscrit rien d'elle-même - personne n'a encore rien verse. C'est ici que la
difference se calcule, puis s'encaisse comme une vraie recette, datee du jour ou
elle est versee et rattachee a l'abonnement corrige. La caisse et les rapports
la voient alors comme n'importe quel paiement d'abonnement.

Tout se compte en dollars, la monnaie du prix des formules : chaque ligne est
ramenee au taux de sa propre vente. Compter en francs ferait apparaitre un
reste fantôme des que le taux du jour change entre la vente et le complement.
"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import MemberSubscription, SubscriptionCorrection

ZERO = Decimal("0.00")


def _usd(valeur):
    return Decimal(valeur).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def prix_formule_usd(subscription, plan):
    """
    Ce que ``plan`` coute, en dollars, pour cet abonnement.

    Le seul endroit ou un changement de formule lit le prix de la formule.
    Reduction du code promo comprise : elle n'est pas une somme restant due.
    """
    from parrainage.services import prix_du

    return _usd(prix_du(subscription, plan))


def _paiements(subscription):
    """
    Les ventes de l'abonnement, et ce qui en a deja ete retire.

    Filtre en memoire : la caisse precharge les paiements de sa liste.
    """
    from pos.models import Payment

    ventes, retraits = [], []
    for paiement in subscription.payments.all():
        if paiement.status != "success" or paiement.offert:
            continue
        if paiement.type == "in" and paiement.category == "subscription":
            ventes.append(paiement)
        elif (
            paiement.type == "out"
            and paiement.category in Payment.CATEGORIES_CONTRE_RECETTE
        ):
            retraits.append(paiement)
    ventes.sort(key=lambda p: (p.created_at, p.id))
    return ventes, retraits


def derniere_vente(subscription):
    ventes, _ = _paiements(subscription)
    return ventes[-1] if ventes else None


def paye_net_usd(subscription):
    """
    Ce que la salle a garde pour cet abonnement, en dollars.

    Un retrait se compte au taux de la vente qu'il corrige : c'est a ce taux
    qu'il a ete calcule.
    """
    ventes, retraits = _paiements(subscription)
    total = ZERO
    for vente in ventes:
        total += vente.amount_cdf / (vente.exchange_rate or Decimal("1"))
    for retrait in retraits:
        origine = retrait.vente_corrigee or retrait
        total -= retrait.amount_cdf / (origine.exchange_rate or Decimal("1"))
    return _usd(total)


@dataclass
class Complement:
    correction: object
    montant_usd: Decimal
    # Une correction faite avant que le prix soit note avec elle. Le complement
    # a pu etre encaisse autrement (apport, seconde vente) : c'est au
    # proprietaire de trancher, pas au caissier de le reclamer une seconde fois.
    a_verifier: bool = False

    @property
    def subscription(self):
        return self.correction.subscription


def _complement(correction):
    """Le complement encore dû pour cette correction, ou None."""
    abonnement = correction.subscription
    if abonnement.is_cancelled or correction.complement_classe_le is not None:
        return None

    ventes, retraits = _paiements(abonnement)
    # Un abonnement offert n'a pas de vente : il ne doit rien.
    if not ventes:
        return None

    prix = correction.prix_usd
    a_verifier = prix is None
    if a_verifier:
        # Correction vers une formule moins chere : deja soldee en son temps.
        if abonnement.plan is None or retraits:
            return None
        prix = prix_formule_usd(abonnement, abonnement.plan)

    reste = prix - paye_net_usd(abonnement)
    if reste <= 0:
        return None
    return Complement(correction=correction, montant_usd=reste, a_verifier=a_verifier)


def _corrections_de_formule():
    return (
        SubscriptionCorrection.objects.filter(new_plan__isnull=False)
        .select_related(
            "subscription__member", "subscription__plan", "previous_plan", "new_plan"
        )
        .prefetch_related("subscription__payments__vente_corrigee")
        .order_by("-corrected_at", "-id")
    )


def complement_de(subscription):
    """Seule la derniere correction de formule fait foi."""
    correction = _corrections_de_formule().filter(subscription=subscription).first()
    return _complement(correction) if correction else None


def a_encaisser(gym, avec_a_verifier=False):
    """Les complements encore dus dans la salle, les plus recents d'abord."""
    vus, resultat = set(), []
    # Les corrections classees restent dans la requete : ecartees ici, elles
    # laisseraient remonter une correction plus ancienne du meme abonnement.
    for correction in _corrections_de_formule().filter(
        gym=gym, subscription__cancelled_at__isnull=True
    ):
        if correction.subscription_id in vus:
            continue
        vus.add(correction.subscription_id)
        complement = _complement(correction)
        if complement is not None and (avec_a_verifier or not complement.a_verifier):
            resultat.append(complement)
    return resultat


def _verrouiller(subscription):
    # Deux clics rapproches ne doivent pas encaisser deux fois : le second
    # attend, puis relit un complement deja regle.
    MemberSubscription.objects.select_for_update().get(pk=subscription.pk)
    complement = complement_de(subscription)
    if complement is None:
        raise ValidationError(
            "Aucun complément n'est dû pour cet abonnement : il a déjà été réglé."
        )
    return complement


@transaction.atomic
def encaisser(subscription, *, register, currency, method, par):
    """
    Encaisse la difference en entier, comme une recette d'abonnement.

    La vente d'origine n'est pas touchee : le complement est une ligne de plus,
    dans la caisse et a la date ou l'argent est reellement recu.
    """
    from pos.models import Payment
    from pos.services import _money, record_payment

    if currency not in {"USD", "CDF"}:
        raise ValidationError("Devise invalide.")
    if method not in dict(Payment.PAYMENT_METHODS):
        raise ValidationError("Méthode de paiement inconnue.")

    complement = _verrouiller(subscription)
    correction = complement.correction
    montant = complement.montant_usd
    ancienne = correction.previous_plan.name if correction.previous_plan else "formule supprimée"

    return record_payment(
        gym=subscription.gym,
        register=register,
        member=subscription.member,
        subscription=subscription,
        amount=montant if currency == "USD" else _money(montant * register.exchange_rate),
        amount_usd=montant,
        currency=currency,
        method=method,
        transaction_type="in",
        category="subscription",
        description=f"Complément de formule : {ancienne} → {correction.new_plan.name}"[:255],
        created_by=par,
        source_app="subscriptions",
        source_model="SubscriptionCorrection",
        source_id=correction.id,
    )


@transaction.atomic
def classer(subscription, motif, par):
    """
    Renonce au complement, sans rien inscrire en caisse.

    Pour un geste commercial, ou un complement deja encaisse autrement avant
    que cet ecran existe.
    """
    motif = (motif or "").strip()
    if not motif:
        raise ValidationError("Le motif est obligatoire pour classer un complément.")

    correction = _verrouiller(subscription).correction
    correction.complement_classe_le = timezone.now()
    correction.complement_classe_par = par
    correction.complement_classe_motif = motif[:255]
    correction.save(
        update_fields=[
            "complement_classe_le", "complement_classe_par", "complement_classe_motif",
        ]
    )
    return correction
