"""
Le changement de formule vers une formule plus chere, de la caisse au rapport.

Le cas reel : un membre souscrit la formule étudiant, on decouvre qu'il n'est
pas étudiant, il verse la difference et passe en standard.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.urls import reverse

from core.accounting_reports import build_accounting_report, build_subscription_rows
from core.views import _revenu_net, _revenu_par_formule
from etudiants import services as etudiants_services
from etudiants import statistiques
from etudiants.tests import Base
from pos.models import CashRegister, Payment
from pos.services import record_subscription_payment
from subscriptions import annulations, complements, corrections
from subscriptions.models import MemberSubscription, SubscriptionCorrection

TAUX = Decimal("2800.00")


class ComplementBase(Base):
    def setUp(self):
        super().setUp()
        self.caissier = self.employe("cashier")
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissier,
            opening_amount=Decimal("0.00"), exchange_rate=TAUX,
        )
        self.ada = self.membre("Ada")
        etudiants_services.rattacher(member=self.ada, universite=self.unikin)
        # Étudiant 20 USD ; la formule ordinaire (Mensuel) en vaut 40.
        self.abo, self.vente = self.vendre(self.ada, self.plan_etudiant)
        self.periode = {
            "start_date": self.today, "end_date": self.today, "label": "", "key": "day",
        }

    def vendre(self, membre, plan, methode="cash"):
        return record_subscription_payment(
            gym=self.gym, member=membre, plan=plan, currency="USD",
            method=methode, created_by=self.caissier,
        )

    def corriger(self, plan=None, **options):
        return corrections.corriger_formule(
            self.abo, plan or self.plan_normal, "N'est pas étudiant", self.owner,
            acquitte=True, **options,
        )

    def encaisser(self, devise="USD", methode="cash"):
        return complements.encaisser(
            self.abo, register=self.caisse, currency=devise, method=methode, par=self.caissier
        )

    def reste(self):
        complement = complements.complement_de(self.abo)
        return complement.montant_usd if complement else None


class ComplementTests(ComplementBase):
    def test_la_correction_laisse_un_complement_visible(self):
        trace = self.corriger()

        self.assertEqual(trace.reste_a_encaisser, Decimal("20.00") * TAUX)
        self.assertEqual(trace.prix_usd, Decimal("40.00"))
        [complement] = complements.a_encaisser(self.gym)
        self.assertEqual(complement.montant_usd, Decimal("20.00"))
        self.assertFalse(complement.a_verifier)

    def test_l_encaisser_aligne_la_caisse_et_le_solde(self):
        self.corriger()
        paiement = self.encaisser()

        self.assertEqual(paiement.description, "Complément de formule : Étudiant → Mensuel")
        self.assertEqual(self.caisse.expected_total(), Decimal("40.00") * TAUX)
        self.assertIsNone(self.reste())
        self.vente.refresh_from_db()
        self.assertEqual(self.vente.amount_usd, Decimal("20.00"))

    def test_encaisser_dans_le_meme_geste(self):
        trace = self.corriger(complement_methode="mobile_money", complement_devise="CDF")

        self.assertEqual(trace.reste_a_encaisser, 0)
        self.assertEqual(trace.complement.amount, Decimal("56000.00"))
        self.assertEqual(trace.complement.method, "mobile_money")
        # Hors tiroir : seules les especes de la vente y sont attendues.
        self.assertEqual(self.caisse.expected_total(), Decimal("20.00") * TAUX)
        self.assertIsNone(self.reste())

    def test_sans_caisse_ouverte_rien_ne_bouge(self):
        CashRegister.objects.filter(pk=self.caisse.pk).update(is_closed=True)

        with self.assertRaises(ValidationError):
            self.corriger(complement_methode="cash")

        self.abo = MemberSubscription.objects.get(pk=self.abo.pk)
        self.assertEqual(self.abo.plan, self.plan_etudiant)
        self.assertFalse(SubscriptionCorrection.objects.exists())

    def test_un_second_encaissement_est_refuse(self):
        self.corriger()
        self.encaisser()

        with self.assertRaises(ValidationError):
            self.encaisser()
        self.assertEqual(Payment.objects.filter(subscription=self.abo).count(), 2)

    def test_un_taux_different_ne_laisse_pas_de_reste(self):
        self.corriger()
        CashRegister.objects.filter(pk=self.caisse.pk).update(exchange_rate=Decimal("2873.33"))
        self.caisse.refresh_from_db()

        paiement = self.encaisser(devise="CDF")

        self.assertEqual(paiement.amount_cdf, Decimal("57466.60"))
        self.assertIsNone(self.reste())

    def test_une_hausse_de_tarif_ne_cree_pas_de_dette(self):
        self.corriger(complement_methode="cash")
        self.plan_normal.price = Decimal("60.00")
        self.plan_normal.save()

        self.assertIsNone(self.reste())

    def test_revenir_a_l_ancienne_formule_retire_le_complement(self):
        self.corriger(complement_methode="cash")
        self.corriger(self.plan_etudiant)

        self.assertEqual(complements.paye_net_usd(self.abo), Decimal("20.00"))
        # Et repasser en ordinaire redoit la difference, deja retiree une fois.
        self.corriger()
        self.assertEqual(self.reste(), Decimal("20.00"))

    def test_un_abonnement_annule_ne_doit_plus_rien(self):
        self.corriger()
        annulations.annuler(self.abo, "Départ", self.owner)

        self.assertEqual(complements.a_encaisser(self.gym, avec_a_verifier=True), [])

    def test_un_abonnement_offert_ne_doit_rien(self):
        Payment.objects.filter(pk=self.vente.pk).update(offert=True, amount=0, amount_cdf=0)
        self.corriger()

        self.assertIsNone(self.reste())

    def test_classer_ne_touche_pas_la_caisse_et_ne_reveille_rien(self):
        # Une ancienne correction du meme abonnement ne doit pas remonter.
        self.corriger()
        self.corriger(self.plan_etudiant)
        self.corriger()
        complements.classer(self.abo, "Geste commercial", self.owner)

        self.assertEqual(complements.a_encaisser(self.gym, avec_a_verifier=True), [])
        self.assertEqual(self.caisse.expected_total(), Decimal("20.00") * TAUX)

    def test_une_correction_ancienne_ne_se_montre_qu_au_proprietaire(self):
        self.corriger()
        SubscriptionCorrection.objects.update(prix_usd=None)

        self.assertEqual(complements.a_encaisser(self.gym), [])
        [ancien] = complements.a_encaisser(self.gym, avec_a_verifier=True)
        self.assertTrue(ancien.a_verifier)
        self.assertEqual(ancien.montant_usd, Decimal("20.00"))


class RapportsAlignesTests(ComplementBase):
    def revenus_par_formule(self):
        return {
            ligne["plan__name"]: ligne["revenue"]
            for ligne in MemberSubscription.objects.filter(gym=self.gym)
            .values("plan__name").annotate(revenue=_revenu_par_formule())
        }

    def test_le_complement_entre_dans_tous_les_rapports(self):
        self.corriger(complement_methode="cash")
        attendu = Decimal("40.00") * TAUX

        self.assertEqual(_revenu_net(self.gym), attendu)
        self.assertEqual(self.revenus_par_formule(), {"Mensuel": attendu})
        [ligne] = build_subscription_rows(self.gym, self.periode)
        self.assertEqual((ligne["description"], ligne["amount_cdf"]), ("Mensuel", attendu))

    def test_une_formule_moins_chere_est_nette_dans_les_rapports(self):
        self.abo, _ = self.vendre(self.membre("Zoe"), self.plan_normal)
        self.corriger(self.plan_etudiant)
        attendu = Decimal("20.00") * TAUX

        self.assertEqual(self.revenus_par_formule(), {"Étudiant": attendu * 2})
        self.assertEqual(
            [l["amount_cdf"] for l in build_subscription_rows(self.gym, self.periode)],
            [attendu, attendu],
        )
        _, total = statistiques.calculer(self.gym, self.today, self.today)
        self.assertEqual(total.recettes_cdf, attendu * 2)

    def test_le_journal_dit_que_la_formule_a_ete_corrigee(self):
        self.corriger(complement_methode="cash")

        lignes = build_accounting_report(self.gym, self.periode)["journal_rows"]

        self.assertEqual(
            [l["description"] for l in lignes],
            ["Abonnement: Étudiant - Formule corrigée en : Mensuel",
             "Complément de formule : Étudiant → Mensuel"],
        )

    def test_le_membre_sort_des_statistiques_etudiant(self):
        _, avant = statistiques.calculer(self.gym, self.today, self.today)
        self.assertEqual((avant.etudiants, avant.ventes), (1, 1))

        self.corriger(complement_methode="cash")

        lignes, total = statistiques.calculer(self.gym, self.today, self.today)
        self.assertEqual(lignes, [])
        self.assertEqual((total.etudiants, total.non_verifies, total.recettes_cdf), (0, 0, 0))

    def test_un_vrai_etudiant_revenu_reste_compte(self):
        self.corriger()
        self.corriger(self.plan_etudiant)

        _, total = statistiques.calculer(self.gym, self.today, self.today)
        self.assertEqual(total.etudiants, 1)


class EcransTests(ComplementBase):
    def url(self):
        return reverse("pos:encaisser_complement", args=[self.abo.pk])

    def test_le_caissier_encaisse_depuis_la_caisse(self):
        self.corriger()
        self.connecter(self.caissier)

        page = self.client.get(reverse("pos:cashier_dashboard"))
        self.assertContains(page, "Compléments à encaisser")
        self.assertNotContains(page, 'value="classer"')

        self.client.post(self.url(), {"method": "cash", "currency": "USD"})
        self.assertIsNone(self.reste())
        page = self.client.get(reverse("pos:cashier_dashboard"))
        self.assertNotContains(page, "Compléments à encaisser")
        self.assertContains(page, "formule corrigée ensuite")

    def test_seul_le_proprietaire_classe_ou_tranche_un_ancien_cas(self):
        self.corriger()
        self.connecter(self.caissier)
        reponse = self.client.post(self.url(), {"action": "classer", "motif": "x"})
        self.assertEqual(reponse.status_code, 403)

        SubscriptionCorrection.objects.update(prix_usd=None)
        self.assertEqual(self.client.post(self.url(), {"method": "cash"}).status_code, 403)
        self.assertEqual(self.reste(), Decimal("20.00"))

        self.connecter(self.owner)
        self.client.post(self.url(), {"action": "classer", "motif": "Déjà encaissé"})
        self.assertIsNone(self.reste())

    def test_une_autre_salle_est_introuvable(self):
        self.corriger()
        MemberSubscription.objects.filter(pk=self.abo.pk).update(gym=self._autre_salle())
        self.connecter(self.caissier)
        self.assertEqual(self.client.post(self.url(), {"method": "cash"}).status_code, 404)

    def _autre_salle(self):
        from organizations.models import Gym

        return Gym.objects.create(
            organization=self.org, name="Voisine", slug="voisine-c", subdomain="voisine-c"
        )

    def test_la_correction_encaisse_depuis_la_fiche(self):
        self.connecter(self.owner)
        fiche = self.client.get(reverse("members:member_detail", args=[self.ada.pk])).json()
        self.assertEqual(fiche["subscriptions"][0]["plan_gaps"][str(self.plan_normal.pk)], "20.00")

        reponse = self.client.post(
            reverse("subscriptions:correct_subscription_plan", args=[self.abo.pk]),
            {"plan": self.plan_normal.pk, "reason": "N'est pas étudiant",
             "complement_method": "cash", "complement_currency": "USD"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

        self.assertIn("Complément de 20.00 USD encaissé", reponse.json()["message"])
        self.assertEqual(self.caisse.expected_total(), Decimal("40.00") * TAUX)
