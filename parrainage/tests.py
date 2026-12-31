from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from compte.models import User, UserGymRole
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization
from pos.models import CashRegister, Payment
from pos.services import record_subscription_payment
from subscriptions import annulations, complements, corrections
from subscriptions.models import MemberSubscription, SubscriptionPlan

from . import services
from .models import CodePromo, Partenaire, UtilisationCode


class Base(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Org Promo", slug="org-promo")
        self.gym = Gym.objects.create(
            organization=self.org, name="Gym Promo", slug="gym-promo", subdomain="gym-promo"
        )
        for code in ("MEMBERS", "POS", "SUBSCRIPTIONS"):
            module, _ = Module.objects.get_or_create(code=code, defaults={"name": code})
            GymModule.objects.get_or_create(
                gym=self.gym, module=module, defaults={"is_active": True}
            )
        self.owner = User.objects.create_user(
            username="owner-promo", password="pass12345", owned_organization=self.org
        )
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.owner, opening_amount=0, exchange_rate=Decimal("2800")
        )
        self.plan = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", duration_days=30, price=Decimal("40.00")
        )
        self.grand = SubscriptionPlan.objects.create(
            gym=self.gym, name="Premium", duration_days=30, price=Decimal("100.00")
        )
        self.coach = Partenaire.objects.create(gym=self.gym, nom="Coach Marie")
        self.member = self.membre()
        self.today = timezone.localdate()

    def membre(self, prenom="Ada"):
        n = Member.objects.count()
        return Member.objects.create(
            gym=self.gym, first_name=prenom, last_name="Test", phone=f"+24382000{n:04d}"
        )

    def code(self, code="MARIE10", valeur="10", formules=(), **champs):
        promo = CodePromo.objects.create(gym=self.gym, code=code, valeur=Decimal(valeur), **champs)
        promo.formules.set(formules)
        return promo

    def vendre(self, code="MARIE10", member=None, plan=None, currency="USD", **options):
        return record_subscription_payment(
            gym=self.gym, member=member or self.member, plan=plan or self.plan,
            currency=currency, method="cash", created_by=self.owner, code_promo=code, **options,
        )

    def refuse(self, morceau, **options):
        avant = Payment.objects.count()
        with self.assertRaises(ValidationError) as erreur:
            self.vendre(**options)
        self.assertIn(morceau, erreur.exception.messages[0])
        self.assertEqual(Payment.objects.count(), avant)

    def connecter(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def employe(self, role):
        user = User.objects.create_user(username=f"{role}-promo", password="pass12345")
        UserGymRole.objects.create(user=user, gym=self.gym, role=role, is_active=True)
        return user


class VenteTests(Base):
    def test_pourcentage_en_dollars(self):
        self.code(partenaire=self.coach)
        abonnement, paiement = self.vendre(code=" marie 10 ")
        self.assertEqual(paiement.amount, Decimal("36.00"))
        self.assertIn("MARIE10, -10 %", paiement.description)
        trace = abonnement.utilisation_code
        self.assertEqual((trace.prix_normal_usd, trace.reduction_usd), (Decimal("40.00"), Decimal("4.00")))
        self.assertEqual(trace.payment, paiement)

    def test_montant_fixe_en_francs(self):
        self.code(type_reduction=CodePromo.MONTANT, valeur="5")
        _, paiement = self.vendre(currency="CDF")
        self.assertEqual(paiement.amount_cdf, Decimal("98000.00"))
        self.assertEqual(self.caisse.expected_total(), Decimal("98000.00"))

    def test_sans_code_rien_ne_change(self):
        _, paiement = self.vendre(code="")
        self.assertEqual(paiement.amount, Decimal("40.00"))
        self.assertEqual(paiement.description, "Abonnement: Mensuel")
        self.assertFalse(UtilisationCode.objects.exists())

    def test_refus_simples(self):
        demain = self.today + timedelta(days=1)
        hier = self.today - timedelta(days=1)
        self.code("OFF", est_actif=False)
        self.code("DEMAIN", debut=demain)
        self.code("HIER", debut=hier - timedelta(days=5), fin=hier)
        self.code("PREMIUM", formules=[self.grand])
        self.code("TROP", type_reduction=CodePromo.MONTANT, valeur="40")
        self.refuse("n'existe pas", code="INCONNU")
        self.refuse("désactivé", code="OFF")
        self.refuse("à partir du", code="DEMAIN")
        self.refuse("expiré", code="HIER")
        self.refuse("ne vaut pas pour la formule", code="PREMIUM")
        self.refuse("couvre tout le prix", code="TROP")

    def test_le_dernier_jour_est_inclus(self):
        self.code(fin=self.today)
        self.vendre()

    def test_code_d_une_autre_salle_refuse(self):
        autre = Gym.objects.create(organization=self.org, name="B", slug="b", subdomain="b")
        CodePromo.objects.create(gym=autre, code="MARIE10", valeur=10)
        self.refuse("n'existe pas")

    def test_offert_et_code_ne_se_melangent_pas(self):
        self.code()
        self.refuse("ne prend pas de code", offert=True, motif="Geste")

    def test_une_fois_par_membre_et_limite(self):
        self.code(limite_utilisations=2)
        self.vendre()
        self.refuse("déjà utilisé", plan=self.grand)
        self.vendre(member=self.membre("Bea"))
        self.refuse("maximum", member=self.membre("Cleo"))

    def test_double_clic_annonce_un_doublon(self):
        self.code()
        self.vendre()
        with self.assertRaises(ValidationError) as erreur:
            self.vendre()
        self.assertEqual(erreur.exception.code, "doublon_abonnement")

    def test_public(self):
        self.code("MARS", public=CodePromo.PUBLIC_FEMMES)
        self.member.sex = ""
        self.refuse("Complétez sa fiche", code="MARS")
        self.member.sex = "M"
        self.refuse("réservé aux femmes", code="MARS")
        self.member.sex = "F"
        promo = services.verifier(
            gym=self.gym, member=self.member, plan=self.plan, code="MARS"
        )
        self.assertEqual(promo.prix, Decimal("36.00"))


class MomentTests(Base):
    def abonnement(self, restants):
        return MemberSubscription.objects.create(
            gym=self.gym, member=self.member, plan=self.grand,
            start_date=self.today - timedelta(days=20),
            end_date=self.today + timedelta(days=restants),
        )

    def test_reabonnement_avant_la_fin(self):
        self.code("FIDELE", moment=CodePromo.MOMENT_REABONNEMENT)
        self.refuse("pas d'abonnement en cours", code="FIDELE")
        ancien = self.abonnement(5)
        nouveau, paiement = self.vendre(code="FIDELE")
        self.assertEqual(paiement.amount, Decimal("36.00"))
        # Les jours restants sont toujours reportes.
        self.assertEqual(nouveau.end_date, ancien.end_date + timedelta(days=30))

    def test_le_dernier_jour_compte_encore(self):
        self.code("FIDELE", moment=CodePromo.MOMENT_REABONNEMENT)
        self.abonnement(0)
        self.vendre(code="FIDELE")

    def test_abonnement_termine_hier_refuse(self):
        self.code("FIDELE", moment=CodePromo.MOMENT_REABONNEMENT)
        self.abonnement(-1)
        self.refuse("pas d'abonnement en cours", code="FIDELE")

    def test_derniers_jours(self):
        self.code("FIDELE", moment=CodePromo.MOMENT_REABONNEMENT, jours_avant_fin=7)
        abonnement = self.abonnement(8)
        self.refuse("il reste 8 jours", code="FIDELE")
        MemberSubscription.objects.filter(pk=abonnement.pk).update(
            end_date=self.today + timedelta(days=7)
        )
        self.vendre(code="FIDELE")

    def test_premier_abonnement(self):
        self.code("BIENVENUE", moment=CodePromo.MOMENT_NOUVEAU)
        self.abonnement(-1)
        self.refuse("premier abonnement", code="BIENVENUE")
        self.vendre(code="BIENVENUE", member=self.membre("Bea"))


class ApresVenteTests(Base):
    def test_changement_de_formule_garde_la_reduction(self):
        self.code()
        abonnement, _ = self.vendre(plan=self.grand)
        _, ecart = corrections.ecart_de_prix(abonnement, self.plan)
        self.assertEqual(ecart, Decimal("54.00"))

    def test_changement_vers_une_formule_non_couverte(self):
        self.code(formules=[self.grand])
        abonnement, _ = self.vendre(plan=self.grand)
        _, ecart = corrections.ecart_de_prix(abonnement, self.plan)
        self.assertEqual(ecart, Decimal("50.00"))

    def test_complement_d_une_vente_avec_code(self):
        """Mensuel a 36 $ corrige en Premium a 90 $ : il reste 54 $, pas 60 $."""
        self.code()
        abonnement, _ = self.vendre()
        corrections.corriger_formule(abonnement, self.grand, "Pas mensuel", self.owner)

        complement = complements.complement_de(abonnement)
        self.assertEqual(complement.montant_usd, Decimal("54.00"))

        paiement = complements.encaisser(
            abonnement, register=self.caisse, currency="USD", method="cash", par=self.owner
        )
        self.assertEqual(paiement.amount_usd, Decimal("54.00"))
        self.assertIsNone(complements.complement_de(abonnement))
        self.assertEqual(
            services.encaisse_par_abonnement([abonnement.pk])[abonnement.pk],
            Decimal("90.00") * 2800,
        )

    def test_modifier_le_code_ne_reecrit_pas_la_vente(self):
        promo = self.code()
        abonnement, _ = self.vendre()
        promo.valeur = 50
        promo.save()
        self.assertEqual(services.prix_du(abonnement, self.plan), Decimal("36.00"))

    def test_annuler_libere_le_code(self):
        self.code(limite_utilisations=1)
        abonnement, _ = self.vendre()
        self.assertEqual(annulations.montant_encaisse(abonnement), Decimal("36.00") * 2800)
        annulations.annuler(abonnement, "Erreur", self.owner, montant_rembourse="100800")
        self.vendre(plan=self.grand)

    def test_supprimer_la_seule_formule_desactive_le_code(self):
        promo = self.code(formules=[self.grand])
        self.grand.delete()
        promo.refresh_from_db()
        self.assertFalse(promo.est_actif)

    def test_supprimer_la_salle_et_purger(self):
        from core.purge import purger

        self.code(partenaire=self.coach)
        self.vendre()
        purger(self.gym)
        self.assertFalse(UtilisationCode.objects.exists())
        self.assertTrue(CodePromo.objects.exists())
        self.gym.delete()
        self.assertFalse(CodePromo.objects.exists())


class CodeModelTests(Base):
    def test_validations(self):
        self.code()
        for champs in (
            {"code": "marie10"}, {"code": "ÉTÉ"}, {"code": "AB"},
            {"code": "CENT", "valeur": "100"}, {"code": "ZERO", "valeur": "0"},
            {"code": "DATES", "fin": self.today - timedelta(days=1)},
        ):
            with self.subTest(champs), self.assertRaises(ValidationError):
                self.code(**champs)


class EcranTests(Base):
    def test_seuls_proprietaire_et_manager_gerent_les_codes(self):
        promo = self.code()
        adresses = [
            reverse("parrainage:codes"), reverse("parrainage:suivi"),
            reverse("parrainage:code_nouveau"), reverse("parrainage:partenaire_nouveau"),
            reverse("parrainage:code_modifier", args=[promo.pk]),
        ]
        for role, attendu in (("manager", 200), ("reception", 403), ("cashier", 403)):
            self.connecter(self.employe(role))
            for adresse in adresses:
                with self.subTest(role=role, adresse=adresse):
                    self.assertEqual(self.client.get(adresse).status_code, attendu)
        self.assertEqual(
            self.client.post(reverse("parrainage:code_basculer", args=[promo.pk])).status_code, 403
        )

    def test_creer_modifier_desactiver(self):
        self.connecter(self.owner)
        donnees = {
            "code": "mars-femme", "libelle": "Mois de la femme", "partenaire": "",
            "type_reduction": "pourcentage", "valeur": "10", "debut": "2027-03-01",
            "fin": "2027-03-31", "public": "F", "moment": "tous",
            "formules": [self.plan.pk], "une_fois_par_membre": "on",
        }
        self.client.post(reverse("parrainage:code_nouveau"), donnees)
        promo = CodePromo.objects.get()
        self.assertEqual((promo.code, promo.public, promo.created_by), ("MARS-FEMME", "F", self.owner))
        self.assertEqual(list(promo.formules.all()), [self.plan])
        self.client.post(
            reverse("parrainage:code_modifier", args=[promo.pk]), {**donnees, "valeur": "15"}
        )
        self.client.post(reverse("parrainage:code_basculer", args=[promo.pk]))
        promo.refresh_from_db()
        self.assertEqual((promo.valeur, promo.est_actif), (Decimal("15"), False))
        reponse = self.client.post(reverse("parrainage:code_nouveau"), donnees)
        self.assertContains(reponse, "Ce code existe déjà.")

    def test_code_d_une_autre_salle_introuvable(self):
        autre = Gym.objects.create(organization=self.org, name="B", slug="b", subdomain="b")
        promo = CodePromo.objects.create(gym=autre, code="AILLEURS", valeur=10)
        self.connecter(self.owner)
        self.assertEqual(
            self.client.get(reverse("parrainage:code_modifier", args=[promo.pk])).status_code, 404
        )

    def test_la_reception_applique_un_code(self):
        self.code(partenaire=self.coach)
        reception = self.employe("reception")
        CashRegister.objects.create(
            gym=self.gym, opened_by=reception, opening_amount=0, exchange_rate=Decimal("2800")
        )
        self.connecter(reception)
        self.assertContains(self.client.get(reverse("pos:cashier_dashboard")), "codePromoInput")
        apercu = self.client.get(reverse("parrainage:verifier"), {
            "code": "marie10", "member": self.member.pk, "plan": self.plan.pk}).json()
        self.assertEqual((apercu["ok"], apercu["reduction_usd"]), (True, "4.00"))
        self.client.post(reverse("pos:cashier_dashboard"), {
            "type": "in", "sale_type": "subscription", "member": self.member.pk,
            "plan": self.plan.pk, "currency": "USD", "method": "cash", "code_promo": "marie10"})
        self.assertEqual(Payment.objects.get().amount, Decimal("36.00"))
        self.assertFalse(self.client.get(reverse("parrainage:verifier"), {
            "code": "marie10", "member": "²", "plan": ""}).json()["ok"])

    def test_ecran_nouvel_abonnement(self):
        self.code()
        self.connecter(self.owner)
        donnees = {
            "member": self.member.pk, "plan": self.plan.pk, "start_date": self.today.isoformat(),
            "currency": "USD", "payment_method": "cash", "code_promo": "FAUX"}
        reponse = self.client.post(reverse("subscriptions:create_subscription"), donnees)
        self.assertContains(reponse, "existe pas")
        self.assertFalse(Payment.objects.exists())
        self.client.post(
            reverse("subscriptions:create_subscription"), {**donnees, "code_promo": "MARIE10"}
        )
        self.assertEqual(Payment.objects.get().amount, Decimal("36.00"))

    def test_suivi(self):
        self.code(partenaire=self.coach)
        self.vendre()
        annule, _ = self.vendre(member=self.membre("Bea"))
        annulations.annuler(annule, "Erreur", self.owner)
        self.connecter(self.owner)
        reponse = self.client.get(reverse("parrainage:suivi"), {"periode": "annee"})
        ligne = reponse.context["lignes"][0]
        self.assertEqual(
            (ligne["partenaire"], ligne["ventes"], ligne["reduction"], ligne["encaisse"]),
            (self.coach, 1, Decimal("4.00"), Decimal("100800.00")),
        )
        self.assertEqual(reponse.context["nb_ventes"], 2)
        self.assertContains(self.client.get(reverse("parrainage:codes")), "Coach Marie")
