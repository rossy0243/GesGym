"""
Les gestes de la formule etudiant, en un seul endroit.

La caisse et l'ecran d'abonnement appellent les memes fonctions : la regle
« une formule etudiant ne se vend pas sans universite » n'est ecrite qu'ici.
"""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import FormuleEtudiant, ProfilEtudiant, ReglageEtudiant, Universite


def carte_obligatoire(gym):
    """Vrai si la salle exige le matricule et une carte valide."""
    return ReglageEtudiant.objects.filter(gym=gym, carte_obligatoire=True).exists()


def verifier_carte_obligatoire(*, gym, matricule, carte_valide_jusquau, a_la_date=None):
    """
    Applique le reglage « matricule et validite obligatoires ».

    ``a_la_date`` : a la vente, la carte doit etre valide ce jour-la. Ailleurs
    (mise a jour d'une fiche), il suffit que les deux champs soient remplis.
    """
    if not carte_obligatoire(gym):
        return
    manquants = []
    if not (matricule or "").strip():
        manquants.append("le matricule")
    if not carte_valide_jusquau:
        manquants.append("la date de validite de la carte")
    if manquants:
        raise ValidationError(
            "La salle exige " + " et ".join(manquants) + " pour les etudiants."
        )
    if a_la_date and carte_valide_jusquau < a_la_date:
        raise ValidationError(
            f"La carte d'etudiant a expire le {carte_valide_jusquau:%d/%m/%Y}. "
            "Saisissez la date de validite de la nouvelle carte."
        )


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


INCHANGE = object()


def lire_date_carte(valeur):
    """La date de validite saisie, ou None si vide. Refuse une date illisible."""
    valeur = (valeur or "").strip()
    if not valeur:
        return None
    from django.utils.dateparse import parse_date

    try:
        jour = parse_date(valeur)
    except ValueError:
        jour = None
    if jour is None:
        raise ValidationError("La date de validite de la carte est illisible.")
    return jour


@transaction.atomic
def rattacher(*, member, universite, par=None, carte_verifiee=False,
              matricule=INCHANGE, carte_valide_jusquau=INCHANGE):
    """
    Rattache un membre a une universite, ou change son universite.

    Cocher la carte la marque verifiee maintenant, par ``par``. Ne pas la cocher
    ne retire pas une verification deja faite : on ne perd pas une trace.

    Le matricule et la date de validite ne sont modifies que s'ils sont
    transmis : une vente qui ne les demande pas n'efface pas ce qui est connu.
    """
    if universite.gym_id != member.gym_id:
        raise ValidationError("L'universite n'appartient pas a la salle du membre.")

    profil = ProfilEtudiant.objects.select_for_update().filter(member=member).first()
    if profil is None:
        profil = ProfilEtudiant(gym=member.gym, member=member, rattache_par=par)
    profil.universite = universite
    if matricule is not INCHANGE:
        profil.matricule = matricule or ""
    if carte_valide_jusquau is not INCHANGE:
        profil.carte_valide_jusquau = carte_valide_jusquau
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


def champs_carte(post):
    """
    Matricule et date de validite tels que saisis dans un formulaire.

    Un champ vide a la vente ne veut pas dire « effacer » : on ne transmet que
    ce qui a ete rempli. L'ecran Etudiants, lui, envoie ``modifier_carte`` pour
    pouvoir aussi vider un champ.
    """
    champs = {}
    complet = post.get("modifier_carte") == "1"
    matricule = (post.get("matricule") or "").strip()
    if matricule or complet:
        champs["matricule"] = matricule
    date_brute = (post.get("carte_valide_jusquau") or "").strip()
    if date_brute or complet:
        champs["carte_valide_jusquau"] = lire_date_carte(date_brute)
    return champs


def preparer_vente(*, gym, member, plan, post):
    """
    Tout ce que la vente d'une formule etudiant doit verifier avant d'encaisser.

    Renvoie ``None`` pour une formule ordinaire, sinon ce qu'il faudra
    enregistrer apres l'encaissement. Leve une ``ValidationError`` si
    l'universite manque ou si la date de la carte est illisible.
    """
    if not est_formule_etudiant(plan):
        return None
    universite = universite_pour_vente(
        gym=gym, member=member, plan=plan, universite_id=post.get("universite")
    )
    champs = champs_carte(post)
    profil = profil_de(member)
    verifier_carte_obligatoire(
        gym=gym,
        matricule=champs.get("matricule", profil.matricule if profil else ""),
        carte_valide_jusquau=champs.get(
            "carte_valide_jusquau", profil.carte_valide_jusquau if profil else None
        ),
        a_la_date=timezone.localdate(),
    )
    return {
        "universite": universite,
        "champs": champs,
        "carte_verifiee": post.get("carte_etudiant_vue") == "on",
    }


def appliquer_vente(*, member, preparation, par=None):
    """A appeler dans la transaction de la vente, apres l'encaissement."""
    if not preparation:
        return None
    universite = preparation["universite"]
    if universite is None:
        profil = profil_de(member)
        if profil is None:
            return None
        universite = profil.universite
        if not (preparation["champs"] or preparation["carte_verifiee"]):
            return profil
    return rattacher(
        member=member,
        universite=universite,
        par=par,
        carte_verifiee=preparation["carte_verifiee"],
        **preparation["champs"],
    )
