from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Avg, Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.audit import log_sensitive_action
from pos.services import record_expense
from smartclub.access_control import MACHINE_ROLES
from smartclub.decorators import module_required, role_required

from .alerts import upcoming_maintenances
from .forms import DeclassementForm, MachineForm, MaintenanceLogForm
from .kpis import (
    PERIOD_CHOICES,
    build_machine_kpis,
    get_period_window,
    machines_queryset,
    maintenance_queryset,
)
from .models import Machine, MaintenanceLog
from smartclub.navigation import rester_sur_la_page


def _validation_message(exc):
    return exc.messages[0] if getattr(exc, "messages", None) else str(exc)


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def machine_list(request):
    gym = request.gym
    machines = machines_queryset(gym).order_by("name")

    status_filter = request.GET.get("status")
    if status_filter:
        machines = machines.filter(status=status_filter)

    type_filter = request.GET.get("type")
    if type_filter in dict(Machine.EQUIPMENT_TYPES):
        machines = machines.filter(equipment_type=type_filter)

    # Le parc courant est ce qui sert tous les jours. Les equipements
    # declasses restent consultables, mais ne polluent plus la liste de
    # travail : on les demande explicitement.
    show_declassed = request.GET.get("declasses") == "1"
    if not show_declassed and status_filter != Machine.STATUS_DECLASSED:
        machines = machines.exclude(status=Machine.STATUS_DECLASSED)

    paginator = Paginator(machines, 10)
    machines_page = paginator.get_page(request.GET.get("page"))
    period_data = get_period_window("month")

    context = {
        "gym": gym,
        "machines": machines_page,
        "status_filter": status_filter,
        "type_filter": type_filter,
        "show_declassed": show_declassed,
        "status_choices": Machine.STATUS,
        "type_choices": Machine.EQUIPMENT_TYPES,
        **build_machine_kpis(gym, period_data),
    }
    return render(request, "machines/machine_list.html", context)


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def machine_detail(request, machine_id):
    machine = get_object_or_404(Machine, id=machine_id, gym=request.gym)
    maintenance_logs = machine.maintenance_logs.all().order_by("-created_at")

    context = {
        "gym": request.gym,
        "machine": machine,
        "maintenance_logs": maintenance_logs,
        "maintenance_total_cost": maintenance_logs.aggregate(total=Sum("cost"))["total"] or 0,
    }
    return render(request, "machines/machine_detail.html", context)


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def machine_create(request):
    gym = request.gym

    if request.method == "POST":
        form = MachineForm(request.POST)
        if form.is_valid():
            machine = form.save(commit=False)
            machine.gym = gym
            machine.save()
            messages.success(request, f'Machine "{machine.name}" creee avec succes.')
            return redirect("machines:detail", machine_id=machine.id)
    else:
        form = MachineForm()

    return render(
        request,
        "machines/machine_form.html",
        {"gym": gym, "form": form, "title": "Ajouter un equipement"},
    )


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def machine_update(request, machine_id):
    machine = get_object_or_404(Machine, id=machine_id, gym=request.gym)

    if request.method == "POST":
        form = MachineForm(request.POST, instance=machine)
        if form.is_valid():
            form.save()
            messages.success(request, f'Machine "{machine.name}" modifiee avec succes.')
            return redirect("machines:detail", machine_id=machine.id)
    else:
        form = MachineForm(instance=machine)

    return render(
        request,
        "machines/machine_form.html",
        {
            "gym": request.gym,
            "form": form,
            "machine": machine,
            "title": "Modifier l'equipement",
        },
    )


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def machine_delete(request, machine_id):
    machine = get_object_or_404(Machine, id=machine_id, gym=request.gym)

    if request.method == "POST":
        if machine.maintenance_logs.filter(pos_payment__isnull=False).exists():
            messages.error(
                request,
                "Impossible de supprimer cette machine car certaines maintenances sont deja liees a des paiements POS.",
            )
            return redirect("machines:detail", machine_id=machine.id)
        machine_name = machine.name
        maintenance_count = machine.maintenance_logs.count()
        machine.delete()
        log_sensitive_action(
            request,
            "machines.machine_deleted",
            "Machine",
            machine_name,
            metadata={"machine_id": machine_id, "maintenances_supprimees": maintenance_count},
            gym=request.gym,
        )
        messages.success(request, f'Machine "{machine_name}" supprimee avec succes.')
        return rester_sur_la_page(request, "machines:list")

    return render(
        request,
        "machines/machine_confirm_delete.html",
        {"gym": request.gym, "machine": machine},
    )


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def machine_declass(request, machine_id):
    """
    Sortie d'un equipement du parc.

    Un accessoire use n'a pas d'autre issue : on ne le repare pas. Une machine
    en fin de vie suit le meme chemin, apres ses maintenances. Dans les deux
    cas la fiche reste, avec sa date et son motif, pour que les couts deja
    engages restent lisibles.
    """
    machine = get_object_or_404(Machine, id=machine_id, gym=request.gym)

    if machine.is_declassed:
        messages.info(request, f'"{machine.name}" est deja declasse.')
        return redirect("machines:detail", machine_id=machine.id)

    if request.method == "POST":
        form = DeclassementForm(request.POST)
        if form.is_valid():
            motif = form.motif_complet()
            machine.declass(reason=motif, on=form.cleaned_data["date_declassement"])
            log_sensitive_action(
                request,
                "machines.equipment_declassed",
                "Machine",
                machine.name,
                metadata={
                    "machine_id": machine.id,
                    "nature": machine.equipment_type,
                    "motif": motif,
                    "date": str(machine.declassed_on),
                },
                gym=request.gym,
            )
            messages.success(request, f'"{machine.name}" a ete sorti du parc.')
            return redirect("machines:detail", machine_id=machine.id)
    else:
        form = DeclassementForm(initial={"date_declassement": timezone.localdate()})

    return render(
        request,
        "machines/machine_declass.html",
        {"gym": request.gym, "machine": machine, "form": form},
    )


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
@require_POST
def machine_return_to_service(request, machine_id):
    """Annule un declassement : une erreur de saisie doit pouvoir se corriger."""
    machine = get_object_or_404(Machine, id=machine_id, gym=request.gym)

    if not machine.is_declassed:
        messages.info(request, f'"{machine.name}" est deja en service.')
        return redirect("machines:detail", machine_id=machine.id)

    ancien_motif = machine.declassed_reason
    machine.return_to_service()
    log_sensitive_action(
        request,
        "machines.equipment_returned_to_service",
        "Machine",
        machine.name,
        metadata={
            "machine_id": machine.id,
            "nature": machine.equipment_type,
            "motif_annule": ancien_motif,
        },
        gym=request.gym,
    )
    messages.success(request, f'"{machine.name}" est de nouveau en service.')
    return redirect("machines:detail", machine_id=machine.id)


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def maintenance_log_create(request, machine_id):
    machine = get_object_or_404(Machine, id=machine_id, gym=request.gym)

    if not machine.is_maintainable:
        messages.error(
            request,
            "Un accessoire ne s'entretient pas : declassez-le s'il est hors d'usage."
            if machine.is_accessory
            else "Cet equipement est declasse : remettez-le en service avant d'y engager une depense.",
        )
        return redirect("machines:detail", machine_id=machine.id)

    if request.method == "POST":
        form = MaintenanceLogForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    log = form.save(commit=False)
                    log.machine = machine

                    if log.cost and log.cost > 0:
                        pos_payment = record_expense(
                            gym=request.gym,
                            amount=log.cost,
                            currency="CDF",
                            method="cash",
                            category="maintenance",
                            description=f"Maintenance machine: {machine.name}",
                            created_by=request.user,
                            source_app="machines",
                            source_model="Machine",
                            source_id=machine.id,
                        )
                        log.pos_payment = pos_payment

                    log.save()

                    if log.pos_payment_id:
                        log.pos_payment.source_model = "MaintenanceLog"
                        log.pos_payment.source_id = log.id
                        log.pos_payment.save(update_fields=["source_model", "source_id"])

                    if request.POST.get("change_status"):
                        new_status = request.POST.get("status")
                        # Le declassement exige une date et un motif : il ne
                        # peut pas se glisser dans une fiche de maintenance.
                        statuts_en_service = {
                            Machine.STATUS_OK,
                            Machine.STATUS_MAINTENANCE,
                            Machine.STATUS_BROKEN,
                        }
                        if new_status in statuts_en_service:
                            machine.status = new_status
                            machine.save(update_fields=["status"])
            except ValidationError as exc:
                messages.error(request, _validation_message(exc))
                return redirect("machines:add_maintenance", machine_id=machine.id)

            log_sensitive_action(
                request,
                "machines.maintenance_recorded",
                "MaintenanceLog",
                f"{machine.name} - {log.description[:60]}",
                metadata={
                    "maintenance_id": log.id,
                    "machine_id": machine.id,
                    "cout": str(log.cost or 0),
                    "paiement_pos": log.pos_payment_id,
                },
                gym=request.gym,
            )
            messages.success(request, f'Maintenance ajoutee pour "{machine.name}" avec succes.')
            return redirect("machines:detail", machine_id=machine.id)
    else:
        form = MaintenanceLogForm()

    return render(
        request,
        "machines/maintenance_form.html",
        {
            "gym": request.gym,
            "machine": machine,
            "form": form,
            "title": f"Ajouter une maintenance - {machine.name}",
        },
    )


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def maintenance_list(request):
    gym = request.gym
    maintenances = maintenance_queryset(gym).order_by("-created_at")

    paginator = Paginator(maintenances, 15)
    maintenances_page = paginator.get_page(request.GET.get("page"))

    stats = {
        "total": maintenances.count(),
        "total_cost": maintenances.aggregate(total=Sum("cost"))["total"] or 0,
        "average_cost": maintenances.aggregate(avg=Avg("cost"))["avg"] or 0,
        "by_machine": maintenances.values("machine__name").annotate(
            count=Count("id"),
            total=Sum("cost"),
        ),
    }

    return render(
        request,
        "machines/maintenance_list.html",
        {"gym": gym, "maintenances": maintenances_page, "stats": stats},
    )


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def maintenance_dashboard(request):
    gym = request.gym
    period_data = get_period_window(request.GET.get("period", "month"))
    all_maintenances = maintenance_queryset(gym)
    period_maintenances = all_maintenances.filter(
        created_at__date__range=(period_data["start_date"], period_data["end_date"])
    )
    machine_kpis = build_machine_kpis(gym, period_data)

    machines_by_status = {
        "ok": machine_kpis["machines_ok"],
        "maintenance": machine_kpis["machines_maintenance"],
        "broken": machine_kpis["machines_broken"],
    }
    top_maintenance_machines = (
        machines_queryset(gym)
        .annotate(maintenance_count=Count("maintenance_logs"))
        .filter(maintenance_count__gt=0)
        .order_by("-maintenance_count", "name")[:5]
    )
    maintenance_cost_by_machine = (
        period_maintenances.values("machine__name")
        .annotate(total_cost=Sum("cost"), count=Count("id"))
        .order_by("-total_cost")[:5]
    )

    context = {
        "gym": gym,
        "period_choices": PERIOD_CHOICES,
        "selected_period": period_data["key"],
        "period_label": period_data["label"],
        "period_start": period_data["start_date"],
        "period_end": period_data["end_date"],
        "machines_by_status": machines_by_status,
        "recent_maintenances": all_maintenances.order_by("-created_at")[:10],
        # Le bandeau annonce l'echeance ; cette page doit dire laquelle.
        "upcoming_maintenances": upcoming_maintenances(gym),
        "top_maintenance_machines": top_maintenance_machines,
        "maintenance_cost_by_machine": maintenance_cost_by_machine,
        **machine_kpis,
    }
    return render(request, "machines/maintenance_dashboard_v2.html", context)


@login_required
@module_required("MACHINES")
@role_required(MACHINE_ROLES)
def maintenance_delete(request, maintenance_id):
    maintenance = get_object_or_404(
        MaintenanceLog,
        id=maintenance_id,
        machine__gym=request.gym,
    )
    machine = maintenance.machine

    if request.method == "POST":
        if maintenance.pos_payment_id:
            messages.error(
                request,
                "Impossible de supprimer cette maintenance car elle est deja liee a un paiement POS.",
            )
            return redirect("machines:detail", machine_id=machine.id)
        cost = maintenance.cost
        description = maintenance.description
        maintenance.delete()
        log_sensitive_action(
            request,
            "machines.maintenance_deleted",
            "MaintenanceLog",
            f"{machine.name} - {description[:60]}",
            metadata={
                "maintenance_id": maintenance_id,
                "machine_id": machine.id,
                "cout": str(cost),
            },
            gym=request.gym,
        )
        messages.success(request, "Log de maintenance supprime avec succes.")
        return redirect("machines:detail", machine_id=machine.id)

    return render(
        request,
        "machines/maintenance_confirme_delete.html",
        {"gym": request.gym, "maintenance": maintenance},
    )
