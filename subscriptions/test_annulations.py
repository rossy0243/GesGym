from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from compte.models import User, UserGymRole
from core.accounting_reports import accounts_for_payment
from core.views import _bilan_de_periode, _revenu_net
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization
from pos.models import CashRegister, Payment
from pos.services import record_subscription_payment
from subscriptions import annulations
from subscriptions.models import MemberSubscription, SubscriptionPlan


TAUX = Decimal("2800.00")
# 30 USD au taux de la caisse.
PRIX_CDF = Decimal("84000.00")


class _Base(TestCase):
    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Annul", slug="org-annul")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Annul",
            slug="gym-annul", subdomain="gym-annul",
        )
        for code in ("MEMBERS", "SUBSCRIPTIONS", "POS"):
            module, _ = Module.objects.get_or_create(code=code, defaults={"name": code})
            GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.mensuel = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", price=Decimal("30.00"), duration_days=30
        )
        self.member = Member.objects.create(
            gym=self.gym, first_name="Ada", last_name="Annul", phone="+243870006666",
        )
        self.proprietaire = User.objects.create_user(username="proprio-annul", password="pass12345")
        UserGymRole.objects.create(user=self.proprietaire, gym=self.gym, role="owner", is_active=True)
        self.gerant = User.objects.create_user(username="gerant-annul", password="pass12345")
        UserGymRole.objects.create(user=self.gerant, gym=self.gym, role="manager", is_active=True)

        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.gerant,
            opening_amount=Decimal("0.00"), exchange_rate=TAUX,
        )
        self.abonnement, self.vente = record_subscription_payment(
            gym=self.gym, member=self.member, plan=self.mensuel,
            currency="USD", method="cash", created_by=self.gerant,
        )

    def _annuler(self, montant=None, motif="Demenagement", methode=None):
        return annulations.annuler(
            self.abonnement, motif, self.proprietaire,
            montant_rembourse=montant, methode=methode,
        )

    def _commencer_il_y_a(self, jours):
        debut = timezone.localdate() - timedelta(days=jours)
        MemberSubscription.objects.filter(pk=self.abonnement.pk).update(
            start_date=debut, end_date=debut + timedelta(days=30)
        )
        self.abonnement.refresh_from_db()


class AnnulationTests(_Base):
    # --- Le montant ------------------------------------------------------------

    def test_paid_amount_is_the_sale_in_francs(self):
        self.assertEqual(annulations.montant_encaisse(self.abonnement), PRIX_CDF)

    def test_an_unused_subscription_proposes_a_full_refund(self):
        self.assertEqual(annulations.remboursement_propose(self.abonnement), PRIX_CDF)

    def test_the_proposal_is_prorated_on_unused_days(self):
        self._commencer_il_y_a(10)

        # 20 jours sur 30 restent.
        self.assertEqual(annulations.remboursement_propose(self.abonnement), Decimal("56000"))

    def test_a_refund_above_what_was_paid_is_refused(self):
        with self.assertRaises(ValidationError):
            self._annuler(montant=PRIX_CDF + 1)
        self.abonnement.refresh_from_db()
        self.assertTrue(self.abonnement.is_active)
        self.assertFalse(Payment.objects.filter(category="subscription_refund").exists())

    def test_a_negative_refund_is_refused(self):
        with self.assertRaises(ValidationError):
            self._annuler(montant="-10")

    def test_the_reason_is_mandatory(self):
        with self.assertRaises(ValidationError):
            self._annuler(montant=0, motif="   ")

    # --- L'abonnement ----------------------------------------------------------

    def test_cancelling_cuts_access_and_keeps_a_trace(self):
        self._annuler(montant=0)

        self.abonnement.refresh_from_db()
        self.assertFalse(self.abonnement.is_active)
        self.assertTrue(self.abonnement.is_cancelled)
        self.assertEqual(self.abonnement.cancelled_by, self.proprietaire)
        self.assertEqual(self.abonnement.cancellation_reason, "Demenagement")
        self.assertIsNone(self.member.active_subscription)

    def test_a_subscription_cannot_be_cancelled_twice(self):
        self._annuler(montant=PRIX_CDF)

        with self.assertRaises(ValidationError):
            self._annuler(montant=PRIX_CDF)
        self.assertEqual(Payment.objects.filter(category="subscription_refund").count(), 1)

    def test_a_cancelled_subscription_frees_the_period_for_a_new_one(self):
        self._annuler(montant=0)

        nouveau, _ = record_subscription_payment(
            gym=self.gym, member=self.member, plan=self.mensuel,
            currency="USD", method="cash", created_by=self.gerant,
        )
        self.assertTrue(nouveau.is_active)

    # --- L'argent --------------------------------------------------------------

    def test_without_refund_no_money_moves(self):
        self._annuler(montant=0)

        self.assertFalse(Payment.objects.filter(type="out").exists())

    def test_the_original_sale_is_never_rewritten(self):
        self._annuler(montant=PRIX_CDF)

        self.vente.refresh_from_db()
        self.assertEqual(self.vente.amount_cdf, PRIX_CDF)
        self.assertEqual(self.vente.status, "success")
        self.assertEqual(self.vente.type, "in")

    def test_the_refund_is_a_separate_exit_dated_today(self):
        resultat = self._annuler(montant="50000")

        remboursement = resultat.remboursement
        self.assertEqual(remboursement.type, "out")
        self.assertEqual(remboursement.category, "subscription_refund")
        self.assertEqual(remboursement.amount_cdf, Decimal("50000.00"))
        self.assertEqual(remboursement.method, "cash")
        self.assertEqual(remboursement.vente_corrigee, self.vente)
        self.assertEqual(remboursement.subscription, self.abonnement)
        self.assertEqual(remboursement.cash_register, self.caisse)
        self.assertEqual(timezone.localtime(remboursement.created_at).date(), timezone.localdate())

    def test_a_cash_refund_lowers_what_the_drawer_must_hold(self):
        self._annuler(montant="50000")

        self.assertEqual(self.caisse.expected_total(), PRIX_CDF - Decimal("50000"))

    def test_a_cash_refund_larger_than_the_drawer_is_refused(self):
        # Vente en mobile money : le tiroir est vide.
        autre = Member.objects.create(
            gym=self.gym, first_name="Nina", last_name="Annul", phone="+243870006667",
        )
        abonnement, _ = record_subscription_payment(
            gym=self.gym, member=autre, plan=self.mensuel,
            currency="USD", method="mobile_money", created_by=self.gerant,
        )
        self._annuler(montant=PRIX_CDF)  # vide le tiroir

        with self.assertRaises(ValidationError):
            annulations.annuler(
                abonnement, "Erreur", self.proprietaire,
                montant_rembourse=PRIX_CDF, methode="cash",
            )

    def test_the_refund_follows_the_sale_method_by_default(self):
        autre = Member.objects.create(
            gym=self.gym, first_name="Zoe", last_name="Annul", phone="+243870006668",
        )
        abonnement, _ = record_subscription_payment(
            gym=self.gym, member=autre, plan=self.mensuel,
            currency="USD", method="mobile_money", created_by=self.gerant,
        )

        resultat = annulations.annuler(
            abonnement, "Erreur", self.proprietaire, montant_rembourse=PRIX_CDF
        )

        self.assertEqual(resultat.remboursement.method, "mobile_money")
        # Le tiroir n'a jamais vu cet argent : il ne le perd pas non plus.
        self.assertEqual(self.caisse.expected_total(), PRIX_CDF)


class AnnulationRapportsTests(_Base):
    """Les rapports ne doivent pas etre biaises par un remboursement."""

    def _periode(self):
        aujourd_hui = timezone.localdate()
        return {
            "start_date": aujourd_hui,
            "end_date": aujourd_hui,
            "previous_start": aujourd_hui - timedelta(days=1),
            "previous_end": aujourd_hui - timedelta(days=1),
        }

    def test_a_refund_is_deducted_from_revenue_not_counted_as_an_expense(self):
        self._annuler(montant="50000")

        bilan = _bilan_de_periode(self.gym, self._periode())

        self.assertEqual(bilan["encaissements_bruts"], PRIX_CDF)
        self.assertEqual(bilan["remboursements"], Decimal("50000.00"))
        self.assertEqual(bilan["encaissements"], PRIX_CDF - Decimal("50000"))
        self.assertEqual(bilan["decaissements"], Decimal("0.00"))
        self.assertEqual(bilan["resultat"], PRIX_CDF - Decimal("50000"))

    def test_the_sale_day_keeps_its_revenue_the_refund_day_carries_the_deduction(self):
        hier = timezone.now() - timedelta(days=1)
        Payment.objects.filter(pk=self.vente.pk).update(created_at=hier)
        self._annuler(montant=PRIX_CDF)

        jour_vente = _revenu_net(self.gym, created_at__date=timezone.localtime(hier).date())
        jour_remboursement = _revenu_net(self.gym, created_at__date=timezone.localdate())

        self.assertEqual(jour_vente, PRIX_CDF)
        self.assertEqual(jour_remboursement, -PRIX_CDF)

    def test_the_refund_lowers_the_subscription_sales_account(self):
        resultat = self._annuler(montant="50000")

        debit, credit = accounts_for_payment(resultat.remboursement)

        self.assertEqual(debit[0], "7060")

    def test_the_refund_is_not_listed_among_expenses(self):
        self._annuler(montant="50000")

        self.assertFalse(Payment.objects.filter(gym=self.gym).sorties().exists())
        self.assertEqual(Payment.objects.filter(gym=self.gym).contre_recettes().count(), 1)


class AnnulationVueTests(_Base):
    def _connecter(self, utilisateur):
        self.client.force_login(utilisateur)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _envoyer(self, montant="84000", motif="Demenagement", methode="cash"):
        return self.client.post(
            reverse("subscriptions:cancel_subscription", args=[self.abonnement.id]),
            {"refund_amount": montant, "refund_method": methode, "reason": motif},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def test_a_manager_cannot_cancel(self):
        self._connecter(self.gerant)

        self.assertEqual(self._envoyer().status_code, 403)
        self.abonnement.refresh_from_db()
        self.assertTrue(self.abonnement.is_active)

    def test_the_owner_cancels_and_refunds(self):
        self._connecter(self.proprietaire)

        reponse = self._envoyer()

        self.assertTrue(reponse.json()["success"])
        self.assertIn("84000 CDF rembourses", reponse.json()["message"])
        self.abonnement.refresh_from_db()
        self.assertTrue(self.abonnement.is_cancelled)

    def test_an_excessive_amount_is_refused_by_the_screen(self):
        self._connecter(self.proprietaire)

        reponse = self._envoyer(montant="999999")

        self.assertEqual(reponse.status_code, 400)
        self.abonnement.refresh_from_db()
        self.assertTrue(self.abonnement.is_active)

    def test_the_member_sheet_proposes_the_prorata_to_the_owner(self):
        self._connecter(self.proprietaire)

        ligne = self.client.get(
            reverse("members:member_detail", args=[self.member.id])
        ).json()["subscriptions"][0]

        self.assertTrue(ligne["can_cancel"])
        self.assertEqual(ligne["cancellation"]["proposed_cdf"], "84000")
        self.assertEqual(ligne["cancellation"]["paid_cdf"], "84000")

    def test_the_member_sheet_hides_it_from_a_manager(self):
        self._connecter(self.gerant)

        ligne = self.client.get(
            reverse("members:member_detail", args=[self.member.id])
        ).json()["subscriptions"][0]

        self.assertFalse(ligne["can_cancel"])
        self.assertIsNone(ligne["cancellation"])

    def test_the_sheet_shows_a_cancelled_subscription(self):
        self._connecter(self.proprietaire)
        self._envoyer(montant="50000")

        ligne = self.client.get(
            reverse("members:member_detail", args=[self.member.id])
        ).json()["subscriptions"][0]

        self.assertEqual(ligne["state"], "Annule")
        self.assertFalse(ligne["can_cancel"])
        self.assertEqual(ligne["cancellation"]["refunded_cdf"], "50000")
