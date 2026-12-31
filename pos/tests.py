from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings

from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from compte.models import User, UserGymRole
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization, SensitiveActivityLog
from products.models import Product, StockMovement
from subscriptions.models import MemberSubscription, SubscriptionPlan
from .models import CadeauPersonnel, CashRegister, ExchangeRate, Payment
from .views import MEMBER_SEARCH_LIMIT
from .services import (
    annuler_geste_offert,
    record_expense,
    record_expense_refund,
    record_payment,
    record_product_sale,
    record_subscription_payment,
)


class PosAccountingTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(name="Org A", slug="org-a")
        self.org_b = Organization.objects.create(name="Org B", slug="org-b")
        self.gym_a = Gym.objects.create(
            organization=self.org_a,
            name="Gym A",
            slug="gym-a",
            subdomain="gym-a",
        )
        self.gym_b = Gym.objects.create(
            organization=self.org_b,
            name="Gym B",
            slug="gym-b",
            subdomain="gym-b",
        )
        self.member_a = Member.objects.create(
            gym=self.gym_a,
            first_name="Alice",
            last_name="Tenant",
            phone="10001",
            email="alice@example.com",
        )
        self.member_b = Member.objects.create(
            gym=self.gym_b,
            first_name="Bob",
            last_name="Tenant",
            phone="20001",
            email="bob@example.com",
        )
        self.plan_a = SubscriptionPlan.objects.create(
            gym=self.gym_a,
            name="Mensuel",
            duration_days=30,
            price=Decimal("25.00"),
        )
        self.cashier = User.objects.create_user(username="cashier-pos", password="test-pass")
        self.manager = User.objects.create_user(username="manager-pos", password="test-pass")
        UserGymRole.objects.create(user=self.cashier, gym=self.gym_a, role="cashier")
        UserGymRole.objects.create(user=self.manager, gym=self.gym_a, role="manager")
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym_a, module=module, defaults={"is_active": True})

    def test_cash_register_requires_exchange_rate_when_opening(self):
        with self.assertRaises(ValidationError):
            CashRegister.objects.create(
                gym=self.gym_a,
                opening_amount=Decimal("1000.00"),
            )

    def test_exchange_rate_is_saved_per_gym_and_day(self):
        ExchangeRate.objects.create(
            gym=self.gym_a,
            rate=Decimal("2800.00"),
            date=date(2026, 4, 17),
        )
        ExchangeRate.objects.create(
            gym=self.gym_b,
            rate=Decimal("2700.00"),
            date=date(2026, 4, 17),
        )

        self.assertEqual(
            ExchangeRate.objects.get(gym=self.gym_a, date=date(2026, 4, 17)).rate,
            Decimal("2800.00"),
        )

    def test_usd_payment_is_converted_to_cdf_with_register_rate(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("1000.00"),
            exchange_rate=Decimal("2800.00"),
        )

        payment = Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            member=self.member_a,
            amount=Decimal("10.00"),
            currency="USD",
            method="cash",
            type="in",
            status="success",
        )
        payment.refresh_from_db()

        self.assertEqual(payment.exchange_rate, Decimal("2800.00"))
        self.assertEqual(payment.amount_usd, Decimal("10.00"))
        self.assertEqual(payment.amount_cdf, Decimal("28000.00"))

    def test_cdf_payment_clears_any_usd_reference(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("1000.00"),
            exchange_rate=Decimal("2800.00"),
        )

        payment = Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            member=self.member_a,
            amount=Decimal("5000.00"),
            amount_usd=Decimal("10.00"),
            currency="CDF",
            method="cash",
            type="in",
            status="success",
        )
        payment.refresh_from_db()

        self.assertEqual(payment.amount_cdf, Decimal("5000.00"))
        self.assertIsNone(payment.amount_usd)

    def test_payment_requires_cash_register(self):
        with self.assertRaises(ValidationError):
            Payment.objects.create(
                gym=self.gym_a,
                amount=Decimal("5000.00"),
                currency="CDF",
                method="cash",
                type="in",
                status="success",
            )

    def test_product_sale_is_recorded_in_pos_and_updates_stock(self):
        CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        product = Product.objects.create(
            gym=self.gym_a,
            name="Water",
            price=Decimal("2.50"),
            quantity=10,
        )

        payment = record_product_sale(
            gym=self.gym_a,
            product=product,
            quantity=3,
            currency="USD",
            method="cash",
        )

        product.refresh_from_db()
        self.assertEqual(product.quantity, 7)
        self.assertEqual(payment.category, "product")
        self.assertEqual(payment.type, "in")
        self.assertEqual(payment.amount_usd, Decimal("7.50"))
        self.assertEqual(payment.amount_cdf, Decimal("21000.00"))
        self.assertTrue(
            StockMovement.objects.filter(
                gym=self.gym_a,
                product=product,
                quantity=3,
                movement_type="out",
                reason="Vente POS",
            ).exists()
        )

    def test_subscription_payment_respects_start_date_and_auto_renew(self):
        CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        # Une date relative, et non figee : posee dans le passe, elle finirait
        # par designer une periode deja close, que la caisse refuse desormais.
        start_date = timezone.localdate() + timedelta(days=3)

        subscription, payment = record_subscription_payment(
            gym=self.gym_a,
            member=self.member_a,
            plan=self.plan_a,
            currency="USD",
            method="cash",
            start_date=start_date,
            auto_renew=True,
        )

        self.assertEqual(subscription.start_date, start_date)
        self.assertEqual(subscription.end_date, start_date + timedelta(days=29))
        self.assertTrue(subscription.auto_renew)
        self.assertEqual(payment.subscription_id, subscription.id)
        self.assertEqual(payment.category, "subscription")
        self.assertEqual(payment.amount_usd, Decimal("25.00"))
        self.assertEqual(payment.amount_cdf, Decimal("70000.00"))

    def test_subscription_payment_rejects_inactive_member(self):
        CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.member_a.is_active = False
        self.member_a.save(update_fields=["is_active"])

        with self.assertRaises(ValidationError):
            record_subscription_payment(
                gym=self.gym_a,
                member=self.member_a,
                plan=self.plan_a,
                currency="USD",
                method="cash",
            )

    def test_cash_register_totals_use_cdf_accounting_amounts(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("1000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            amount=Decimal("10.00"),
            currency="USD",
            method="cash",
            type="in",
            status="success",
        )
        Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            amount=Decimal("5000.00"),
            currency="CDF",
            exchange_rate=Decimal("2800.00"),
            method="cash",
            type="out",
            status="success",
            description="Achat papier",
        )

        self.assertEqual(register.total_entries(), Decimal("28000.00"))
        self.assertEqual(register.total_exits(), Decimal("5000.00"))
        self.assertEqual(register.expected_total(), Decimal("24000.00"))

    def test_payment_rejects_cross_gym_member(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )

        with self.assertRaises(ValidationError):
            Payment.objects.create(
                gym=self.gym_a,
                cash_register=register,
                member=self.member_b,
                amount=Decimal("10.00"),
                currency="USD",
                method="cash",
                type="in",
                status="success",
            )

    def test_cashier_dashboard_requires_active_module(self):
        self.client.login(username="cashier-pos", password="test-pass")
        GymModule.objects.filter(gym=self.gym_a, module__code="POS").update(is_active=False)

        response = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertEqual(response.status_code, 403)

    def test_open_register_logs_sensitive_action(self):
        self.client.login(username="cashier-pos", password="test-pass")

        response = self.client.post(
            reverse("pos:open_register"),
            {
                "opening_amount": "100.00",
                "exchange_rate": "2800.00",
                "provenance_fonds": "apport",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            SensitiveActivityLog.objects.filter(
                organization=self.org_a,
                action="pos.register_opened",
            ).exists()
        )

    def test_each_user_can_have_their_own_open_register(self):
        cashier_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("100.00"),
            exchange_rate=Decimal("2800.00"),
        )
        manager_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.manager,
            opening_amount=Decimal("200.00"),
            exchange_rate=Decimal("2800.00"),
        )

        self.assertNotEqual(cashier_register.id, manager_register.id)
        with self.assertRaises(ValidationError):
            CashRegister.objects.create(
                gym=self.gym_a,
                opened_by=self.cashier,
                opening_amount=Decimal("300.00"),
                exchange_rate=Decimal("2800.00"),
            )

    def test_cashier_dashboard_uses_only_current_users_register(self):
        cashier_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("100.00"),
            exchange_rate=Decimal("2800.00"),
        )
        manager_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.manager,
            opening_amount=Decimal("200.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.client.login(username="cashier-pos", password="test-pass")

        response = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["register"], cashier_register)
        self.assertContains(response, cashier_register.session_code)
        self.assertNotContains(response, manager_register.session_code)

    def test_pos_payment_uses_current_users_register(self):
        CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("100.00"),
            exchange_rate=Decimal("2800.00"),
        )
        manager_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.manager,
            opening_amount=Decimal("200.00"),
            exchange_rate=Decimal("2800.00"),
        )
        product = Product.objects.create(
            gym=self.gym_a,
            name="Energy Drink",
            price=Decimal("3.00"),
            quantity=5,
        )

        payment = record_product_sale(
            gym=self.gym_a,
            product=product,
            quantity=1,
            currency="USD",
            method="cash",
            created_by=self.manager,
        )

        self.assertEqual(payment.cash_register_id, manager_register.id)
        self.assertEqual(payment.created_by_id, self.manager.id)

    def test_manager_can_force_close_another_users_register(self):
        """
        Regle revue : une caisse laissee ouverte par quelqu'un qui a quitte son
        poste bloquait tout, personne ne pouvant la fermer. Gerants et
        proprietaires peuvent desormais la cloturer d'autorite ; l'ecart reste
        attribue a son titulaire et l'operation est tracee.
        """
        cashier_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("100.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.client.login(username="manager-pos", password="test-pass")

        response = self.client.post(
            reverse("pos:close_register", args=[cashier_register.id]),
            {"real_amount": "100.00"},
        )

        self.assertEqual(response.status_code, 302)
        cashier_register.refresh_from_db()
        self.assertTrue(cashier_register.is_closed)
        self.assertEqual(cashier_register.opened_by, self.cashier)
        self.assertTrue(cashier_register.was_force_closed)

    def test_manager_can_supervise_register_history(self):
        cashier_register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("100.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.client.login(username="manager-pos", password="test-pass")

        response = self.client.get(reverse("pos:register_history"), {"status": "open"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, cashier_register.session_code)

    def test_cashier_dashboard_labels_machine_maintenance_payments(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            amount=Decimal("15000.00"),
            currency="CDF",
            method="cash",
            type="out",
            category="maintenance",
            status="success",
            description="Maintenance machine: Tapis A",
        )
        self.client.login(username="cashier-pos", password="test-pass")

        response = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Maintenance")
        self.assertContains(response, "Maintenance machine: Tapis A")
        self.assertContains(response, "Sortie liée au module machines")

    def test_register_detail_labels_machine_maintenance_payments(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            amount=Decimal("8000.00"),
            currency="CDF",
            method="cash",
            type="out",
            category="maintenance",
            status="success",
            description="Maintenance machine: Velo A",
        )
        self.client.login(username="manager-pos", password="test-pass")

        response = self.client.get(reverse("pos:register_detail", args=[register.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Maintenance")
        self.assertContains(response, "Maintenance machine: Velo A")

    def test_cashier_dashboard_labels_salary_payments(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opened_by=self.cashier,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            amount=Decimal("25000.00"),
            currency="CDF",
            method="cash",
            type="out",
            category="salary",
            status="success",
            description="Salaire Alice RH - 5/2026",
        )
        self.client.login(username="cashier-pos", password="test-pass")

        response = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Salaire")
        self.assertContains(response, "Salaire Alice RH - 5/2026")
        self.assertContains(response, "Sortie liée au module RH")

    def test_register_detail_labels_salary_payments(self):
        register = CashRegister.objects.create(
            gym=self.gym_a,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        Payment.objects.create(
            gym=self.gym_a,
            cash_register=register,
            amount=Decimal("18000.00"),
            currency="CDF",
            method="cash",
            type="out",
            category="salary",
            status="success",
            description="Salaire Bob RH - 5/2026",
        )
        self.client.login(username="manager-pos", password="test-pass")

        response = self.client.get(reverse("pos:register_detail", args=[register.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Salaire")
        self.assertContains(response, "Salaire Bob RH - 5/2026")


class ForcedRegisterClosureTests(TestCase):
    """Une caisse laissee ouverte ne doit pas rester bloquee indefiniment."""

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Caisse", slug="org-caisse"
        )
        self.gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Caisse",
            slug="gym-caisse",
            subdomain="gym-caisse",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.owner = User.objects.create_user(
            username="owner-caisse",
            password="pass12345",
            owned_organization=self.organization,
        )
        self.manager = User.objects.create_user(
            username="manager-caisse", password="pass12345"
        )
        self.cashier = User.objects.create_user(
            username="cashier-caisse", password="pass12345"
        )
        self.other_cashier = User.objects.create_user(
            username="cashier-voisin", password="pass12345"
        )
        for user, role in [
            (self.manager, "manager"),
            (self.cashier, "cashier"),
            (self.other_cashier, "cashier"),
        ]:
            UserGymRole.objects.create(
                user=user, gym=self.gym, role=role, is_active=True
            )

        self.register = CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.cashier,
            opening_amount=Decimal("10000.00"),
            exchange_rate=Decimal("2800.00"),
        )

    def _as(self, user):
        client = Client()
        client.force_login(user)
        return client

    def _close(self, user, amount="10000"):
        return self._as(user).post(
            reverse("pos:close_register", args=[self.register.id]),
            {"real_amount": amount},
            follow=True,
        )

    # --- Cloture d'autorite ---------------------------------------------------

    def test_owner_can_close_a_register_left_open(self):
        response = self._close(self.owner)

        self.register.refresh_from_db()
        self.assertTrue(self.register.is_closed)
        self.assertEqual(self.register.closed_by, self.owner)
        self.assertIn(
            "clôturée d'autorité", str(list(response.context["messages"])[0])
        )

    def test_manager_can_close_a_register_left_open(self):
        self._close(self.manager)

        self.register.refresh_from_db()
        self.assertTrue(self.register.is_closed)
        self.assertEqual(self.register.closed_by, self.manager)

    def test_the_difference_stays_attached_to_the_original_holder(self):
        self._close(self.owner, amount="12000")

        self.register.refresh_from_db()
        self.assertEqual(self.register.opened_by, self.cashier)
        self.assertEqual(self.register.difference, Decimal("2000.00"))
        self.assertTrue(self.register.was_force_closed)

    def test_a_forced_closure_is_audited_as_such(self):
        self._close(self.owner)

        entry = SensitiveActivityLog.objects.filter(
            action="pos.register_closed"
        ).latest("id")
        self.assertTrue(entry.metadata["forced"])
        self.assertEqual(entry.metadata["opened_by"], self.cashier.username)

    def test_the_page_warns_before_a_forced_closure(self):
        response = self._as(self.owner).get(
            reverse("pos:close_register", args=[self.register.id])
        )

        self.assertTrue(response.context["is_forced_closure"])
        self.assertContains(response, "Clôture d'autorité")

    def test_the_holder_can_open_a_new_register_afterwards(self):
        self._close(self.owner)

        response = self._as(self.cashier).post(
            reverse("pos:open_register"),
            {
                "opening_amount": "5000",
                "exchange_rate": "2800",
                "provenance_fonds": "apport",
            },
            follow=True,
        )

        self.assertIn("Caisse ouverte", str(list(response.context["messages"])[0]))
        self.assertTrue(
            CashRegister.objects.filter(
                gym=self.gym, opened_by=self.cashier, is_closed=False
            ).exists()
        )

    # --- Ce qui reste interdit -------------------------------------------------

    def test_a_cashier_still_cannot_close_someone_else_register(self):
        response = self._as(self.other_cashier).post(
            reverse("pos:close_register", args=[self.register.id]),
            {"real_amount": "10000"},
        )

        self.register.refresh_from_db()
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.register.is_closed)

    def test_a_normal_closure_is_not_flagged_as_forced(self):
        response = self._close(self.cashier)

        self.register.refresh_from_db()
        self.assertFalse(self.register.was_force_closed)
        self.assertNotIn(
            "autorite", str(list(response.context["messages"])[0])
        )

    def test_another_gym_register_stays_out_of_reach(self):
        other_organization = Organization.objects.create(
            name="Org Voisine Caisse", slug="org-voisine-caisse"
        )
        other_gym = Gym.objects.create(
            organization=other_organization,
            name="Gym Voisin Caisse",
            slug="gym-voisin-caisse",
            subdomain="gym-voisin-caisse",
        )
        GymModule.objects.get_or_create(
            gym=other_gym,
            module=Module.objects.get(code="POS"),
            defaults={"is_active": True},
        )
        intruder = User.objects.create_user(
            username="owner-voisin-caisse",
            password="pass12345",
            owned_organization=other_organization,
        )

        response = self._as(intruder).post(
            reverse("pos:close_register", args=[self.register.id]),
            {"real_amount": "0"},
        )

        self.register.refresh_from_db()
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.register.is_closed)


class CashDrawerSeparationTests(TestCase):
    """Le tiroir ne contient que des especes ; le reste se rapproche ailleurs."""

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Tiroir", slug="org-tiroir"
        )
        self.gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Tiroir",
            slug="gym-tiroir",
            subdomain="gym-tiroir",
        )
        self.user = User.objects.create_user(username="caissier-tiroir", password="pass12345")
        self.register = CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.user,
            opening_amount=Decimal("100000.00"),
            exchange_rate=Decimal("2800.00"),
        )

    def _movement(self, amount, transaction_type, method):
        return Payment.objects.create(
            gym=self.gym,
            cash_register=self.register,
            amount=Decimal(amount),
            currency="CDF",
            amount_cdf=Decimal(amount),
            exchange_rate=Decimal("2800.00"),
            method=method,
            type=transaction_type,
            category="subscription" if transaction_type == "in" else "expense",
            status="success",
            created_by=self.user,
        )

    # --- Ce que le caissier doit compter --------------------------------------

    def test_only_cash_counts_towards_the_expected_drawer(self):
        self._movement("50000.00", "in", "cash")
        self._movement("70000.00", "in", "mobile_money")

        self.assertEqual(self.register.expected_total(), Decimal("150000.00"))

    def test_a_bank_transfer_never_touches_the_drawer(self):
        before = self.register.expected_total()

        self._movement("50000.00", "out", "bank_transfer")

        self.assertEqual(self.register.expected_total(), before)

    def test_a_card_payment_never_touches_the_drawer(self):
        before = self.register.expected_total()

        self._movement("30000.00", "in", "card")

        self.assertEqual(self.register.expected_total(), before)

    def test_cash_movements_still_move_the_drawer(self):
        self._movement("20000.00", "in", "cash")
        self._movement("5000.00", "out", "cash")

        self.assertEqual(self.register.expected_total(), Decimal("115000.00"))

    # --- Ce qui reste a rapprocher ---------------------------------------------

    def test_non_cash_movements_are_tracked_apart(self):
        self._movement("70000.00", "in", "mobile_money")
        self._movement("20000.00", "out", "bank_transfer")
        self._movement("40000.00", "in", "cash")

        self.assertEqual(self.register.non_cash_entries(), Decimal("70000.00"))
        self.assertEqual(self.register.non_cash_exits(), Decimal("20000.00"))
        self.assertEqual(self.register.non_cash_balance(), Decimal("50000.00"))

    def test_global_totals_still_cover_every_method(self):
        """Les rapports comptables continuent de tout voir."""
        self._movement("40000.00", "in", "cash")
        self._movement("70000.00", "in", "mobile_money")
        self._movement("10000.00", "out", "cash")
        self._movement("20000.00", "out", "bank_transfer")

        self.assertEqual(self.register.total_entries(), Decimal("110000.00"))
        self.assertEqual(self.register.total_exits(), Decimal("30000.00"))

    # --- Solde negatif : signale, jamais bloque ---------------------------------

    def test_a_negative_cash_balance_is_allowed_but_flagged(self):
        self._movement("300000.00", "out", "cash")

        self.assertEqual(self.register.expected_total(), Decimal("-200000.00"))
        self.assertTrue(self.register.has_negative_cash())

    def test_a_healthy_balance_is_not_flagged(self):
        self._movement("10000.00", "out", "cash")

        self.assertFalse(self.register.has_negative_cash())

    def test_non_cash_exits_cannot_make_the_drawer_negative(self):
        """Un virement important ne doit pas declencher une fausse alerte."""
        self._movement("900000.00", "out", "bank_transfer")

        self.assertEqual(self.register.expected_total(), Decimal("100000.00"))
        self.assertFalse(self.register.has_negative_cash())

    # --- Ce que voit le caissier -------------------------------------------------

    def test_the_close_page_separates_both_natures(self):
        self._movement("70000.00", "in", "mobile_money")
        client = Client()
        client.force_login(self.user)
        UserGymRole.objects.create(
            user=self.user, gym=self.gym, role="cashier", is_active=True
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )

        response = client.get(reverse("pos:close_register", args=[self.register.id]))

        self.assertEqual(response.context["expected_total"], Decimal("100000.00"))
        self.assertEqual(response.context["non_cash_entries"], Decimal("70000.00"))
        self.assertContains(response, "hors tiroir-caisse")


class ExpenseCurrencyTests(TestCase):
    """Le decaissement se saisit dans la devise reellement sortie du tiroir."""

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Devise", slug="org-devise"
        )
        self.gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Devise",
            slug="gym-devise",
            subdomain="gym-devise",
        )
        self.user = User.objects.create_user(username="caissier-devise", password="pass12345")
        UserGymRole.objects.create(
            user=self.user, gym=self.gym, role="cashier", is_active=True
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.register = CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.user,
            opening_amount=Decimal("500000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.user)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _decaisser(self, **overrides):
        payload = {
            "type": "out",
            "amount": "10.00",
            "expense_currency": "USD",
            "description": "Achat fournitures",
        }
        payload.update(overrides)
        return self.client.post(reverse("pos:cashier_dashboard"), payload, follow=True)

    def test_an_expense_in_usd_is_converted_at_the_session_rate(self):
        self._decaisser()

        depense = Payment.objects.get(gym=self.gym, type="out")
        self.assertEqual(depense.currency, "USD")
        self.assertEqual(depense.amount, Decimal("10.00"))
        self.assertEqual(depense.amount_cdf, Decimal("28000.00"))
        self.assertEqual(self.register.expected_total(), Decimal("472000.00"))

    def test_an_expense_in_cdf_stays_in_cdf(self):
        self._decaisser(amount="28000.00", expense_currency="CDF")

        depense = Payment.objects.get(gym=self.gym, type="out")
        self.assertEqual(depense.currency, "CDF")
        self.assertEqual(depense.amount_cdf, Decimal("28000.00"))

    def test_the_currency_defaults_to_cdf_when_absent(self):
        response = self.client.post(
            reverse("pos:cashier_dashboard"),
            {"type": "out", "amount": "5000.00", "description": "Taxi"},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        depense = Payment.objects.get(gym=self.gym, type="out")
        self.assertEqual(depense.currency, "CDF")

    def test_an_unknown_currency_is_refused(self):
        self._decaisser(expense_currency="EUR")

        self.assertFalse(Payment.objects.filter(gym=self.gym, type="out").exists())

    def test_the_sensitive_log_keeps_both_amounts(self):
        self._decaisser()

        trace = SensitiveActivityLog.objects.get(action="pos.expense_recorded")
        self.assertEqual(trace.metadata["devise"], "USD")
        self.assertEqual(trace.metadata["montant_saisi"], "10.00")
        self.assertEqual(trace.metadata["amount_cdf"], "28000.00")


class CashierMemberSearchTests(TestCase):
    """
    Le caissier cherche son client au lieu de faire defiler la liste.

    La liste complete n'est plus rendue dans la page : une salle qui grandit
    faisait grossir la caisse a chaque ouverture.
    """

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Recherche", slug="org-recherche"
        )
        self.gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Recherche",
            slug="gym-recherche",
            subdomain="gym-recherche",
        )
        self.autre_gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Voisin",
            slug="gym-voisin-recherche",
            subdomain="gym-voisin-recherche",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        for salle in (self.gym, self.autre_gym):
            GymModule.objects.get_or_create(
                gym=salle, module=module, defaults={"is_active": True}
            )

        self.caissier = User.objects.create_user(
            username="caissier-recherche", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissier, gym=self.gym, role="cashier", is_active=True
        )
        self.client.force_login(self.caissier)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

        self.bruno = Member.objects.create(
            gym=self.gym, first_name="Bruno", last_name="Kalala",
            phone="+243840000001",
        )
        self.sarah = Member.objects.create(
            gym=self.gym, first_name="Sarah", last_name="Nkosi",
            phone="+243850000002",
        )
        self.url = reverse("pos:search_members")

    def _chercher(self, q):
        return self.client.get(self.url, {"q": q}).json()

    # --- Ce que la recherche trouve --------------------------------------------

    def test_a_member_is_found_by_last_name(self):
        noms = [m["name"] for m in self._chercher("kalala")["members"]]

        self.assertIn("Bruno Kalala", noms)
        self.assertNotIn("Sarah Nkosi", noms)

    def test_a_member_is_found_by_first_name(self):
        noms = [m["name"] for m in self._chercher("sarah")["members"]]

        self.assertEqual(noms, ["Sarah Nkosi"])

    def test_a_member_is_found_by_phone_fragment(self):
        # Au comptoir, le client donne souvent son numero plutot que son nom.
        noms = [m["name"] for m in self._chercher("840000001")["members"]]

        self.assertEqual(noms, ["Bruno Kalala"])

    def test_the_search_ignores_the_case(self):
        self.assertTrue(self._chercher("KALALA")["members"])

    def test_a_search_matching_nothing_returns_an_empty_list(self):
        reponse = self._chercher("zzzzzz")

        self.assertEqual(reponse["members"], [])
        self.assertEqual(reponse["total"], 0)

    # --- Ce que la recherche ne doit jamais renvoyer ------------------------------

    def test_a_member_of_another_gym_is_never_returned(self):
        Member.objects.create(
            gym=self.autre_gym, first_name="Bruno", last_name="Kalala",
            phone="+243860000003",
        )

        resultats = self._chercher("kalala")["members"]

        self.assertEqual(len(resultats), 1)
        self.assertEqual(resultats[0]["id"], self.bruno.id)

    def test_an_inactive_member_is_never_returned(self):
        self.bruno.is_active = False
        self.bruno.save(update_fields=["is_active"])

        self.assertEqual(self._chercher("kalala")["members"], [])

    # --- Ce que chaque ligne porte -------------------------------------------------

    def test_each_result_carries_what_the_counter_needs(self):
        resultat = self._chercher("kalala")["members"][0]

        self.assertEqual(resultat["id"], self.bruno.id)
        self.assertEqual(resultat["name"], "Bruno Kalala")
        self.assertEqual(resultat["phone"], "+243840000001")
        # Le statut evite d'encaisser pour quelqu'un qui vient de resilier.
        self.assertIn(resultat["status"], ("active", "expired", "suspended"))
        self.assertTrue(resultat["photo"])

    def test_the_status_follows_the_subscription(self):
        plan = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", price=30, duration_days=30
        )
        today = timezone.localdate()
        MemberSubscription.objects.create(
            gym=self.gym, member=self.bruno, plan=plan,
            start_date=today - timedelta(days=1),
            end_date=today + timedelta(days=29),
            is_active=True,
        )

        resultat = self._chercher("kalala")["members"][0]

        self.assertEqual(resultat["status"], "active")

    # --- Bornage --------------------------------------------------------------------

    def test_the_results_are_capped_and_the_page_says_so(self):
        # Sans bornage, une recherche trop courte deverserait tout le fichier.
        for i in range(MEMBER_SEARCH_LIMIT + 5):
            Member.objects.create(
                gym=self.gym, first_name="Homonyme", last_name=f"Numéro{i}",
                phone=f"+24387000{i:04d}",
            )

        reponse = self._chercher("homonyme")

        self.assertEqual(len(reponse["members"]), MEMBER_SEARCH_LIMIT)
        self.assertEqual(reponse["total"], MEMBER_SEARCH_LIMIT + 5)
        self.assertTrue(reponse["tronque"])

    def test_a_complete_result_is_not_flagged_as_truncated(self):
        reponse = self._chercher("kalala")

        self.assertFalse(reponse["tronque"])

    def test_the_order_is_stable_between_two_identical_searches(self):
        # Sans ordre explicite, deux appels peuvent rendre les memes lignes
        # dans un ordre different et la selection au clavier devient hasardeuse.
        for i in range(6):
            Member.objects.create(
                gym=self.gym, first_name="Homonyme", last_name=f"Numéro{i}",
                phone=f"+24388000{i:04d}",
            )

        premier = [m["id"] for m in self._chercher("homonyme")["members"]]
        second = [m["id"] for m in self._chercher("homonyme")["members"]]

        self.assertEqual(premier, second)

    # --- Acces -----------------------------------------------------------------------

    def test_a_coach_cannot_search_the_clients(self):
        coach = User.objects.create_user(username="coach-recherche", password="pass12345")
        UserGymRole.objects.create(
            user=coach, gym=self.gym, role="coach", is_active=True
        )
        self.client.force_login(coach)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

        reponse = self.client.get(self.url, {"q": "kalala"})

        self.assertIn(reponse.status_code, (302, 403))

    # --- La page de caisse -------------------------------------------------------------

    def test_the_cashier_page_no_longer_renders_the_whole_list(self):
        html = self.client.get(reverse("pos:cashier_dashboard")).content.decode(
            "utf-8", "replace"
        )

        self.assertIn("memberSearchInput", html)
        # Aucune option de client pre-rendue : c'est tout l'interet du changement.
        self.assertNotIn("Bruno Kalala", html)
        self.assertNotIn("Sarah Nkosi", html)

    def test_the_hidden_field_still_carries_the_submitted_member(self):
        # Le formulaire envoie toujours "member" : le champ de recherche n'est
        # qu'une facade, la valeur postee n'a pas change de nom.
        html = self.client.get(reverse("pos:cashier_dashboard")).content.decode(
            "utf-8", "replace"
        )

        self.assertIn('name="member" id="memberSelect"', html)

    def test_each_result_carries_the_class_the_click_listens_to(self):
        # Le clic sur un client cherche closest('.resultat') : une ligne de
        # resultat qui porterait une autre classe (ex. "résultat", accentue)
        # ne serait plus cliquable, seul le clavier marcherait encore.
        html = self.client.get(reverse("pos:cashier_dashboard")).content.decode(
            "utf-8", "replace"
        )

        self.assertIn("closest('.resultat')", html)
        self.assertIn("'<div class=\"resultat\" role=\"option\"", html)
        self.assertNotIn('class="résultat"', html)


class FutureStartDateTests(TestCase):
    """
    Un abonnement peut se payer d'avance pour demarrer plus tard.

    Cas reel : le membre paie aujourd'hui mais ne commencera qu'au mois
    prochain.
    """

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Avance", slug="org-avance"
        )
        self.gym = Gym.objects.create(
            organization=self.organization,
            name="Gym Avance",
            slug="gym-avance",
            subdomain="gym-avance",
        )
        self.caissier = User.objects.create_user(
            username="caissier-avance", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissier, gym=self.gym, role="cashier", is_active=True
        )
        self.register = CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.caissier,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.plan = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", price=30, duration_days=30
        )
        self.member = Member.objects.create(
            gym=self.gym,
            first_name="Ada",
            last_name="Mbala",
            phone="+243900000001",
        )
        self.today = timezone.localdate()

    def _encaisser(self, start_date=None):
        return record_subscription_payment(
            gym=self.gym,
            member=self.member,
            plan=self.plan,
            currency="USD",
            method="cash",
            start_date=start_date,
            created_by=self.caissier,
        )

    def _abonnement(self, debut, fin):
        abonnement = MemberSubscription.objects.create(
            gym=self.gym,
            member=self.member,
            plan=self.plan,
            start_date=debut,
            end_date=fin,
            is_active=True,
        )
        # Un abonnement deja en place, pas une vente faite a l'instant : sinon
        # la garde contre le double-clic le prendrait pour un doublon.
        MemberSubscription.objects.filter(pk=abonnement.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        abonnement.refresh_from_db()
        return abonnement

    # --- Payer d'avance --------------------------------------------------------

    def test_a_start_date_next_month_is_accepted(self):
        debut = self.today + timedelta(days=30)

        abonnement, _ = self._encaisser(start_date=debut)

        self.assertEqual(abonnement.start_date, debut)
        self.assertEqual(abonnement.end_date, debut + timedelta(days=29))

    def test_a_subscription_starting_later_is_not_active_yet(self):
        # La porte doit rester fermee jusqu'a la date de debut.
        self._encaisser(start_date=self.today + timedelta(days=30))

        self.assertIsNone(self.member.active_subscription)
        self.assertEqual(self.member.computed_status, "expired")

    def test_the_team_sees_that_it_is_paid_and_when_it_starts(self):
        # Sans cette mention, l'accueil relancerait un membre a jour.
        debut = self.today + timedelta(days=30)
        self._encaisser(start_date=debut)

        a_venir = self.member.upcoming_subscription
        self.assertIsNotNone(a_venir)
        self.assertEqual(a_venir.start_date, debut)

    def test_a_date_in_the_past_stays_allowed(self):
        """
        Rattraper un abonnement oublie reste possible.

        La demande portait sur l'ouverture des dates futures ; fermer le passe
        au passage aurait empeche de saisir un abonnement commence la semaine
        derniere et jamais enregistre.
        """
        debut = self.today - timedelta(days=5)

        abonnement, _ = self._encaisser(start_date=debut)

        self.assertEqual(abonnement.start_date, debut)

    def test_a_date_beyond_three_months_is_refused_as_a_typo(self):
        # Une annee mal saisie creerait un abonnement fantome que personne ne
        # remarquerait avant des mois.
        with self.assertRaises(ValidationError) as capture:
            self._encaisser(start_date=self.today + timedelta(days=400))

        self.assertIn("Vérifiez l'année", str(capture.exception))

    # --- Ne pas payer deux fois les memes jours ----------------------------------

    def test_a_date_inside_the_running_subscription_is_refused(self):
        self._abonnement(self.today, self.today + timedelta(days=19))

        with self.assertRaises(ValidationError) as capture:
            self._encaisser(start_date=self.today + timedelta(days=10))

        message = str(capture.exception)
        self.assertIn("court jusqu'au", message)

    def test_the_refusal_names_the_first_free_date(self):
        fin = self.today + timedelta(days=19)
        self._abonnement(self.today, fin)

        with self.assertRaises(ValidationError) as capture:
            self._encaisser(start_date=self.today + timedelta(days=10))

        libre = (fin + timedelta(days=1)).strftime("%d/%m/%Y")
        self.assertIn(libre, str(capture.exception))

    def test_the_refusal_explains_how_to_extend_instead(self):
        self._abonnement(self.today, self.today + timedelta(days=19))

        with self.assertRaises(ValidationError) as capture:
            self._encaisser(start_date=self.today + timedelta(days=10))

        self.assertIn("laissez la date vide", str(capture.exception))

    def test_the_day_after_the_current_one_ends_is_accepted(self):
        fin = self.today + timedelta(days=19)
        self._abonnement(self.today, fin)

        abonnement, _ = self._encaisser(start_date=fin + timedelta(days=1))

        self.assertEqual(abonnement.start_date, fin + timedelta(days=1))

    # --- Le membre ne doit jamais se retrouver a la porte -------------------------

    def test_the_running_subscription_survives_a_future_purchase(self):
        # Le desactiver laisserait le membre dehors jusqu'a la date de debut.
        fin = self.today + timedelta(days=19)
        en_cours = self._abonnement(self.today, fin)

        self._encaisser(start_date=fin + timedelta(days=1))

        en_cours.refresh_from_db()
        self.assertTrue(en_cours.is_active)
        self.assertIsNotNone(self.member.active_subscription)

    def test_the_member_stays_active_today(self):
        fin = self.today + timedelta(days=19)
        self._abonnement(self.today, fin)

        self._encaisser(start_date=fin + timedelta(days=1))

        self.assertEqual(self.member.computed_status, "active")

    # --- Le renouvellement anticipe, inchange --------------------------------------

    def test_paying_without_a_date_extends_the_running_subscription(self):
        fin = self.today + timedelta(days=19)
        self._abonnement(self.today, fin)

        abonnement, _ = self._encaisser()

        # Les 19 jours restants sont reportes : la nouvelle echeance vaut
        # l'ancienne plus la duree de la formule.
        self.assertEqual(abonnement.end_date, fin + timedelta(days=30))

    def test_extending_closes_the_previous_subscription(self):
        fin = self.today + timedelta(days=19)
        en_cours = self._abonnement(self.today, fin)

        self._encaisser()

        en_cours.refresh_from_db()
        self.assertFalse(en_cours.is_active)

    def test_a_member_without_subscription_starts_today(self):
        abonnement, _ = self._encaisser()

        self.assertEqual(abonnement.start_date, self.today)
        self.assertEqual(abonnement.end_date, self.today + timedelta(days=29))


class DisbursementReasonTests(TestCase):
    """
    Le motif d'un decaissement doit se lire dans les listes.

    Il etait saisi au comptoir, stocke, puis affiche pour la maintenance et
    les salaires - mais une dépense ordinaire tombait dans le cas par defaut
    et n'affichait que le mot « Decaissement ». L'argent sortait sans qu'on
    sache pourquoi.
    """

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Motif", slug="org-motif"
        )
        self.gym = Gym.objects.create(
            organization=self.organization, name="Gym Motif",
            slug="gym-motif", subdomain="gym-motif",
        )
        module, _ = Module.objects.get_or_create(
            code="POS", defaults={"name": "POS"}
        )
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.caissier = User.objects.create_user(
            username="caissier-motif", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissier, gym=self.gym, role="cashier", is_active=True
        )
        self.register = CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.caissier,
            opening_amount=Decimal("100000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.caissier)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _decaisser(self, motif="Achat de fournitures"):
        return record_expense(
            gym=self.gym,
            amount=Decimal("5000"),
            currency="CDF",
            method="cash",
            category="expense",
            description=motif,
            created_by=self.caissier,
            source_app="pos",
            source_model="ManualExpense",
        )

    # --- Ce qui doit se lire ---------------------------------------------------

    def test_the_cashier_list_shows_the_reason(self):
        self._decaisser()

        reponse = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertContains(reponse, "Achat de fournitures")

    def test_the_session_detail_shows_the_reason(self):
        # Le detail d'une session est reserve au gerant : la caissiere tient la
        # caisse, elle ne relit pas les sessions passees.
        self._decaisser("Reparation plomberie")
        gerant = User.objects.create_user(
            username="gerant-motif", password="pass12345"
        )
        UserGymRole.objects.create(
            user=gerant, gym=self.gym, role="manager", is_active=True
        )
        self.client.force_login(gerant)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

        reponse = self.client.get(
            reverse("pos:register_detail", args=[self.register.id])
        )

        self.assertContains(reponse, "Reparation plomberie")

    def test_a_disbursement_without_a_reason_still_reads(self):
        # Le motif est facultatif cote formulaire : son absence ne doit pas
        # laisser une ligne muette.
        self._decaisser(motif="")

        reponse = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertContains(reponse, "Décaissement")

    def test_an_incoming_payment_is_untouched(self):
        # La colonne Nature d'une entree ne doit pas se mettre a repeter la
        # description : elle porte deja la formule ou le produit vendu.
        record_payment(
            gym=self.gym,
            register=self.register,
            amount=Decimal("10000"),
            currency="CDF",
            method="cash",
            transaction_type="in",
            category="other",
            description="Ne doit pas apparaître en nature",
            created_by=self.caissier,
        )

        reponse = self.client.get(reverse("pos:cashier_dashboard"))
        page = reponse.content.decode()

        self.assertEqual(page.count("Ne doit pas apparaître en nature"), 0)


class ExpenseRegisterTests(TestCase):
    """
    Le registre des decaissements : toutes les sorties au meme endroit.

    Elles etaient dispersees - melees aux encaissements dans la table de la
    caisse, reparties session par session, agregees en totaux dans les
    rapports. Relire les depenses d'un mois demandait de les reperer a l'oeil.
    """

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Registre", slug="org-registre"
        )
        self.gym = Gym.objects.create(
            organization=self.organization, name="Gym Registre",
            slug="gym-registre", subdomain="gym-registre",
        )
        self.voisine = Gym.objects.create(
            organization=self.organization, name="Voisine",
            slug="gym-registre-voisine", subdomain="gym-registre-voisine",
        )
        module, _ = Module.objects.get_or_create(
            code="POS", defaults={"name": "POS"}
        )
        for salle in (self.gym, self.voisine):
            GymModule.objects.get_or_create(
                gym=salle, module=module, defaults={"is_active": True}
            )

        self.gerant = User.objects.create_user(
            username="gerant-registre", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.gerant, gym=self.gym, role="manager", is_active=True
        )
        self.register = CashRegister.objects.create(
            gym=self.gym, opened_by=self.gerant,
            opening_amount=Decimal("100000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self._connecter(self.gerant)

    def _connecter(self, utilisateur):
        self.client.force_login(utilisateur)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _sortie(self, motif="Achat fournitures", categorie="expense",
                methode="cash", gym=None, montant="5000"):
        return record_expense(
            gym=gym or self.gym,
            amount=Decimal(montant),
            currency="CDF",
            method=methode,
            category=categorie,
            description=motif,
            created_by=self.gerant,
            source_app="pos",
            source_model="ManualExpense",
        )

    def _registre(self, **filtres):
        url = reverse("pos:expense_register")
        if filtres:
            url += "?" + "&".join(f"{k}={v}" for k, v in filtres.items())
        return self.client.get(url)

    # --- Ce que le registre montre ---------------------------------------------

    def test_a_disbursement_appears_with_its_reason(self):
        self._sortie("Reparation plomberie")

        reponse = self._registre()

        self.assertContains(reponse, "Reparation plomberie")

    def test_an_incoming_payment_never_appears(self):
        # C'est un registre des sorties : une recette n'y a rien a faire.
        record_payment(
            gym=self.gym, register=self.register, amount=Decimal("10000"),
            currency="CDF", method="cash", transaction_type="in",
            category="subscription", description="Encaissement abonnement",
            created_by=self.gerant,
        )

        reponse = self._registre()

        self.assertNotContains(reponse, "Encaissement abonnement")

    def test_the_total_sums_the_period(self):
        self._sortie(montant="5000")
        self._sortie(montant="3000")

        reponse = self._registre()

        self.assertEqual(reponse.context["total_count"], 2)
        self.assertEqual(reponse.context["total_cdf"], Decimal("8000.00"))

    def test_the_breakdown_says_where_the_money_went(self):
        self._sortie(categorie="salary", montant="50000")
        self._sortie(categorie="expense", montant="5000")

        lignes = {l["code"]: l["total"] for l in self._registre().context["by_category"]}

        self.assertEqual(lignes["salary"], Decimal("50000.00"))
        self.assertEqual(lignes["expense"], Decimal("5000.00"))

    def test_a_neighbouring_gym_stays_out(self):
        # Une depense ne peut naitre que dans une caisse ouverte : la voisine
        # doit avoir la sienne pour que le cas soit realiste.
        CashRegister.objects.create(
            gym=self.voisine, opened_by=self.gerant,
            opening_amount=Decimal("50000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self._sortie("Depense de la voisine", gym=self.voisine)

        self.assertNotContains(self._registre(), "Depense de la voisine")

    # --- Les filtres ---------------------------------------------------------------

    def test_filtering_by_category(self):
        self._sortie("Salaire du gardien", categorie="salary")
        self._sortie("Achat de savon", categorie="expense")

        reponse = self._registre(category="salary")

        self.assertContains(reponse, "Salaire du gardien")
        self.assertNotContains(reponse, "Achat de savon")

    def test_filtering_by_method(self):
        self._sortie("Paye en espèces", methode="cash")
        self._sortie("Paye par virement", methode="bank_transfer")

        reponse = self._registre(method="bank_transfer")

        self.assertContains(reponse, "Paye par virement")
        self.assertNotContains(reponse, "Paye en espèces")

    def test_searching_by_reason(self):
        # Le motif est le seul texte libre : c'est par lui qu'on retrouve une
        # depense dont on ne se rappelle que l'objet.
        self._sortie("Reparation du portail")
        self._sortie("Achat de savon")

        reponse = self._registre(search="portail")

        self.assertContains(reponse, "Reparation du portail")
        self.assertNotContains(reponse, "Achat de savon")

    def test_an_old_disbursement_is_outside_the_default_period(self):
        # Le registre s'ouvre sur le mois courant : une dépense de l'an dernier
        # ne doit pas s'y inviter.
        ancienne = self._sortie("Depense de l an dernier")
        Payment.objects.filter(pk=ancienne.pk).update(
            created_at=timezone.now() - timedelta(days=400)
        )

        self.assertNotContains(self._registre(), "Depense de l an dernier")

    def test_widening_the_dates_brings_it_back(self):
        ancienne = self._sortie("Depense de l an dernier")
        vieille_date = timezone.now() - timedelta(days=400)
        Payment.objects.filter(pk=ancienne.pk).update(created_at=vieille_date)

        reponse = self._registre(
            date_from=vieille_date.date().isoformat(),
            date_to=timezone.localdate().isoformat(),
        )

        self.assertContains(reponse, "Depense de l an dernier")

    # --- Qui y a droit ---------------------------------------------------------------

    def test_a_cashier_cannot_open_it(self):
        # La caissiere tient la caisse ; relire les depenses du mois releve de
        # la gestion.
        caissiere = User.objects.create_user(
            username="caisse-registre", password="pass12345"
        )
        UserGymRole.objects.create(
            user=caissiere, gym=self.gym, role="cashier", is_active=True
        )
        self._connecter(caissiere)

        self.assertEqual(self._registre().status_code, 403)

    def test_an_owner_can_open_it(self):
        proprietaire = User.objects.create_user(
            username="proprio-registre", password="pass12345"
        )
        UserGymRole.objects.create(
            user=proprietaire, gym=self.gym, role="owner", is_active=True
        )
        self._connecter(proprietaire)

        self.assertEqual(self._registre().status_code, 200)


class ClosedPeriodSaleTests(TestCase):
    """
    Vendre une periode deja terminee.

    L'incident d'origine : une date de debut anterieure, une periode close le
    jour meme de la vente. Le membre paie et n'a aucun acces, et rien ne l'a
    signale.
    """

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Période", slug="org-periode"
        )
        self.gym = Gym.objects.create(
            organization=self.organization, name="Gym Période",
            slug="gym-periode", subdomain="gym-periode",
        )
        self.caissiere = User.objects.create_user(
            username="caisse-periode", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissiere, gym=self.gym, role="cashier", is_active=True
        )
        CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("100000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.plan = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", price=30, duration_days=30
        )
        self.member = Member.objects.create(
            gym=self.gym, first_name="Ada", last_name="Mbala",
            phone="+243870005555",
        )

    def _vendre(self, debut, confirme=False):
        return record_subscription_payment(
            gym=self.gym,
            member=self.member,
            plan=self.plan,
            currency="USD",
            method="cash",
            start_date=debut,
            confirm_closed_period=confirme,
            created_by=self.caissiere,
        )

    def test_a_closed_period_is_refused_without_confirmation(self):
        with self.assertRaises(ValidationError) as capture:
            self._vendre(timezone.localdate() - timedelta(days=60))

        self.assertIn("aucun accès", str(capture.exception))

    def test_the_refusal_says_when_the_period_ended(self):
        debut = timezone.localdate() - timedelta(days=60)

        with self.assertRaises(ValidationError) as capture:
            self._vendre(debut)

        fin = debut + timedelta(days=29)
        self.assertIn(fin.strftime("%d/%m/%Y"), str(capture.exception))

    def test_nothing_is_recorded_when_refused(self):
        # Le refus doit etre total : ni abonnement fantome, ni recette.
        with self.assertRaises(ValidationError):
            self._vendre(timezone.localdate() - timedelta(days=60))

        self.assertEqual(MemberSubscription.objects.filter(gym=self.gym).count(), 0)
        self.assertEqual(Payment.objects.filter(gym=self.gym).count(), 0)

    def test_confirming_lets_the_regularisation_through(self):
        # Regulariser une vente ancienne reste legitime : on fait assumer, on
        # n'interdit pas.
        abonnement, _ = self._vendre(
            timezone.localdate() - timedelta(days=60), confirme=True
        )

        self.assertIsNotNone(abonnement.pk)

    def test_a_recent_past_date_passes_without_a_word(self):
        # Interdire toutes les dates passees a deja casse le renouvellement
        # anticipe dans ce projet : seule la periode close doit alerter.
        abonnement, _ = self._vendre(timezone.localdate() - timedelta(days=5))

        self.assertIsNotNone(abonnement.pk)

    def test_today_passes_without_a_word(self):
        abonnement, _ = self._vendre(timezone.localdate())

        self.assertIsNotNone(abonnement.pk)

    def test_a_future_date_passes_without_a_word(self):
        abonnement, _ = self._vendre(timezone.localdate() + timedelta(days=10))

        self.assertIsNotNone(abonnement.pk)

    def test_the_cashier_screen_refuses_it_too(self):
        self.client.force_login(self.caissiere)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )

        self.client.post(
            reverse("pos:cashier_dashboard"),
            {
                "action": "record_payment",
                "sale_type": "subscription",
                "member": self.member.id,
                "plan": self.plan.id,
                "currency": "USD",
                "method": "cash",
                "start_date": (
                    timezone.localdate() - timedelta(days=60)
                ).isoformat(),
            },
            follow=True,
        )

        self.assertEqual(MemberSubscription.objects.filter(gym=self.gym).count(), 0)

    def test_the_cashier_screen_accepts_a_confirmed_regularisation(self):
        self.client.force_login(self.caissiere)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )

        self.client.post(
            reverse("pos:cashier_dashboard"),
            {
                "action": "record_payment",
                "sale_type": "subscription",
                "member": self.member.id,
                "plan": self.plan.id,
                "currency": "USD",
                "method": "cash",
                "start_date": (
                    timezone.localdate() - timedelta(days=60)
                ).isoformat(),
                "confirm_closed_period": "on",
            },
            follow=True,
        )

        self.assertEqual(MemberSubscription.objects.filter(gym=self.gym).count(), 1)


class ExpenseRegisterNetTests(TestCase):
    """
    Le total du registre, retours deduits.

    Une sortie de 50 000 dont 20 000 sont revenus a coute 30 000. La ligne
    garde son brut - ces billets sont bien sortis - mais le total qui
    l'ignorerait surestimerait les depenses du mois.
    """

    def setUp(self):
        self.organization = Organization.objects.create(
            name="Org Net", slug="org-net"
        )
        self.gym = Gym.objects.create(
            organization=self.organization, name="Gym Net",
            slug="gym-net", subdomain="gym-net",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.gerant = User.objects.create_user(
            username="gerant-net", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.gerant, gym=self.gym, role="manager", is_active=True
        )
        self.registre = CashRegister.objects.create(
            gym=self.gym, opened_by=self.gerant,
            opening_amount=Decimal("500000.00"),
            exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.gerant)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _sortie(self, motif, montant, categorie="expense"):
        return record_expense(
            gym=self.gym, amount=Decimal(montant), currency="CDF",
            method="cash", category=categorie, description=motif,
            created_by=self.gerant, source_app="pos",
            source_model="ManualExpense",
        )

    def _rendre(self, depense, montant):
        return record_expense_refund(
            gym=self.gym, expense=depense, amount=Decimal(montant),
            currency="CDF", created_by=self.gerant,
        )

    def _registre(self):
        return self.client.get(reverse("pos:expense_register")).context

    def test_the_total_deducts_what_came_back(self):
        depense = self._sortie("Plomberie", "50000")
        self._rendre(depense, "20000")

        self.assertEqual(self._registre()["total_cdf"], Decimal("30000.00"))

    def test_the_gross_is_still_available(self):
        # Ces 50 000 sont bien sortis du tiroir : un controle veut le voir.
        depense = self._sortie("Plomberie", "50000")
        self._rendre(depense, "20000")

        contexte = self._registre()
        self.assertEqual(contexte["total_brut_cdf"], Decimal("50000.00"))
        self.assertEqual(contexte["total_rendu_cdf"], Decimal("20000.00"))

    def test_two_expenses_of_the_same_amount_both_count(self):
        # Une somme sur valeurs distinctes en aurait efface une.
        self._sortie("Savon", "5000")
        self._sortie("Eponges", "5000")

        self.assertEqual(self._registre()["total_cdf"], Decimal("10000.00"))

    def test_an_expense_with_two_returns_is_not_counted_twice(self):
        # La jointure sur les retours duplique la depense : sans precaution,
        # le brut doublerait.
        depense = self._sortie("Plomberie", "50000")
        self._rendre(depense, "10000")
        self._rendre(depense, "5000")

        contexte = self._registre()
        self.assertEqual(contexte["total_brut_cdf"], Decimal("50000.00"))
        self.assertEqual(contexte["total_cdf"], Decimal("35000.00"))

    def test_the_breakdown_by_category_is_also_net(self):
        salaire = self._sortie("Salaire gardien", "80000", categorie="salary")
        self._sortie("Savon", "5000")
        self._rendre(salaire, "30000")

        lignes = {l["code"]: l["total"] for l in self._registre()["by_category"]}

        self.assertEqual(lignes["salary"], Decimal("50000.00"))
        self.assertEqual(lignes["expense"], Decimal("5000.00"))

    def test_a_return_is_not_listed_as_an_expense(self):
        # C'est une entree : elle n'a rien a faire dans un registre de sorties.
        depense = self._sortie("Plomberie", "50000")
        self._rendre(depense, "20000")

        self.assertEqual(self._registre()["total_count"], 1)

    def test_the_page_shows_what_came_back(self):
        depense = self._sortie("Plomberie", "50000")
        self._rendre(depense, "20000")

        reponse = self.client.get(reverse("pos:expense_register"))

        # Les milliers sont groupes par une espace insecable.
        self.assertContains(reponse, "20 000 CDF rendus")
        self.assertContains(reponse, "net 30 000 CDF")

    def test_a_fully_returned_expense_offers_no_more_returns(self):
        depense = self._sortie("Plomberie", "50000")
        self._rendre(depense, "50000")

        reponse = self.client.get(reverse("pos:expense_register"))

        self.assertContains(reponse, "rendu")
        self.assertEqual(self._registre()["total_cdf"], Decimal("0.00"))



class GestesOffertsTests(TestCase):
    """
    Offrir : un abonnement ou un produit donne, sans encaissement.

    Rien n'entre dans le tiroir, mais la marchandise sort et l'acces s'ouvre :
    la ligne existe donc en caisse, a zero, avec ce qu'elle aurait rapporte.
    """

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Offerts", slug="org-offerts")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Offerts",
            slug="gym-offerts", subdomain="gym-offerts",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.proprietaire = User.objects.create_user(username="proprio-offert", password="pass12345")
        UserGymRole.objects.create(user=self.proprietaire, gym=self.gym, role="owner", is_active=True)
        self.caissiere = User.objects.create_user(username="caissiere-offert", password="pass12345")
        UserGymRole.objects.create(user=self.caissiere, gym=self.gym, role="cashier", is_active=True)

        self.membre = Member.objects.create(
            gym=self.gym, first_name="Alice", last_name="Nzuzi", phone="+243870000001",
        )
        self.formule = SubscriptionPlan.objects.create(
            gym=self.gym, name="Premium", duration_days=30, price=Decimal("25.00"),
        )
        self.produit = Product.objects.create(
            gym=self.gym, name="Eau", price=Decimal("2000.00"), currency="CDF", quantity=10,
        )
        # La caisse de la caissiere : c'est elle qui tient le tiroir.
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("10000.00"), exchange_rate=Decimal("2800.00"),
        )
        self.valeur_abonnement = Decimal("70000.00")  # 25 USD au taux de 2800

    def _connecter(self, utilisateur):
        self.client.force_login(utilisateur)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _offrir_abonnement(self, motif="Champion du club", par=None):
        return record_subscription_payment(
            gym=self.gym, member=self.membre, plan=self.formule,
            currency="USD", method="cash", created_by=par or self.proprietaire,
            offert=True, motif=motif,
        )

    def _offrir_produit(self, motif="Geste commercial", beneficiaire="Jean Passant"):
        return record_product_sale(
            gym=self.gym, product=self.produit, quantity=1, currency="CDF",
            method="cash", created_by=self.proprietaire,
            offert=True, motif=motif, beneficiaire=beneficiaire,
        )

    # --- L'abonnement offert ------------------------------------------------------------------

    def test_an_offered_subscription_costs_nothing_and_keeps_its_value(self):
        abonnement, paiement = self._offrir_abonnement()

        self.assertEqual(paiement.amount, Decimal("0.00"))
        self.assertEqual(paiement.amount_cdf, Decimal("0.00"))
        self.assertTrue(paiement.offert)
        self.assertEqual(paiement.valeur_offerte_cdf, self.valeur_abonnement)
        self.assertEqual(paiement.motif_offert, "Champion du club")
        self.assertTrue(abonnement.is_active)
        self.assertEqual((abonnement.end_date - abonnement.start_date).days + 1, 30)

    def test_the_member_really_gets_the_access(self):
        self._offrir_abonnement()
        self.membre.refresh_from_db()

        self.assertIsNotNone(self.membre.active_subscription)

    def test_a_gift_is_not_revenue(self):
        self._offrir_abonnement()

        self.assertEqual(Payment.objects.recettes().count(), 0)
        self.assertEqual(Payment.objects.offerts().count(), 1)

    def test_the_drawer_is_untouched(self):
        avant = self.caisse.expected_total()

        self._offrir_abonnement()

        self.caisse.refresh_from_db()
        self.assertEqual(self.caisse.expected_total(), avant)

    def test_a_gift_goes_to_the_open_register_even_without_ones_own(self):
        # Le proprietaire n'a pas de caisse a lui : le geste rejoint celle qui
        # est ouverte, comme un apport de fonds.
        _, paiement = self._offrir_abonnement()

        self.assertEqual(paiement.cash_register, self.caisse)

    def test_a_subscription_gift_without_a_reason_is_refused(self):
        with self.assertRaises(ValidationError):
            self._offrir_abonnement(motif="   ")

        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(MemberSubscription.objects.count(), 0)

    def test_a_paid_subscription_is_unchanged(self):
        _, paiement = record_subscription_payment(
            gym=self.gym, member=self.membre, plan=self.formule,
            currency="USD", method="cash", created_by=self.caissiere,
        )

        self.assertFalse(paiement.offert)
        self.assertEqual(paiement.amount, Decimal("25.00"))
        self.assertEqual(paiement.valeur_offerte_cdf, Decimal("0.00"))
        self.assertEqual(Payment.objects.recettes().count(), 1)

    # --- Le produit offert ---------------------------------------------------------------------

    def test_an_offered_product_leaves_the_stock_and_keeps_its_value(self):
        paiement = self._offrir_produit()

        self.produit.refresh_from_db()
        self.assertEqual(self.produit.quantity, 9)
        self.assertEqual(paiement.amount, Decimal("0.00"))
        self.assertEqual(paiement.valeur_offerte_cdf, Decimal("2000.00"))
        self.assertEqual(paiement.beneficiaire, "Jean Passant")

    def test_the_stock_movement_says_it_was_offered(self):
        self._offrir_produit()

        mouvement = StockMovement.objects.filter(product=self.produit).order_by("-id").first()
        self.assertEqual(mouvement.reason, "Offert")

    def test_a_product_gift_without_a_reason_is_refused(self):
        with self.assertRaises(ValidationError):
            self._offrir_produit(motif="")

        self.produit.refresh_from_db()
        self.assertEqual(self.produit.quantity, 10)
        self.assertEqual(Payment.objects.count(), 0)

    def test_a_product_can_be_offered_to_someone_who_is_not_a_member(self):
        paiement = self._offrir_produit()

        self.assertIsNone(paiement.member)
        self.assertEqual(paiement.beneficiaire, "Jean Passant")

    # --- Le montant nul -------------------------------------------------------------------------

    def test_only_a_gift_may_cost_nothing(self):
        vente = Payment(
            gym=self.gym, cash_register=self.caisse, amount=Decimal("0.00"),
            currency="CDF", method="cash", type="in", status="success",
        )
        with self.assertRaises(ValidationError):
            vente.full_clean()

        cadeau = Payment(
            gym=self.gym, cash_register=self.caisse, amount=Decimal("0.00"),
            currency="CDF", method="cash", type="in", status="success", offert=True,
        )
        cadeau.full_clean()

    # --- Le comptoir -----------------------------------------------------------------------------

    def _poster(self, **champs):
        donnees = {
            "sale_type": "subscription",
            "member": self.membre.id,
            "plan": self.formule.id,
            "currency": "USD",
            "method": "cash",
            "offert": "on",
            "motif_offert": "Champion du club",
        }
        donnees.update(champs)
        return self.client.post(reverse("pos:cashier_dashboard"), donnees)

    def test_the_owner_can_offer_from_the_counter(self):
        self._connecter(self.proprietaire)

        reponse = self._poster()

        self.assertEqual(reponse.status_code, 302)
        paiement = Payment.objects.offerts().get()
        self.assertEqual(paiement.member, self.membre)
        self.assertEqual(paiement.motif_offert, "Champion du club")

    def test_the_owner_can_offer_a_product_from_the_counter(self):
        self._connecter(self.proprietaire)

        self._poster(
            sale_type="product", product=self.produit.id, quantity="2",
            currency="CDF", beneficiaire="Jean Passant",
        )

        paiement = Payment.objects.offerts().get()
        self.assertEqual(paiement.valeur_offerte_cdf, Decimal("4000.00"))
        self.produit.refresh_from_db()
        self.assertEqual(self.produit.quantity, 8)

    def test_a_cashier_cannot_offer(self):
        self._connecter(self.caissiere)

        reponse = self._poster()

        self.assertEqual(reponse.status_code, 403)
        self.assertFalse(Payment.objects.exists())

    def test_a_manager_cannot_offer(self):
        gerant = User.objects.create_user(username="gerant-offert", password="pass12345")
        UserGymRole.objects.create(user=gerant, gym=self.gym, role="manager", is_active=True)
        self._connecter(gerant)

        reponse = self._poster()

        self.assertEqual(reponse.status_code, 403)
        self.assertFalse(Payment.objects.exists())

    def test_the_counter_refuses_a_gift_without_a_reason(self):
        self._connecter(self.proprietaire)

        self._poster(motif_offert="")

        self.assertFalse(Payment.objects.exists())

    def test_a_normal_sale_still_needs_an_open_register(self):
        # La caisse reste obligatoire pour encaisser : seul le geste offert,
        # qui ne remplit aucun tiroir, s'en passe.
        self._connecter(self.proprietaire)

        self._poster(offert="")

        self.assertFalse(Payment.objects.exists())

    def test_the_box_is_shown_to_the_owner_only(self):
        self._connecter(self.proprietaire)
        self.assertContains(self.client.get(reverse("pos:cashier_dashboard")), 'name="offert"')

        self._connecter(self.caissiere)
        self.assertNotContains(self.client.get(reverse("pos:cashier_dashboard")), 'name="offert"')

    # --- La caisse du jour et la periode -----------------------------------------------------------

    def test_the_day_register_shows_the_gifts_apart(self):
        from core.views import _tableau_de_caisse

        self._offrir_abonnement()

        caisse = _tableau_de_caisse(self.gym, timezone.localdate())

        self.assertEqual(caisse["offerts"], 1)
        self.assertEqual(caisse["valeur_offerte"], self.valeur_abonnement)
        self.assertEqual(caisse["encaissements"], Decimal("0.00"))

    def test_the_period_lists_the_gifts_apart(self):
        from django.test import RequestFactory

        from core.views import _get_period_window, _operations_de_periode

        self._offrir_abonnement()
        record_product_sale(
            gym=self.gym, product=self.produit, quantity=1, currency="CDF",
            method="cash", created_by=self.caissiere,
        )

        demande = RequestFactory().get("/")
        operations = _operations_de_periode(
            demande, self.gym, _get_period_window("day", timezone.localdate())
        )

        self.assertEqual(operations["offerts"]["page"].paginator.count, 1)
        self.assertEqual(operations["encaissements"]["page"].paginator.count, 1)
        self.assertEqual(operations["valeur_offerte"], self.valeur_abonnement)



class CadeauxDuPersonnelTests(TestCase):
    """Le gerant et la reception offrent un produit par jour et par client."""

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Cadeaux", slug="org-cadeaux")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Cadeaux",
            slug="gym-cadeaux", subdomain="gym-cadeaux",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})
        self.comptes = {}
        for role in ("owner", "manager", "reception", "cashier"):
            compte = User.objects.create_user(username=f"{role}-cadeau", password="pass12345")
            UserGymRole.objects.create(user=compte, gym=self.gym, role=role, is_active=True)
            self.comptes[role] = compte
        self.eau = Product.objects.create(
            gym=self.gym, name="Eau", price=Decimal("2000.00"), currency="CDF", quantity=10,
        )
        self.alice, self.bob = (
            Member.objects.create(
                gym=self.gym, first_name=prenom, last_name="Nzuzi", phone=telephone,
            )
            for prenom, telephone in (("Alice", "+243870000001"), ("Bob", "+243870000002"))
        )
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.comptes["cashier"],
            opening_amount=Decimal("10000.00"), exchange_rate=Decimal("2800.00"),
        )

    def _connecter(self, role):
        self.client.force_login(self.comptes[role])
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _offrir(self, role, motif="Anniversaire", membre=None, **champs):
        self._connecter(role)
        return self.client.post(
            reverse("pos:offrir_produit"),
            {
                "product": self.eau.id,
                "member": (membre or self.alice).id,
                "motif_offert": motif,
                **champs,
            },
        )

    def _stock(self):
        self.eau.refresh_from_db()
        return self.eau.quantity

    def test_an_employee_may_offer_to_several_clients(self):
        self._offrir("manager")
        self._offrir("manager", membre=self.bob)

        self.assertEqual(self._stock(), 8)
        self.assertEqual(Payment.objects.offerts_valides().count(), 2)
        self.assertEqual(Payment.objects.recettes().count(), 0)
        paiement = Payment.objects.offerts().get(member=self.bob)
        self.assertEqual(paiement.created_by, self.comptes["manager"])

    def test_a_cashier_cannot_offer_a_product(self):
        self._offrir("cashier")

        self.assertFalse(CadeauPersonnel.objects.exists())
        self.assertEqual(self._stock(), 10)

    def test_a_second_product_the_same_day_needs_an_explanation(self):
        self._offrir("manager")
        # La limite suit le client : changer d'employe ne la contourne pas.
        self._offrir("reception")
        self.assertEqual(self._stock(), 9)

        self._offrir("reception", motif_depassement="Bouteille percée")

        self.assertEqual(self._stock(), 8)
        cadeau = CadeauPersonnel.objects.latest("id")
        self.assertEqual(cadeau.motif_depassement, "Bouteille percée")
        self._connecter("owner")
        self.assertContains(
            self.client.get(reverse("pos:cashier_dashboard")), "Bouteille percée"
        )

    def test_a_first_product_keeps_no_explanation(self):
        self._offrir("manager", motif_depassement="Inutile")

        self.assertEqual(CadeauPersonnel.objects.get().motif_depassement, "")

    def test_a_double_click_offers_once(self):
        for _ in range(2):
            self._offrir("reception")
        self.assertEqual(self._stock(), 9)

        for _ in range(2):
            self._offrir("reception", motif_depassement="Bouteille percée")
        self.assertEqual(self._stock(), 8)

    def test_the_right_returns_the_next_day_or_after_a_cancellation(self):
        self._offrir("reception")
        annuler_geste_offert(Payment.objects.get(), "Erreur", par=self.comptes["owner"])
        self._offrir("reception", motif="Le bon produit")
        self.assertEqual(Payment.objects.offerts_valides().count(), 1)

        Payment.objects.update(created_at=timezone.now() - timedelta(days=1))
        self._offrir("reception", motif="Le lendemain")
        self.assertEqual(Payment.objects.offerts_valides().count(), 2)

    def test_a_reason_and_a_client_are_required(self):
        self._offrir("reception", motif="  ")
        self._offrir("reception", member="")

        self.assertFalse(CadeauPersonnel.objects.exists())
        self.assertEqual(self._stock(), 10)

    def test_the_owner_banner_stays_until_seen(self):
        self._offrir("reception")
        cadeau = CadeauPersonnel.objects.get()
        caisse = reverse("pos:cashier_dashboard")
        titre = "Produits offerts par le personnel"
        vu = reverse("pos:cadeau_vu", args=[cadeau.id])

        self.assertNotContains(self.client.get(caisse), titre)
        self.assertEqual(self.client.post(vu).status_code, 403)

        self._connecter("owner")
        self.assertContains(self.client.get(caisse), titre + " (1)")
        reponse = self.client.post(vu, {"next": "https://ailleurs.example/"})
        self.assertRedirects(reponse, caisse)
        self.assertNotContains(self.client.get(caisse), titre)

    def test_each_role_sees_its_own_form(self):
        attendus = {"owner": False, "manager": True, "reception": True, "cashier": False}
        for role, visible in attendus.items():
            self._connecter(role)
            page = self.client.get(reverse("pos:cashier_dashboard")).content.decode()
            self.assertEqual('id="offrirProduitModal"' in page, visible, role)

    def test_another_gym_is_out_of_reach(self):
        autre = Gym.objects.create(
            organization=self.organisation, name="Autre", slug="autre-c", subdomain="autre-c",
        )
        produit = Product.objects.create(
            gym=autre, name="Eau", price=Decimal("1.00"), currency="USD", quantity=5,
        )
        membre = Member.objects.create(
            gym=autre, first_name="Zoé", last_name="Ailleurs", phone="+243870000999",
        )

        self.assertEqual(self._offrir("manager", product=produit.id).status_code, 404)
        self.assertEqual(self._offrir("manager", membre=membre).status_code, 404)

    def test_the_daily_bottle_and_the_gift_ignore_each_other(self):
        from subscriptions import avantages
        from subscriptions.models import OfferItem, SubscriptionOffer

        formule = SubscriptionPlan.objects.create(
            gym=self.gym, name="Premium", duration_days=30, price=Decimal("25.00"),
        )
        offre = SubscriptionOffer.objects.create(gym=self.gym, name="Bouteille quotidienne")
        OfferItem.objects.create(offer=offre, product=self.eau, quantity=1, frequency="jour")
        formule.offers.add(offre)
        for membre in (self.alice, self.bob):
            record_subscription_payment(
                gym=self.gym, member=membre, plan=formule, currency="USD",
                method="cash", created_by=self.comptes["cashier"],
            )

        # Le cadeau d'abord, la bouteille ensuite - puis l'inverse.
        self._offrir("reception")
        avantages.remettre_du_jour(self.alice, self.eau.id, par=self.comptes["reception"])
        avantages.remettre_du_jour(self.bob, self.eau.id, par=self.comptes["reception"])
        self._offrir("reception", membre=self.bob)

        self.assertEqual(self._stock(), 6)
        self.assertEqual(CadeauPersonnel.objects.filter(motif_depassement="").count(), 2)


class AnnulationGesteOffertTests(TestCase):
    """Un geste offert par erreur se corrige le jour meme, et laisse sa trace."""

    def setUp(self):
        from subscriptions.models import BenefitMovement, SubscriptionOffer, OfferItem

        self.BenefitMovement = BenefitMovement
        self.organisation = Organization.objects.create(name="Org Annul", slug="org-annul")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Annul",
            slug="gym-annul", subdomain="gym-annul",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.proprietaire = User.objects.create_user(username="proprio-annul", password="pass12345")
        UserGymRole.objects.create(user=self.proprietaire, gym=self.gym, role="owner", is_active=True)
        self.caissiere = User.objects.create_user(username="caissiere-annul", password="pass12345")
        UserGymRole.objects.create(user=self.caissiere, gym=self.gym, role="cashier", is_active=True)

        self.membre = Member.objects.create(
            gym=self.gym, first_name="Alice", last_name="Nzuzi", phone="+243880000001",
        )
        self.serviette = Product.objects.create(
            gym=self.gym, name="Serviette", price=Decimal("5000.00"), currency="CDF", quantity=20,
        )
        self.eau = Product.objects.create(
            gym=self.gym, name="Eau", price=Decimal("2000.00"), currency="CDF", quantity=10,
        )
        self.formule = SubscriptionPlan.objects.create(
            gym=self.gym, name="Premium", duration_days=30, price=Decimal("25.00"),
        )
        # La formule remet une serviette : le kit doit se reprendre avec le geste.
        offre = SubscriptionOffer.objects.create(gym=self.gym, name="Kit Premium")
        OfferItem.objects.create(offer=offre, product=self.serviette, quantity=1)
        self.formule.offers.add(offre)

        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("10000.00"), exchange_rate=Decimal("2800.00"),
        )

    def _connecter(self, utilisateur):
        self.client.force_login(utilisateur)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _offrir_abonnement(self):
        return record_subscription_payment(
            gym=self.gym, member=self.membre, plan=self.formule, currency="USD",
            method="cash", created_by=self.proprietaire, offert=True, motif="Champion",
        )

    def _offrir_produit(self, quantite=2):
        return record_product_sale(
            gym=self.gym, product=self.eau, quantity=quantite, currency="CDF",
            method="cash", created_by=self.proprietaire, offert=True,
            motif="Geste commercial", beneficiaire="Jean Passant",
        )

    # --- Le produit -------------------------------------------------------------------------------

    def test_cancelling_a_product_gift_puts_it_back_in_stock(self):
        paiement = self._offrir_produit()
        self.eau.refresh_from_db()
        self.assertEqual(self.eau.quantity, 8)

        annuler_geste_offert(paiement, "Erreur de saisie", par=self.proprietaire)

        self.eau.refresh_from_db()
        self.assertEqual(self.eau.quantity, 10)
        paiement.refresh_from_db()
        self.assertIsNotNone(paiement.annule_le)
        self.assertEqual(paiement.annule_par, self.proprietaire)
        self.assertEqual(paiement.motif_annulation, "Erreur de saisie")

    def test_the_stock_movement_says_it_was_a_cancellation(self):
        paiement = self._offrir_produit()

        annuler_geste_offert(paiement, "Erreur de saisie", par=self.proprietaire)

        mouvement = StockMovement.objects.filter(product=self.eau).order_by("-id").first()
        self.assertEqual(mouvement.movement_type, "in")
        self.assertIn("Annulation", mouvement.reason)

    # --- L'abonnement ------------------------------------------------------------------------------

    def test_cancelling_a_subscription_gift_closes_the_access_and_takes_the_kit_back(self):
        from subscriptions import avantages

        abonnement, paiement = self._offrir_abonnement()
        self.assertEqual(avantages.solde(self.membre, self.serviette), 1)

        annuler_geste_offert(paiement, "Erreur de saisie", par=self.proprietaire)

        abonnement.refresh_from_db()
        self.assertFalse(abonnement.is_active)
        self.assertEqual(avantages.solde(self.membre, self.serviette), 0)
        self.membre.refresh_from_db()
        self.assertIsNone(self.membre.active_subscription)

    def test_a_kit_already_handed_over_blocks_the_cancellation(self):
        from subscriptions import avantages

        _, paiement = self._offrir_abonnement()
        avantages.remettre(self.membre, self.serviette.id, 1, par=self.caissiere)

        with self.assertRaises(ValidationError):
            annuler_geste_offert(paiement, "Erreur de saisie", par=self.proprietaire)

        paiement.refresh_from_db()
        self.assertIsNone(paiement.annule_le)
        self.assertTrue(paiement.subscription.is_active)

    # --- Les garde-fous -----------------------------------------------------------------------------

    def test_a_cancellation_needs_a_reason(self):
        paiement = self._offrir_produit()

        with self.assertRaises(ValidationError):
            annuler_geste_offert(paiement, "   ", par=self.proprietaire)

        self.eau.refresh_from_db()
        self.assertEqual(self.eau.quantity, 8)

    def test_a_gift_is_cancelled_only_once(self):
        paiement = self._offrir_produit()
        annuler_geste_offert(paiement, "Erreur", par=self.proprietaire)

        with self.assertRaises(ValidationError):
            annuler_geste_offert(paiement, "Encore", par=self.proprietaire)

        self.eau.refresh_from_db()
        self.assertEqual(self.eau.quantity, 10)

    def test_yesterdays_gift_can_no_longer_be_cancelled(self):
        paiement = self._offrir_produit()
        Payment.objects.filter(pk=paiement.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        paiement.refresh_from_db()

        with self.assertRaises(ValidationError):
            annuler_geste_offert(paiement, "Trop tard", par=self.proprietaire)

        self.eau.refresh_from_db()
        self.assertEqual(self.eau.quantity, 8)

    def test_the_lock_never_joins_an_optional_table(self):
        # PostgreSQL refuse FOR UPDATE sur le cote possiblement NULL d'une
        # jointure externe : verrouiller le paiement avec son produit, son
        # abonnement ou son membre - tous facultatifs - faisait echouer
        # l'annulation en production, la ou SQLite l'acceptait en test.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        paiement = self._offrir_produit()

        with CaptureQueriesContext(connection) as requetes:
            annuler_geste_offert(paiement, "Erreur de saisie", par=self.proprietaire)

        lectures = [
            requete["sql"]
            for requete in requetes.captured_queries
            if requete["sql"].upper().startswith("SELECT") and "pos_payment" in requete["sql"]
        ]
        self.assertTrue(lectures)
        for sql in lectures:
            self.assertNotIn("LEFT OUTER JOIN", sql.upper())

    def test_a_paid_sale_is_not_cancelled_here(self):
        paiement = record_product_sale(
            gym=self.gym, product=self.eau, quantity=1, currency="CDF",
            method="cash", created_by=self.caissiere,
        )

        with self.assertRaises(ValidationError):
            annuler_geste_offert(paiement, "Erreur", par=self.proprietaire)

    # --- Les comptes ---------------------------------------------------------------------------------

    def test_a_cancelled_gift_no_longer_counts_but_stays_listed(self):
        from core.views import _tableau_de_caisse

        paiement = self._offrir_produit()
        annuler_geste_offert(paiement, "Erreur", par=self.proprietaire)

        caisse = _tableau_de_caisse(self.gym, timezone.localdate())

        self.assertEqual(caisse["offerts"], 0)
        self.assertEqual(caisse["valeur_offerte"], Decimal("0.00"))
        self.assertEqual(Payment.objects.offerts().count(), 1)
        self.assertEqual(Payment.objects.offerts_valides().count(), 0)

    def test_the_period_lists_it_with_its_cancellation(self):
        from django.test import RequestFactory

        from core.views import _get_period_window, _operations_de_periode

        paiement = self._offrir_produit()
        annuler_geste_offert(paiement, "Erreur de saisie", par=self.proprietaire)

        operations = _operations_de_periode(
            RequestFactory().get("/"), self.gym,
            _get_period_window("day", timezone.localdate()),
        )

        self.assertEqual(operations["offerts"]["page"].paginator.count, 1)
        self.assertEqual(operations["valeur_offerte"], Decimal("0.00"))

    # --- Le comptoir -----------------------------------------------------------------------------------

    def test_the_owner_cancels_from_the_counter(self):
        paiement = self._offrir_produit()
        self._connecter(self.proprietaire)

        reponse = self.client.post(
            reverse("pos:annuler_offert", args=[paiement.id]), {"motif": "Erreur de saisie"}
        )

        self.assertEqual(reponse.status_code, 302)
        paiement.refresh_from_db()
        self.assertIsNotNone(paiement.annule_le)
        self.assertTrue(
            SensitiveActivityLog.objects.filter(action="pos.gift_cancelled").exists()
        )

    def test_a_cashier_cannot_cancel(self):
        paiement = self._offrir_produit()
        self._connecter(self.caissiere)

        reponse = self.client.post(
            reverse("pos:annuler_offert", args=[paiement.id]), {"motif": "Erreur"}
        )

        self.assertEqual(reponse.status_code, 403)
        paiement.refresh_from_db()
        self.assertIsNone(paiement.annule_le)

    def test_the_counter_refuses_a_cancellation_without_a_reason(self):
        paiement = self._offrir_produit()
        self._connecter(self.proprietaire)

        self.client.post(reverse("pos:annuler_offert", args=[paiement.id]), {"motif": ""})

        paiement.refresh_from_db()
        self.assertIsNone(paiement.annule_le)

    def test_the_button_is_shown_on_todays_gift_only(self):
        paiement = self._offrir_produit()
        self._connecter(self.proprietaire)
        adresse = reverse("pos:annuler_offert", args=[paiement.id])

        self.assertContains(self.client.get(reverse("pos:cashier_dashboard")), adresse)

        Payment.objects.filter(pk=paiement.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        self.assertNotContains(self.client.get(reverse("pos:cashier_dashboard")), adresse)

    def test_the_cashier_does_not_see_the_button(self):
        paiement = self._offrir_produit()
        self._connecter(self.caissiere)

        reponse = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertNotContains(reponse, reverse("pos:annuler_offert", args=[paiement.id]))



class EcartDeCaisseTests(TestCase):
    """
    Tant que le tiroir n'est pas compte, il n'y a pas d'ecart.

    Afficher zero pendant la session laissait croire a un controle qui n'avait
    pas eu lieu.
    """

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Écart", slug="org-ecart")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Écart",
            slug="gym-ecart", subdomain="gym-ecart",
        )
        for code in ("POS", "MEMBERS"):
            module, _ = Module.objects.get_or_create(code=code, defaults={"name": code})
            GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.proprietaire = User.objects.create_user(username="proprio-ecart", password="pass12345")
        UserGymRole.objects.create(user=self.proprietaire, gym=self.gym, role="owner", is_active=True)
        self.caissiere = User.objects.create_user(username="caissiere-ecart", password="pass12345")
        UserGymRole.objects.create(user=self.caissiere, gym=self.gym, role="cashier", is_active=True)

        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("10000.00"), exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.proprietaire)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _cloturer(self, ecart, caisse=None):
        caisse = caisse or self.caisse
        caisse.closing_amount = Decimal("10000.00") + ecart
        caisse.difference = ecart
        caisse.closed_by = self.caissiere
        caisse.closed_at = timezone.now()
        caisse.is_closed = True
        caisse.save()
        return caisse

    def _tableau(self):
        from core.views import _tableau_de_caisse

        return _tableau_de_caisse(self.gym, timezone.localdate())

    # --- La regle ---------------------------------------------------------------------------------

    def test_an_open_session_has_no_variance_yet(self):
        tableau = self._tableau()

        self.assertFalse(tableau["ecart_connu"])
        self.assertEqual(tableau["ton_ecart"], "neutre")
        self.assertEqual(tableau["en_cours_non_comptees"], 1)

    def test_a_counted_drawer_that_matches_is_green(self):
        self._cloturer(Decimal("0.00"))

        tableau = self._tableau()

        self.assertTrue(tableau["ecart_connu"])
        self.assertEqual(tableau["ton_ecart"], "normal")
        self.assertEqual(tableau["ecart"], Decimal("0.00"))

    def test_missing_money_is_red(self):
        self._cloturer(Decimal("-2000.00"))

        self.assertEqual(self._tableau()["ton_ecart"], "urgent")

    def test_extra_money_is_orange(self):
        self._cloturer(Decimal("2000.00"))

        self.assertEqual(self._tableau()["ton_ecart"], "attention")

    def test_one_counted_and_one_still_open(self):
        autre = CashRegister.objects.create(
            gym=self.gym, opened_by=self.proprietaire,
            opening_amount=Decimal("5000.00"), exchange_rate=Decimal("2800.00"),
        )
        self._cloturer(Decimal("-1000.00"))

        tableau = self._tableau()

        self.assertTrue(tableau["ecart_connu"])
        self.assertEqual(tableau["en_cours_non_comptees"], 1)
        self.assertEqual(tableau["ecart"], Decimal("-1000.00"))
        self.assertTrue(autre.pk)

    def test_the_period_says_nothing_without_a_counted_drawer(self):
        from core.views import _bilan_de_periode, _get_period_window

        bilan = _bilan_de_periode(self.gym, _get_period_window("day", timezone.localdate()))

        self.assertFalse(bilan["ecart_connu"])
        self.assertEqual(bilan["ton_ecart"], "neutre")

    def test_the_period_shows_the_variance_once_counted(self):
        from core.views import _bilan_de_periode, _get_period_window

        self._cloturer(Decimal("-2000.00"))

        bilan = _bilan_de_periode(self.gym, _get_period_window("day", timezone.localdate()))

        self.assertTrue(bilan["ecart_connu"])
        self.assertEqual(bilan["ton_ecart"], "urgent")

    # --- Les ecrans -------------------------------------------------------------------------------

    def _page_tableau_de_bord(self):
        return self.client.get(reverse("core:gym_dashboard", args=[self.gym.id]))

    def test_the_dashboard_says_to_be_determined_during_the_session(self):
        reponse = self._page_tableau_de_bord()

        self.assertContains(reponse, "À déterminer")
        self.assertContains(reponse, "pendant la session")

    def test_the_dashboard_shows_the_amount_once_counted(self):
        self._cloturer(Decimal("-2000.00"))

        reponse = self._page_tableau_de_bord()

        self.assertNotContains(reponse, "pendant la session")
        self.assertContains(reponse, "ton-urgent")

    def test_the_counted_column_stays_empty_until_counted(self):
        contexte = self._page_tableau_de_bord().context

        ligne = contexte["caisse"]["sessions"][0]
        self.assertFalse(ligne["est_compte"])
        self.assertFalse(ligne["ecart_connu"])

    def test_the_history_shows_nothing_counted_for_an_open_session(self):
        # L'historique ne liste les caisses ouvertes que sur demande.
        reponse = self.client.get(reverse("pos:register_history"), {"status": "open"})

        self.assertContains(reponse, "À déterminer")
        # Le badge d'ecart nul ne doit pas apparaitre : rien n'a ete compte.
        self.assertNotContains(reponse, 'px-3 py-2">0 CDF')

    def test_the_history_colours_a_shortfall_in_red(self):
        self._cloturer(Decimal("-2000.00"))

        reponse = self.client.get(reverse("pos:register_history"))

        self.assertContains(reponse, "bg-danger")
        self.assertNotContains(reponse, "À déterminer")

    def test_the_history_colours_a_surplus_in_orange(self):
        self._cloturer(Decimal("2000.00"))

        reponse = self.client.get(reverse("pos:register_history"))

        self.assertContains(reponse, "bg-warning text-dark px-3 py-2")



class ColonnesDeCaisseTests(TestCase):
    """
    Le tableau des caisses se lit sans traduire.

    "Theorique", "Compte", "Ecart" demandaient de deviner ; et "Clôture"
    melangeait l'etat de la caisse avec l'heure de sa clôture.
    """

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Colonnes", slug="org-colonnes")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Colonnes",
            slug="gym-colonnes", subdomain="gym-colonnes",
        )
        for code in ("POS", "MEMBERS"):
            module, _ = Module.objects.get_or_create(code=code, defaults={"name": code})
            GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.proprietaire = User.objects.create_user(username="proprio-colonnes", password="pass12345")
        UserGymRole.objects.create(user=self.proprietaire, gym=self.gym, role="owner", is_active=True)
        self.caissiere = User.objects.create_user(username="caissiere-colonnes", password="pass12345")
        UserGymRole.objects.create(user=self.caissiere, gym=self.gym, role="cashier", is_active=True)
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("10000.00"), exchange_rate=Decimal("2800.00"),
        )

        self.client.force_login(self.proprietaire)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _page(self):
        return self.client.get(reverse("core:gym_dashboard", args=[self.gym.id]))

    def _cloturer(self):
        self.caisse.closing_amount = Decimal("10000.00")
        self.caisse.difference = Decimal("0.00")
        self.caisse.closed_by = self.caissiere
        self.caisse.closed_at = timezone.now()
        self.caisse.is_closed = True
        self.caisse.save()
        return self.caisse

    def test_each_column_says_what_it_holds(self):
        reponse = self._page()

        for intitule in (
            "Fonds initial",
            "Solde théorique",
            "Solde réellement compté",
            "Écart constaté",
            "Statut",
            "Clôture",
        ):
            with self.subTest(intitule=intitule):
                self.assertContains(reponse, intitule)

    def test_an_open_session_is_in_progress_and_has_no_closing_time(self):
        reponse = self._page()

        self.assertContains(reponse, "En cours")
        self.assertContains(reponse, "pas encore clôturée")

    def test_a_closed_session_shows_its_real_closing_time(self):
        caisse = self._cloturer()

        reponse = self._page()

        heure = timezone.localtime(caisse.closed_at).strftime("%d/%m %H:%M")
        self.assertContains(reponse, heure)
        self.assertContains(reponse, "Clôturée")
        self.assertNotContains(reponse, "pas encore clôturée")

    def test_the_status_no_longer_hides_in_the_closing_column(self):
        # "En cours" appartient au statut : le laisser dans la colonne Clôture
        # faisait lire une heure la ou il n'y en avait pas.
        page = self._page().content.decode("utf-8")

        entetes = page[page.index("<th>Statut</th>"):]
        self.assertIn("En cours", entetes)
        self.assertLess(page.index("<th>Statut</th>"), page.index("<th>Clôture</th>"))

    def test_the_history_speaks_the_same_language(self):
        reponse = self.client.get(reverse("pos:register_history"))

        self.assertContains(reponse, "Fonds initial")
        self.assertContains(reponse, "Solde réellement compté")
        self.assertContains(reponse, "Écart constaté")
        self.assertNotContains(reponse, "Total réel")



class RegistreDesDecaissementsTests(TestCase):
    """
    Le registre se tourne page par page.

    Il etait coupe aux 300 sorties les plus recentes : les plus anciennes
    n'etaient atteignables qu'en resserrant les dates a l'aveugle.
    """

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Registre", slug="org-registre")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Registre",
            slug="gym-registre", subdomain="gym-registre",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.gerant = User.objects.create_user(username="gerant-registre", password="pass12345")
        UserGymRole.objects.create(user=self.gerant, gym=self.gym, role="manager", is_active=True)
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.gerant,
            opening_amount=Decimal("500000.00"), exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.gerant)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()
        self.url = reverse("pos:expense_register")

    def _decaissements(self, combien, motif="Achat", montant="1000.00"):
        for numero in range(combien):
            record_expense(
                gym=self.gym, amount=Decimal(montant), currency="CDF", method="cash",
                category="expense", description=f"{motif} {numero}",
                created_by=self.gerant, source_app="pos", source_model="ManualExpense",
            )

    def test_a_short_list_shows_no_pagination(self):
        self._decaissements(3)

        reponse = self.client.get(self.url)

        self.assertEqual(len(reponse.context["expenses"]), 3)
        self.assertNotContains(reponse, "Suivante")

    def test_a_long_list_is_cut_into_pages(self):
        self._decaissements(55)

        reponse = self.client.get(self.url)

        self.assertEqual(len(reponse.context["expenses"]), 50)
        self.assertEqual(reponse.context["total_count"], 55)
        self.assertContains(reponse, "Suivante")
        self.assertContains(reponse, "1-50 sur 55")

    def test_the_next_page_shows_the_rest(self):
        self._decaissements(55)

        reponse = self.client.get(self.url, {"page": "2"})

        self.assertEqual(len(reponse.context["expenses"]), 5)
        self.assertContains(reponse, "Précédente")

    def test_nothing_is_hidden_any_more(self):
        # Au-delà de 300, les plus anciennes restaient inaccessibles.
        self._decaissements(60)
        vues = set()

        for numero_page in (1, 2):
            reponse = self.client.get(self.url, {"page": numero_page})
            vues.update(depense.id for depense in reponse.context["expenses"])

        self.assertEqual(len(vues), 60)

    def test_turning_the_page_keeps_the_filters(self):
        self._decaissements(55, motif="Carburant")
        self._decaissements(3, motif="Eau")

        reponse = self.client.get(self.url, {"search": "Carburant"})

        self.assertEqual(reponse.context["total_count"], 55)
        self.assertIn("search=Carburant", reponse.context["filtres_conserves"])
        self.assertNotIn("page=", reponse.context["filtres_conserves"])
        self.assertContains(reponse, "?search=Carburant&page=2")

    def test_the_totals_cover_the_whole_period_not_the_page(self):
        self._decaissements(55, montant="1000.00")

        reponse = self.client.get(self.url)

        self.assertEqual(reponse.context["total_cdf"], Decimal("55000.00"))

    def test_an_impossible_page_falls_back_on_the_last_one(self):
        self._decaissements(55)

        reponse = self.client.get(self.url, {"page": "99"})

        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse.context["page"].number, 2)



class HistoriqueDesCaissesTests(TestCase):
    """L'historique des caisses se tourne page par page."""

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Caisses", slug="org-caisses")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Caisses",
            slug="gym-caisses", subdomain="gym-caisses",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})
        self.gerant = User.objects.create_user(username="gerant-caisses", password="pass12345")
        UserGymRole.objects.create(user=self.gerant, gym=self.gym, role="manager", is_active=True)
        self.client.force_login(self.gerant)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()
        self.url = reverse("pos:register_history")

    def _caisses(self, combien, ecart=Decimal("0.00")):
        for numero in range(combien):
            caisse = CashRegister.objects.create(
                gym=self.gym, opened_by=self.gerant,
                opening_amount=Decimal("1000.00"), exchange_rate=Decimal("2800.00"),
            )
            caisse.closing_amount = Decimal("1000.00") + ecart
            caisse.difference = ecart
            caisse.closed_by = self.gerant
            caisse.closed_at = timezone.now() - timedelta(minutes=numero)
            caisse.is_closed = True
            caisse.save()

    def test_a_long_history_is_cut_into_pages(self):
        self._caisses(55)

        reponse = self.client.get(self.url)

        self.assertEqual(len(reponse.context["registers"]), 50)
        self.assertEqual(reponse.context["sessions_trouvees"], 55)
        self.assertContains(reponse, "1-50 sur 55")

    def test_the_next_page_shows_the_rest(self):
        self._caisses(55)

        reponse = self.client.get(self.url, {"page": "2"})

        self.assertEqual(len(reponse.context["registers"]), 5)

    def test_nothing_is_lost_between_the_pages(self):
        self._caisses(60)
        vues = set()

        for numero in (1, 2):
            reponse = self.client.get(self.url, {"page": numero})
            vues.update(caisse.id for caisse in reponse.context["registers"])

        self.assertEqual(len(vues), 60)

    def test_turning_the_page_keeps_the_filter(self):
        self._caisses(55, ecart=Decimal("-100.00"))

        reponse = self.client.get(self.url, {"status": "closed"})

        self.assertIn("status=closed", reponse.context["filtres_conserves"])
        self.assertNotIn("page=", reponse.context["filtres_conserves"])

    def test_a_short_history_shows_no_pagination(self):
        self._caisses(3)

        reponse = self.client.get(self.url)

        self.assertEqual(reponse.context["sessions_trouvees"], 3)
        self.assertNotContains(reponse, "Suivante")



class DetailDeCaisseTests(TestCase):
    """Les mouvements d'une session se tournent page par page."""

    def setUp(self):
        self.organisation = Organization.objects.create(name="Org Détail", slug="org-detail")
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Détail",
            slug="gym-detail", subdomain="gym-detail",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})
        self.gerant = User.objects.create_user(username="gerant-detail", password="pass12345")
        UserGymRole.objects.create(user=self.gerant, gym=self.gym, role="manager", is_active=True)
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.gerant,
            opening_amount=Decimal("1000.00"), exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.gerant)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()
        self.url = reverse("pos:register_detail", args=[self.caisse.id])

    def _mouvements(self, combien):
        for _ in range(combien):
            record_expense(
                gym=self.gym, amount=Decimal("500.00"), currency="CDF", method="cash",
                category="expense", description="Achat", created_by=self.gerant,
                source_app="pos", source_model="ManualExpense",
            )

    def test_a_busy_day_is_cut_into_pages(self):
        self._mouvements(55)

        reponse = self.client.get(self.url)

        self.assertEqual(len(reponse.context["payments"]), 50)
        self.assertEqual(reponse.context["mouvements_trouves"], 55)
        self.assertContains(reponse, "Suivante")

    def test_the_next_page_shows_the_rest(self):
        self._mouvements(55)

        reponse = self.client.get(self.url, {"page": "2"})

        self.assertEqual(len(reponse.context["payments"]), 5)

    def test_a_quiet_day_shows_no_pagination(self):
        self._mouvements(3)

        reponse = self.client.get(self.url)

        self.assertNotContains(reponse, "Suivante")



class ProvenanceDuFondsTests(TestCase):
    """
    Le fonds d'ouverture n'est pas de l'argent neuf.

    Une salle ouvre avec ce que la veille a laisse. Le systeme comptait ce
    fonds comme une somme qui apparait : la meme somme se lisait deux fois
    d'une journee a l'autre, et un tiroir jamais vide affichait un excedent a
    chaque clôture.
    """

    def setUp(self):
        self.organisation = Organization.objects.create(
            name="Org Fonds", slug="org-fonds"
        )
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Fonds",
            slug="gym-fonds", subdomain="gym-fonds",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.caissiere = User.objects.create_user(
            username="caisse-fonds", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissiere, gym=self.gym, role="cashier", is_active=True
        )
        self.client.force_login(self.caissiere)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _veille(self, compte="100000.00"):
        """La caisse d'hier, clôturee et comptee."""
        caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("0.00"), exchange_rate=Decimal("2800.00"),
        )
        caisse.closing_amount = Decimal(compte)
        caisse.difference = Decimal("0.00")
        caisse.closed_by = self.caissiere
        caisse.closed_at = timezone.now()
        caisse.is_closed = True
        caisse.save()
        return caisse

    def _ouvrir(self, montant="50000", provenance="reprise"):
        donnees = {"opening_amount": montant, "exchange_rate": "2800"}
        if provenance is not None:
            donnees["provenance_fonds"] = provenance
        return self.client.post(reverse("pos:open_register"), donnees, follow=True)

    def _ouverte(self):
        return CashRegister.objects.filter(
            gym=self.gym, is_closed=False
        ).order_by("-id").first()

    # --- La question est posee ---------------------------------------------------

    def test_a_float_without_an_origin_is_refused(self):
        self._veille()

        reponse = self._ouvrir(provenance=None)

        self.assertIn("d'où vient ce fonds", str(list(reponse.context["messages"])[0]).lower())
        self.assertIsNone(self._ouverte())

    def test_opening_at_zero_asks_nothing(self):
        # Rien dans le tiroir, rien a expliquer.
        reponse = self._ouvrir(montant="0", provenance=None)

        self.assertIsNotNone(self._ouverte())
        self.assertEqual(self._ouverte().fonds_explique, "")

    # --- Un fonds repris -----------------------------------------------------------

    def test_a_carried_float_names_the_register_it_comes_from(self):
        veille = self._veille()

        self._ouvrir()

        ouverte = self._ouverte()
        self.assertEqual(ouverte.provenance_fonds, CashRegister.PROVENANCE_REPRISE)
        self.assertEqual(ouverte.caisse_source, veille)
        self.assertIn(veille.session_code, ouverte.fonds_explique)

    def test_a_carried_float_cannot_exceed_what_was_counted(self):
        # Au-delà, cet argent vient d'ailleurs - et cela doit se dire.
        self._veille(compte="100000.00")

        reponse = self._ouvrir(montant="150000")

        self.assertIn("100000", str(list(reponse.context["messages"])[0]))
        self.assertIsNone(self._ouverte())

    def test_nothing_to_carry_from_when_no_register_was_closed(self):
        reponse = self._ouvrir()

        self.assertIn("aucune caisse", str(list(reponse.context["messages"])[0]).lower())
        self.assertIsNone(self._ouverte())

    # --- Un apport exterieur -------------------------------------------------------

    def test_an_outside_contribution_is_recorded_as_such(self):
        self._veille()

        self._ouvrir(provenance="apport")

        ouverte = self._ouverte()
        self.assertEqual(ouverte.provenance_fonds, CashRegister.PROVENANCE_APPORT)
        self.assertIsNone(ouverte.caisse_source)
        self.assertEqual(ouverte.fonds_explique, "Apporté de l'extérieur")

    def test_an_outside_contribution_is_not_capped(self):
        # Il n'y a rien a depasser : cet argent ne vient pas de la veille.
        self._veille(compte="1000.00")

        self._ouvrir(montant="500000", provenance="apport")

        self.assertIsNotNone(self._ouverte())

    # --- Ce que le modele refuse ----------------------------------------------------

    def test_a_carried_float_without_a_source_is_refused_by_the_model(self):
        caisse = CashRegister(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("5000.00"), exchange_rate=Decimal("2800.00"),
            provenance_fonds=CashRegister.PROVENANCE_REPRISE,
        )

        with self.assertRaises(ValidationError):
            caisse.full_clean()

    def test_a_source_from_another_gym_is_refused(self):
        ailleurs = Gym.objects.create(
            organization=self.organisation, name="Gym Voisine",
            slug="gym-voisine-fonds", subdomain="gym-voisine-fonds",
        )
        etrangere = CashRegister.objects.create(
            gym=ailleurs, opened_by=self.caissiere,
            opening_amount=Decimal("0.00"), exchange_rate=Decimal("2800.00"),
        )

        caisse = CashRegister(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("5000.00"), exchange_rate=Decimal("2800.00"),
            provenance_fonds=CashRegister.PROVENANCE_REPRISE,
            caisse_source=etrangere,
        )

        with self.assertRaises(ValidationError):
            caisse.full_clean()

    # --- Ce que l'ecran montre --------------------------------------------------------

    def test_the_opening_screen_recalls_what_the_previous_register_left(self):
        self._veille(compte="123000.00")

        reponse = self.client.get(reverse("pos:cashier_dashboard"))

        # Le filtre groupe les milliers avec une espace insecable.
        self.assertContains(reponse, "123 000")
        self.assertContains(reponse, "Repris de la caisse précédente")

    def test_the_dashboard_says_where_the_float_came_from(self):
        veille = self._veille()
        self._ouvrir()
        proprietaire = User.objects.create_user(
            username="proprio-fonds", password="pass12345"
        )
        UserGymRole.objects.create(
            user=proprietaire, gym=self.gym, role="owner", is_active=True
        )
        self.client.force_login(proprietaire)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

        reponse = self.client.get(reverse("core:gym_dashboard", args=[self.gym.id]))

        self.assertContains(reponse, f"Repris de {veille.session_code}")

    # --- Les anciennes sessions ---------------------------------------------------------

    def test_older_registers_are_left_unexplained_rather_than_guessed(self):
        # Une reponse inventee vaudrait moins que l'absence de reponse.
        ancienne = self._veille()

        self.assertEqual(ancienne.provenance_fonds, CashRegister.PROVENANCE_INCONNUE)



class MontantsLisiblesTests(TestCase):
    """
    "192000,00 CDF" oblige l'oeil a compter les chiffres.

    Le filtre qui groupe les milliers existait et servait au tableau de bord ;
    aucun des cinq ecrans de caisse ne l'appelait.
    """

    GABARITS = (
        "cashier.html",
        "close_register.html",
        "expense_register.html",
        "register_detail.html",
        "register_history.html",
    )

    def setUp(self):
        self.organisation = Organization.objects.create(
            name="Org Montants", slug="org-montants"
        )
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Montants",
            slug="gym-montants", subdomain="gym-montants",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.caissiere = User.objects.create_user(
            username="caisse-montants", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissiere, gym=self.gym, role="cashier", is_active=True
        )
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("192000.00"), exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.caissiere)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def test_the_cashier_screen_groups_the_thousands(self):
        reponse = self.client.get(reverse("pos:cashier_dashboard"))

        self.assertContains(reponse, "192\u00a0000")
        self.assertNotContains(reponse, "192000,00")

    def test_the_closing_screen_groups_them_too(self):
        reponse = self.client.get(reverse("pos:close_register", args=[self.caisse.id]))

        self.assertContains(reponse, "192\u00a0000")
        self.assertNotContains(reponse, "192000,00")

    def test_every_cash_screen_loads_the_filter(self):
        # Un gabarit qui l'oublie affiche des montants bruts sans rien signaler.
        dossier = Path(settings.BASE_DIR) / "pos" / "templates" / "pos"

        for nom in self.GABARITS:
            with self.subTest(gabarit=nom):
                self.assertIn(
                    "{% load formats %}",
                    (dossier / nom).read_text(encoding="utf-8"),
                )

    def test_no_amount_is_printed_raw_any_more(self):
        import re

        dossier = Path(settings.BASE_DIR) / "pos" / "templates" / "pos"
        nu = re.compile(r"\{\{\s*[A-Za-z_][\w.]*\s*\}\}\s*(CDF|USD)\b")

        for nom in self.GABARITS:
            with self.subTest(gabarit=nom):
                self.assertIsNone(nu.search((dossier / nom).read_text(encoding="utf-8")))

    def test_a_shortfall_keeps_a_single_sign(self):
        # Le filtre porte le signe ; un "+" ecrit dans le gabarit ferait double.
        gabarit = (
            Path(settings.BASE_DIR) / "pos" / "templates" / "pos" / "register_history.html"
        ).read_text(encoding="utf-8")

        self.assertNotIn(">+{{ r.difference|montant_signe }}", gabarit)

    def test_the_form_fields_are_left_alone(self):
        # Une espace insecable dans un champ de saisie casserait l'envoi.
        gabarit = (
            Path(settings.BASE_DIR) / "pos" / "templates" / "pos" / "cashier.html"
        ).read_text(encoding="utf-8")

        for ligne in gabarit.splitlines():
            if 'value="' in ligne and "|montant" in ligne:
                self.fail(f"Un champ de saisie a été mis en forme : {ligne.strip()}")


class ConfirmationDesEcartsTests(TestCase):
    """
    Clore une caisse avec un ecart, positif comme negatif, se confirme.

    La confirmation s'affiche dans le navigateur : ces tests verrouillent ce
    que le gabarit lui donne pour la construire. Le comportement lui-même a
    ete verifie dans un vrai navigateur.
    """

    def setUp(self):
        self.organisation = Organization.objects.create(
            name="Org Ecarts", slug="org-ecarts"
        )
        self.gym = Gym.objects.create(
            organization=self.organisation, name="Gym Ecarts",
            slug="gym-ecarts", subdomain="gym-ecarts",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        self.caissiere = User.objects.create_user(
            username="caisse-ecarts", password="pass12345"
        )
        UserGymRole.objects.create(
            user=self.caissiere, gym=self.gym, role="cashier", is_active=True
        )
        self.caisse = CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissiere,
            opening_amount=Decimal("192000.50"), exchange_rate=Decimal("2800.00"),
        )
        self.client.force_login(self.caissiere)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _page(self):
        return self.client.get(reverse("pos:close_register", args=[self.caisse.id]))

    def test_the_expected_total_reaches_the_browser_as_a_number(self):
        # En francais, "192000,50" serait lu 192000 par parseFloat : chaque
        # cloture afficherait un faux ecart de 50 centimes.
        self.assertContains(self._page(), 'data-attendu="192000.50"')

    def test_a_positive_gap_asks_for_confirmation_like_a_negative_one(self):
        reponse = self._page()

        self.assertContains(reponse, "Écart négatif : il manque")
        self.assertContains(reponse, "Écart positif : il y a")
        self.assertContains(reponse, "window.confirm(message)")

    def test_the_old_broken_confirmation_is_gone(self):
        # L'apostrophe de "L'ecart" fermait la chaine JavaScript : le
        # navigateur ignorait la confirmation et la caisse se fermait sans rien
        # demander.
        self.assertNotContains(self._page(), "confirm('Cloturer définitivement")

    def test_closing_still_records_the_positive_gap(self):
        self.client.post(
            reverse("pos:close_register", args=[self.caisse.id]),
            {"real_amount": "193000.50"},
        )

        self.caisse.refresh_from_db()
        self.assertTrue(self.caisse.is_closed)
        self.assertEqual(self.caisse.difference, Decimal("1000.00"))
