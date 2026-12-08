"""
Les gestes de la formule etudiant, en un seul endroit.

La caisse et l'ecran d'abonnement appellent les memes fonctions : la regle
« une formule etudiant ne se vend pas sans universite » n'est ecrite qu'ici.
"""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import FormuleEtudiant, ProfilEtudiant, Universite


def est_formule_etudiant(plan):
    if plan is None or not getattr(plan, "pk", None):
        return False
    return FormuleEtudiant.objects.filter(plan=plan).exists()


def ids_formules_etudiant(gym):
    return set(FormuleEtudiant.objects.filter(gym=gym).values_list("plan_id", flat=True))


def universites_proposees(gym):
    return Universite.objects.filter(gym=gym, est_active=True).order_by("nom")


def profil_de(member):
    return ProfilEtudiant.objects.filter(member=member).select_related("universite").first()


def universite_pour_vente(*, gym, member, plan, universite_id):
    """
    Verifie, avant d'encaisser, que la vente d'une formule etudiant est complete.

    Renvoie l'universite choisie (ou ``None`` si rien n'est a changer). Leve une
    ``ValidationError`` si la formule est une formule etudiant, que le membre
    n'est rattache a aucune universite et qu'aucune n'a ete choisie.

    Une universite choisie pour une formule ordinaire est ignoree : seule la
    formule etudiant fait d'un membre un etudiant.
    """
    if not est_formule_etudiant(plan):
        return None

    universite = None
    if universite_id not in (None, ""):
        try:
            universite = Universite.objects.get(
                pk=int(universite_id), gym=gym, est_active=True
            )
        except (Universite.DoesNotExist, TypeError, ValueError):
            raise ValidationError("L'universite choisie n'existe pas ou n'est plus proposee.")

    if universite is None and not ProfilEtudiant.objects.filter(member=member).exists():
        raise ValidationError(
            f"« {plan.name} » est une formule etudiant : choisissez l'universite "
            "du membre avant d'encaisser."
        )
    return universite


@transaction.atomic
def rattacher(*, member, universite, par=None, carte_verifiee=False):
    """
    Rattache un membre a une universite, ou change son universite.

    Cocher la carte la marque verifiee maintenant, par ``par``. Ne pas la cocher
    ne retire pas une verification deja faite : on ne perd pas une trace.
    """
    if universite.gym_id != member.gym_id:
        raise ValidationError("L'universite n'appartient pas a la salle du membre.")

    profil = ProfilEtudiant.objects.select_for_update().filter(member=member).first()
    if profil is None:
        profil = ProfilEtudiant(gym=member.gym, member=member, rattache_par=par)
    profil.universite = universite
    if carte_verifiee and not profil.carte_verifiee_le:
        profil.carte_verifiee_le = timezone.now()
        profil.carte_verifiee_par = par
    profil.save()
    return profil


def marquer_carte_verifiee(profil, par=None):
    if profil.carte_verifiee_le:
        return profil
    profil.carte_verifiee_le = timezone.now()
    profil.carte_verifiee_par = par
    profil.save(update_fields=["carte_verifiee_le", "carte_verifiee_par", "updated_at"])
    return profil
