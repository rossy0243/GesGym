"""
Les produits offerts par le personnel, et ce que le proprietaire en sait.

Le proprietaire offre ce qu'il veut, depuis le formulaire de paiement. Le
gerant et la reception, eux, n'offrent que des produits. Un client en recoit un
par jour ; au-dela, l'employe doit ecrire ce qui justifie l'exception.

Le proprietaire est informe de chaque cadeau par un bandeau, comme pour les
clôtures de caisse : un cadeau qu'il pourrait ne jamais voir ne serait pas une
information.

La bouteille quotidienne et les kits d'une formule ne passent pas par ici : ce
sont des avantages deja payes (``subscriptions.avantages``), pas des cadeaux.
"""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from members.models import Member

from .models import CadeauPersonnel, Payment
from .services import record_product_sale


# Combien de produits un meme client recoit par jour sans justification.
LIMITE_PAR_CLIENT = 1

# Un double-clic ne doit pas offrir deux fois.
FENETRE_DOUBLON = timedelta(minutes=2)


def _produits_offerts_du_jour(gym):
    """Un cadeau annule ne compte pas : le client n'a rien recu."""
    return Payment.objects.filter(
        gym=gym,
        member__isnull=False,
        product__isnull=False,
        created_at__date=timezone.localdate(),
    ).offerts_valides()


def clients_deja_servis(gym):
    """Les clients pour qui un cadeau de plus demande une justification."""
    recus = {}
    for membre_id in _produits_offerts_du_jour(gym).values_list("member_id", flat=True):
        recus[membre_id] = recus.get(membre_id, 0) + 1
    return [membre_id for membre_id, nombre in recus.items() if nombre >= LIMITE_PAR_CLIENT]


@transaction.atomic
def offrir_produit(*, gym, employe, member, product, motif, motif_depassement=""):
    """Un employe offre un produit a un client de la salle."""
    motif = (motif or "").strip()[:255]
    motif_depassement = (motif_depassement or "").strip()[:255]

    # Deux envois simultanes liraient tous deux « rien recu aujourd'hui ». Le
    # verrou sur le client les fait passer l'un apres l'autre.
    member = Member.objects.select_for_update(no_key=True, of=("self",)).get(
        pk=member.pk, gym=gym
    )
    du_jour = _produits_offerts_du_jour(gym).filter(member=member)

    if du_jour.filter(
        created_by=employe,
        product=product,
        motif_offert=motif,
        cadeau_personnel__motif_depassement=motif_depassement,
        created_at__gte=timezone.now() - FENETRE_DOUBLON,
    ).exists():
        raise ValidationError(
            "Ce cadeau vient déjà d'être enregistré.", code="doublon_cadeau"
        )

    if du_jour.count() < LIMITE_PAR_CLIENT:
        motif_depassement = ""
    elif not motif_depassement:
        raise ValidationError(
            f"{member.first_name} {member.last_name} a déjà reçu un produit offert "
            "aujourd'hui : indiquez pourquoi vous en offrez un autre."
        )

    paiement = record_product_sale(
        gym=gym,
        product=product,
        quantity=1,
        currency="CDF",
        method="cash",
        member=member,
        created_by=employe,
        offert=True,
        motif=motif,
    )
    return CadeauPersonnel.objects.create(
        gym=gym, payment=paiement, motif_depassement=motif_depassement
    )


def a_signaler(gym):
    """Ce que le proprietaire n'a pas encore vu."""
    return (
        # Un cadeau annule l'a ete par le proprietaire lui-meme : il le sait.
        CadeauPersonnel.objects.filter(
            gym=gym, vu_le__isnull=True, payment__annule_le__isnull=True
        )
        .select_related("payment__created_by", "payment__member", "payment__product")
        .order_by("-payment__created_at")
    )


def marquer_vu(cadeau, par):
    """Le proprietaire declare avoir vu. Le cadeau quitte son bandeau."""
    if cadeau.vu_le is None:
        cadeau.vu_par = par
        cadeau.vu_le = timezone.now()
        cadeau.save(update_fields=["vu_par", "vu_le"])
    return cadeau
