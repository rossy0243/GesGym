# subscriptions/urls.py
from django.urls import path
from .views import (
    bulk_pause,
    bulk_pause_page,
    bulk_resume,
    create_offer,
    create_plan,
    acknowledge_correction,
    cancel_subscription,
    annuler_avantage,
    remettre_avantage,
    correct_subscription,
    correct_subscription_plan,
    create_subscription,
    delete_plan,
    edit_offer,
    edit_plan,
    plan_list,
)

app_name = 'subscriptions'

urlpatterns = [
    path('subscription-plans/', plan_list, name='subscription_plan_list'),
    path('subscription-plans/create/', create_plan, name='create_subscription_plan'),
    path('subscription-plans/edit/<int:plan_id>/', edit_plan, name='edit_subscription_plan'),
    path('subscription-plans/delete/<int:plan_id>/', delete_plan, name='delete_subscription_plan'),
    path('subscription-offers/create/', create_offer, name='create_subscription_offer'),
    path('subscription-offers/edit/<int:offer_id>/', edit_offer, name='edit_subscription_offer'),
    path('subscriptions/create/', create_subscription, name='create_subscription'),
    path('subscriptions/<int:subscription_id>/corriger/', correct_subscription, name='correct_subscription'),
    path('subscriptions/<int:subscription_id>/corriger-formule/', correct_subscription_plan, name='correct_subscription_plan'),
    path('subscriptions/<int:subscription_id>/annuler/', cancel_subscription, name='cancel_subscription'),
    path('corrections/<int:correction_id>/vue/', acknowledge_correction, name='acknowledge_correction'),
    path('avantages/<int:member_id>/remettre/', remettre_avantage, name='remettre_avantage'),
    path('avantages/remises/<int:movement_id>/annuler/', annuler_avantage, name='annuler_avantage'),
    path('subscriptions/bulk-pause/', bulk_pause_page, name='bulk_pause_page'),
    path('subscriptions/bulk-pause/pause/', bulk_pause, name='bulk_pause'),
    path('subscriptions/bulk-pause/resume/', bulk_resume, name='bulk_resume'),
]
