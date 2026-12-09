"""
Une formule de N jours donne exactement N jours d'acces.

La date de fin d'un abonnement est incluse (le membre entre encore ce
jour-la). Avant cette correction, la fin etait posee a debut + N : 30 jours
achetes le 1er decembre ouvraient la porte jusqu'au 31 inclus, soit 31 jours.

On verifie ici la vente, l'entree au portique, les jours restants affiches,
le report d'un renouvellement anticipe et la pause / reprise : apres une
reprise, le membre retrouve exactement les jours qu'il lui restait.
"""

from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from access.views import _member_has_valid_access
from compte.models import User
from members.models import Member
from organizations.models import Gym, Organization
from pos.models import CashRegister
from pos.services import record_subscription_payment
from subscriptions.models import MemberSubscription, SubscriptionPlan, fin_de_periode


@contextmanager
def le(jour, heure=10):
    """Fige l'horloge de l'application au ``jour`` donne, a ``heure`` locale."""
    instant = timezone.make_aware(datetime(jour.year, jour.month, jour.day, heure, 0))
    with patch("django.utils.timezone.now", return_value=instant), patch(
        "access.views.now", return_value=instant
    ):
        yield


class DureeDesFormulesTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Org Duree", slug="org-duree")
        self.gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Duree",
            slug="gym-duree",
            subdomain="gym-duree",
        )
        self.owner = User.objects.create_user(
            username="owner-duree",
            password="pass12345",
            owned_organization=self.organization,
        )
        self.mensuel = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", duration_days=30, price=Decimal("30.00")
        )
        self.journee = SubscriptionPlan.objects.create(
            gym=self.gym, name="Seance", duration_days=1, price=Decimal("3.00")
        )
        self.member = Member.objects.create(
            gym=self.gym,
            first_name="Exact",
            last_name="Duree",
            phone="+243890000777",
        )
        CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.owner,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )

    def _vendre(self, plan=None, **kwargs):
        abonnement, _ = record_subscription_payment(
            gym=self.gym,
            member=self.member,
            plan=plan or self.mensuel,
            currency="USD",
            method="cash",
            created_by=self.owner,
            **kwargs,
        )
        return abonnement

    def _entre(self, jour):
        with le(jour):
            autorise, _ = _member_has_valid_access(Member.objects.get(pk=self.member.pk))
        return autorise

    # --- Le calcul -------------------------------------------------------------------

    def test_fin_de_periode_compte_le_premier_jour(self):
        self.assertEqual(fin_de_periode(date(2026, 12, 1), 30), date(2026, 12, 30))
        self.assertEqual(fin_de_periode(date(2026, 12, 1), 1), date(2026, 12, 1))
        self.assertEqual(fin_de_periode(date(2026, 12, 1), 365), date(2027, 11, 30))

    # --- La vente ----------------------------------------------------------------------

    def test_trente_jours_achetes_le_1er_decembre_finissent_le_30(self):
        with le(date(2026, 12, 1)):
            abonnement = self._vendre()

        self.assertEqual(abonnement.start_date, date(2026, 12, 1))
        self.assertEqual(abonnement.end_date, date(2026, 12, 30))

    def test_le_membre_entre_le_30e_jour_et_plus_le_31e(self):
        with le(date(2026, 12, 1)):
            self._vendre()

        self.assertTrue(self._entre(date(2026, 12, 1)))
        self.assertTrue(self._entre(date(2026, 12, 30)))
        self.assertFalse(self._entre(date(2026, 12, 31)))

    def test_une_formule_d_un_jour_vaut_pour_le_jour_meme(self):
        # Debut et fin le meme jour : le modele l'accepte desormais.
        with le(date(2026, 12, 1)):
            abonnement = self._vendre(plan=self.journee)

        self.assertEqual(abonnement.start_date, abonnement.end_date)
        self.assertTrue(self._entre(date(2026, 12, 1)))
        self.assertFalse(self._entre(date(2026, 12, 2)))

    def test_une_vente_payee_d_avance_dure_aussi_n_jours(self):
        with le(date(2026, 12, 1)):
            abonnement = self._vendre(start_date=date(2026, 12, 15))

        self.assertEqual(abonnement.end_date, date(2027, 1, 13))
        self.assertEqual((abonnement.end_date - abonnement.start_date).days + 1, 30)

    def test_les_jours_restants_affiches_partent_de_30(self):
        with le(date(2026, 12, 1)):
            self._vendre()
            self.assertEqual(Member.objects.get(pk=self.member.pk).days_remaining, 30)
        with le(date(2026, 12, 30)):
            # Dernier jour : il reste ce jour-la, pas zero.
            self.assertEqual(Member.objects.get(pk=self.member.pk).days_remaining, 1)

    # --- Le renouvellement anticipe ---------------------------------------------------

    def test_le_renouvellement_ajoute_n_jours_apres_l_ancienne_fin(self):
        # Le 5 decembre, il reste 6 jours (du 5 au 10 inclus). On rachete 30
        # jours : 36 jours d'acces au total, jusqu'au 9 janvier inclus.
        MemberSubscription.objects.create(
            gym=self.gym,
            member=self.member,
            plan=self.mensuel,
            start_date=date(2026, 11, 11),
            end_date=date(2026, 12, 10),
            is_active=True,
        )
        with le(date(2026, 12, 5)):
            abonnement = self._vendre()

        self.assertEqual(abonnement.start_date, date(2026, 12, 5))
        self.assertEqual(abonnement.end_date, date(2027, 1, 9))
        self.assertEqual((abonnement.end_date - abonnement.start_date).days + 1, 6 + 30)

    def test_un_abonnement_vendu_avant_la_correction_garde_ses_jours(self):
        # Aucune donnee n'est reecrite : un abonnement deja vendu a l'ancienne
        # regle (fin = debut + 30) garde sa fin, et un renouvellement anticipe
        # en reporte tous les jours.
        ancien = MemberSubscription.objects.create(
            gym=self.gym,
            member=self.member,
            plan=self.mensuel,
            start_date=date(2026, 11, 10),
            end_date=date(2026, 12, 10),
            is_active=True,
        )
        with le(date(2026, 12, 1)):
            self.assertEqual(
                MemberSubscription.objects.get(pk=ancien.pk).end_date, date(2026, 12, 10)
            )
            abonnement = self._vendre()

        self.assertEqual(abonnement.end_date, date(2026, 12, 10) + timedelta(days=30))

    # --- Pause et reprise ---------------------------------------------------------------

    def test_la_reprise_rend_exactement_les_jours_restants(self):
        with le(date(2026, 12, 1)):
            abonnement = self._vendre()

        # Pause le 10 au matin : il restait 21 jours (du 10 au 30 inclus).
        with le(date(2026, 12, 10), heure=8):
            abonnement.is_paused = True
            abonnement.paused_at = timezone.now()
            abonnement.save()

        self.assertFalse(self._entre(date(2026, 12, 12)))

        # Reprise le 15 a la meme heure : 5 jours de pause rendus.
        with le(date(2026, 12, 15), heure=8):
            rendus = abonnement.resume_subscription()

        abonnement.refresh_from_db()
        self.assertEqual(rendus, 5)
        self.assertEqual(abonnement.end_date, date(2027, 1, 4))
        # Du 15 decembre au 4 janvier inclus : les 21 jours qui restaient.
        self.assertEqual((abonnement.end_date - date(2026, 12, 15)).days + 1, 21)
        self.assertTrue(self._entre(date(2027, 1, 4)))
        self.assertFalse(self._entre(date(2027, 1, 5)))

    def test_une_pause_reprise_le_meme_jour_ne_change_rien(self):
        with le(date(2026, 12, 1)):
            abonnement = self._vendre()

        with le(date(2026, 12, 10), heure=8):
            abonnement.is_paused = True
            abonnement.paused_at = timezone.now()
            abonnement.save()
        with le(date(2026, 12, 10), heure=17):
            rendus = abonnement.resume_subscription()

        abonnement.refresh_from_db()
        self.assertEqual(rendus, 0)
        self.assertEqual(abonnement.end_date, date(2026, 12, 30))
