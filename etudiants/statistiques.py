"""
Les indicateurs de la formule etudiant, par universite.

Toutes les regles de calcul sont ici, et nulle part ailleurs : l'ecran les
affiche, la fiche d'equipe les explique, les tests les verrouillent. Si une
definition change, c'est ce fichier qu'on modifie.

Qui est compte comme etudiant ?
    Un membre qui a acheté au moins une fois une formule marquee « formule
    etudiant ». Ses chiffres vont a l'universite de sa fiche etudiant ; sans
    fiche, ils vont a la ligne « Universite non renseignée ».

    Un membre dont la formule étudiant a ete corrigee en formule ordinaire
    n'etait pas étudiant : il sort des chiffres, même si sa fiche existe encore.

Les volumes d'une salle restent modestes (quelques centaines d'etudiants) :
les calculs se font en memoire, en une poignee de requetes, plutot qu'en
agregats SQL difficiles a relire.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from access.models import AccessLog
from pos.models import Payment
from subscriptions.models import MemberSubscription, SubscriptionCorrection

from .models import FormuleEtudiant, ProfilEtudiant, Universite

# Delai laisse a un etudiant pour reprendre un abonnement apres la fin du
# precedent. Au-delà, on considere qu'il est parti.
DELAI_RENOUVELLEMENT_JOURS = 30

NON_RENSEIGNEE = None


@dataclass
class LigneUniversite:
    universite: object  # Universite, ou None pour « non renseignée »
    etudiants: int = 0
    actifs: int = 0
    abonnes_periode: int = 0
    nouveaux: int = 0
    ventes: int = 0
    recettes_cdf: Decimal = Decimal("0.00")
    termines: int = 0
    renouveles: int = 0
    passages: int = 0
    non_verifies: int = 0
    cartes_expirees: int = 0
    _membres_abonnes: set = field(default_factory=set, repr=False)

    @property
    def libelle(self):
        return self.universite.libelle if self.universite else "Université non renseignée"

    @property
    def taux_renouvellement(self):
        """En pourcentage, ou None quand aucun abonnement ne s'est termine."""
        if not self.termines:
            return None
        return round(100 * self.renouveles / self.termines)

    @property
    def passages_par_etudiant(self):
        if not self.abonnes_periode:
            return None
        return round(self.passages / self.abonnes_periode, 1)

    @property
    def est_vide(self):
        return not any(
            (self.etudiants, self.actifs, self.abonnes_periode, self.ventes,
             self.termines, self.passages)
        )


def _date_locale(valeur):
    from django.utils import timezone

    if hasattr(valeur, "tzinfo") and valeur.tzinfo is not None:
        return timezone.localtime(valeur).date()
    return valeur.date() if hasattr(valeur, "date") else valeur


def calculer(gym, debut, fin, aujourdhui=None):
    """
    Renvoie ``(lignes, total)`` pour la periode [debut, fin], bornes comprises.

    ``lignes`` contient une ligne par universite de la salle (actives ou non,
    tant qu'elles ont des chiffres), plus la ligne « non renseignée » si des
    etudiants n'ont pas encore ete rattaches.
    """
    from django.utils import timezone

    aujourdhui = aujourdhui or timezone.localdate()
    formules = set(FormuleEtudiant.objects.filter(gym=gym).values_list("plan_id", flat=True))

    profils = {
        p.member_id: p
        for p in ProfilEtudiant.objects.filter(gym=gym).select_related("universite")
    }

    abonnements = list(
        MemberSubscription.objects.filter(gym=gym, plan_id__in=formules).order_by("created_at")
    )

    # Un etudiant : un acheteur d'une formule etudiant, ou un membre rattache -
    # sauf si sa formule etudiant a ete corrigee en formule ordinaire.
    acheteurs = {a.member_id for a in abonnements}
    declasses = set(
        SubscriptionCorrection.objects.filter(
            gym=gym, previous_plan_id__in=formules, new_plan__isnull=False
        )
        .exclude(new_plan_id__in=formules)
        .values_list("subscription__member_id", flat=True)
    )
    etudiants = acheteurs | (set(profils) - declasses)

    universites = {u.pk: u for u in Universite.objects.filter(gym=gym)}
    lignes = {pk: LigneUniversite(universite=u) for pk, u in universites.items()}
    lignes[NON_RENSEIGNEE] = LigneUniversite(universite=None)

    def ligne_de(member_id):
        profil = profils.get(member_id)
        return lignes[profil.universite_id if profil else NON_RENSEIGNEE]

    # --- Effectifs ---------------------------------------------------------
    for member_id in etudiants:
        ligne = ligne_de(member_id)
        ligne.etudiants += 1
        profil = profils.get(member_id)
        if profil and not profil.carte_verifiee:
            ligne.non_verifies += 1
        if profil and profil.carte_valide_jusquau and profil.carte_valide_jusquau < aujourdhui:
            ligne.cartes_expirees += 1

    # --- Abonnements ---------------------------------------------------------
    premier_achat = {}
    actifs = defaultdict(set)
    for abo in abonnements:
        premier_achat.setdefault(abo.member_id, _date_locale(abo.created_at))
        ligne = ligne_de(abo.member_id)

        if abo.is_active and not abo.is_paused and abo.start_date <= aujourdhui <= abo.end_date:
            actifs[id(ligne)].add(abo.member_id)

        if abo.start_date <= fin and abo.end_date >= debut:
            ligne._membres_abonnes.add(abo.member_id)

        if debut <= _date_locale(abo.created_at) <= fin:
            ligne.ventes += 1

    for member_id, date_achat in premier_achat.items():
        if debut <= date_achat <= fin:
            ligne_de(member_id).nouveaux += 1

    for ligne in lignes.values():
        ligne.actifs = len(actifs[id(ligne)])
        ligne.abonnes_periode = len(ligne._membres_abonnes)

    # --- Renouvellement ------------------------------------------------------
    # Un abonnement etudiant termine dans la periode est « renouvele » si le
    # meme membre a pris un autre abonnement (n'importe quelle formule) apres
    # lui, commencant au plus tard 30 jours apres sa fin. Un renouvellement
    # anticipe compte : il commence avant la fin.
    suivants = defaultdict(list)
    for abo in MemberSubscription.objects.filter(
        gym=gym, member_id__in=etudiants
    ).only("id", "member_id", "created_at", "start_date"):
        suivants[abo.member_id].append(abo)

    fin_observable = min(fin, aujourdhui - timedelta(days=1))
    for abo in abonnements:
        if not (debut <= abo.end_date <= fin_observable):
            continue
        ligne = ligne_de(abo.member_id)
        ligne.termines += 1
        limite = abo.end_date + timedelta(days=DELAI_RENOUVELLEMENT_JOURS)
        if any(
            autre.pk != abo.pk
            and autre.created_at > abo.created_at
            and autre.start_date <= limite
            for autre in suivants[abo.member_id]
        ):
            ligne.renouveles += 1

    # --- Recettes ------------------------------------------------------------
    # Ce que la caisse a reellement encaisse pour des formules etudiant, en
    # francs : la meme lecture que le rapport financier (Payment.recettes).
    paiements = (
        Payment.objects.filter(gym=gym, subscription__plan_id__in=formules)
        .recettes()
        .filter(created_at__date__range=(debut, fin))
        .values_list("subscription__member_id", "amount_cdf")
    )
    for member_id, montant in paiements:
        ligne_de(member_id).recettes_cdf += montant or Decimal("0.00")
    # Les corrections de formule et les remboursements se deduisent le jour ou
    # ils sont faits, comme dans le rapport financier.
    retraits = (
        Payment.objects.filter(gym=gym, subscription__plan_id__in=formules)
        .contre_recettes()
        .filter(created_at__date__range=(debut, fin))
        .values_list("subscription__member_id", "amount_cdf")
    )
    for member_id, montant in retraits:
        ligne_de(member_id).recettes_cdf -= montant or Decimal("0.00")

    # --- Frequentation -------------------------------------------------------
    # Les entrees accordees, sans les retours du meme jour ni le personnel :
    # les memes regles que la frequentation du tableau de bord.
    passages = (
        AccessLog.objects.filter(gym=gym, member_id__in=etudiants, access_granted=True, is_return=False)
        .entrees()
        .hors_personnel()
        .filter(check_in_time__date__range=(debut, fin))
        .values_list("member_id", flat=True)
    )
    for member_id in passages:
        ligne_de(member_id).passages += 1

    # --- Total ----------------------------------------------------------------
    total = LigneUniversite(universite=None)
    for ligne in lignes.values():
        for champ in ("etudiants", "actifs", "abonnes_periode", "nouveaux", "ventes",
                      "recettes_cdf", "termines", "renouveles", "passages", "non_verifies",
                      "cartes_expirees"):
            setattr(total, champ, getattr(total, champ) + getattr(ligne, champ))

    resultat = sorted(
        (l for pk, l in lignes.items() if pk is not NON_RENSEIGNEE and not l.est_vide),
        key=lambda l: (-l.actifs, -l.etudiants, l.libelle.lower()),
    )
    if not lignes[NON_RENSEIGNEE].est_vide:
        resultat.append(lignes[NON_RENSEIGNEE])
    return resultat, total


def a_rattacher(gym):
    """
    Les membres qui ont achete une formule etudiant sans etre rattaches.

    C'est la liste de reprise des etudiants deja inscrits avant ce module, et le
    filet pour ceux qui passeraient entre les mailles. Les plus recents d'abord :
    ce sont eux qu'on a le plus de chances de revoir a l'accueil.
    """
    from members.models import Member

    formules = FormuleEtudiant.objects.filter(gym=gym).values_list("plan_id", flat=True)
    return (
        Member.objects.filter(gym=gym, subscriptions__plan_id__in=formules)
        .exclude(profil_etudiant__isnull=False)
        .distinct()
        .order_by("first_name", "last_name")
    )


def resume_tableau_de_bord(gym, debut, fin, aujourdhui=None):
    """
    Le bloc « Formule etudiant » du tableau de bord, sur la periode affichee.

    ``None`` tant qu'aucune formule n'est marquee etudiant : un bloc vide sur
    le tableau de bord d'une salle qui ne s'en sert pas serait du bruit.
    """
    if not FormuleEtudiant.objects.filter(gym=gym).exists():
        return None
    lignes, total = calculer(gym, debut, fin, aujourdhui=aujourdhui)
    universites = [l for l in lignes if l.universite]
    return {
        "total": total,
        "top": sorted(universites, key=lambda l: (-l.actifs, -l.ventes, l.libelle.lower()))[:3],
        "a_rattacher": a_rattacher(gym).count(),
    }
