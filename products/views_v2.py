from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Sum
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render

from core.audit import log_sensitive_action
from smartclub.access_control import PRODUCT_ROLES
from smartclub.decorators import module_required, role_required

from .forms import ProductForm, StockMovementForm
from .kpis import build_product_kpis, products_queryset, stock_value, movements_queryset
from django.core.paginator import Paginator

from .models import Product, StockMovement
from .pricing import gym_exchange_rate
from smartclub.navigation import rester_sur_la_page


# Assez pour parcourir un rayon d'un coup d'oeil, assez peu pour que la page
# reste legere sur un telephone.
PRODUITS_PAR_PAGE = 50


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def product_list(request):
    gym = request.gym
    products = products_queryset(gym).order_by("name")

    active_filter = request.GET.get("active")
    if active_filter == "active":
        products = products.filter(is_active=True)
    elif active_filter == "inactive":
        products = products.filter(is_active=False)

    low_stock = request.GET.get("low_stock")
    if low_stock:
        products = products.filter(quantity__lte=5, quantity__gt=0)

    out_of_stock = request.GET.get("out_of_stock")
    if out_of_stock:
        products = products.filter(quantity=0, is_active=True)

    # Un catalogue complet sur une seule page devenait interminable, et c'est
    # ici qu'aboutissent les liens du tableau de bord.
    pages = Paginator(products, PRODUITS_PAR_PAGE)
    page = pages.get_page(request.GET.get("page"))

    parametres = request.GET.copy()
    parametres.pop("page", None)

    context = {
        "gym": gym,
        "products": page,
        "page": page,
        "filtres_conserves": parametres.urlencode(),
        "produits_trouves": pages.count,
        "active_filter": active_filter,
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        **build_product_kpis(gym),
    }
    return render(request, "products/product_list.html", context)


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def product_detail(request, product_id):
    product = get_object_or_404(Product, id=product_id, gym=request.gym)
    product.stock_value = stock_value(product, gym_exchange_rate(request.gym))
    movements = product.movements.filter(gym=request.gym).order_by("-created_at")[:20]
    total_in = product.movements.filter(gym=request.gym, movement_type="in").aggregate(Sum("quantity"))["quantity__sum"] or 0
    total_out = product.movements.filter(gym=request.gym, movement_type="out").aggregate(Sum("quantity"))["quantity__sum"] or 0

    context = {
        "gym": request.gym,
        "product": product,
        "movements": movements,
        "total_in": total_in,
        "total_out": total_out,
    }
    return render(request, "products/product_detail.html", context)


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def product_create(request):
    gym = request.gym

    if request.method == "POST":
        form = ProductForm(request.POST)
        if form.is_valid():
            product = form.save(commit=False)
            product.gym = gym
            product.save()

            if product.quantity > 0:
                StockMovement.objects.create(
                    gym=gym,
                    product=product,
                    quantity=product.quantity,
                    movement_type="in",
                    reason="Stock initial",
                )

            # Modifier et supprimer un produit laissaient une trace, pas le
            # creer. Un catalogue qui s'enrichit sans qu'on sache par qui est
            # aussi difficile a relire qu'un catalogue qui se vide.
            log_sensitive_action(
                request,
                "products.product_created",
                "Product",
                product.name,
                metadata={
                    "product_id": product.id,
                    "prix": str(product.price),
                    "stock_initial": product.quantity,
                },
                gym=gym,
            )

            messages.success(request, f'Produit "{product.name}" cree avec succes.')
            return redirect("products:detail", product_id=product.id)
    else:
        form = ProductForm()

    return render(
        request,
        "products/product_form.html",
        {"gym": gym, "form": form, "title": "Ajouter un produit"},
    )


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def product_update(request, product_id):
    product = get_object_or_404(Product, id=product_id, gym=request.gym)
    previous_quantity = product.quantity

    if request.method == "POST":
        form = ProductForm(request.POST, instance=product)
        if form.is_valid():
            with transaction.atomic():
                product = form.save()
                delta = product.quantity - previous_quantity
                if delta:
                    StockMovement.objects.create(
                        gym=request.gym,
                        product=product,
                        quantity=abs(delta),
                        movement_type="in" if delta > 0 else "out",
                        reason="Ajustement manuel",
                    )
            if delta:
                log_sensitive_action(
                    request,
                    "products.stock_adjusted",
                    "Product",
                    product.name,
                    metadata={
                        "product_id": product.id,
                        "avant": previous_quantity,
                        "apres": product.quantity,
                        "ecart": delta,
                    },
                    gym=request.gym,
                )
            messages.success(request, f'Produit "{product.name}" modifie avec succes.')
            return redirect("products:detail", product_id=product.id)
    else:
        form = ProductForm(instance=product)

    return render(
        request,
        "products/product_form.html",
        {
            "gym": request.gym,
            "form": form,
            "product": product,
            "title": "Modifier le produit",
        },
    )


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def product_delete(request, product_id):
    product = get_object_or_404(Product, id=product_id, gym=request.gym)

    if request.method == "POST":
        product.is_active = False
        product.save(update_fields=["is_active"])
        log_sensitive_action(
            request,
            "products.product_deactivated",
            "Product",
            product.name,
            metadata={"product_id": product.id, "stock_restant": product.quantity},
            gym=request.gym,
        )
        messages.success(request, f'Produit "{product.name}" desactive avec succes.')
        return rester_sur_la_page(request, "products:list")

    return render(
        request,
        "products/product_confirm_delete.html",
        {"gym": request.gym, "product": product},
    )


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def stock_movement_create(request, product_id):
    product = get_object_or_404(Product, id=product_id, gym=request.gym)

    if request.method == "POST":
        form = StockMovementForm(request.POST)
        if form.is_valid():
            quantity = form.cleaned_data["quantity"]
            # Seules les entrees se saisissent a la main : une sortie provient
            # forcement d'une vente encaissee, qui decremente deja le stock.
            movement_type = "in"
            reason = form.cleaned_data["reason"]

            try:
                avant = product.quantity
                product.update_stock(quantity, movement_type, reason)
                log_sensitive_action(
                    request,
                    "products.stock_movement",
                    "Product",
                    product.name,
                    metadata={
                        "product_id": product.id,
                        "sens": movement_type,
                        "quantite": quantity,
                        "avant": avant,
                        "apres": product.quantity,
                        "motif": reason or "",
                    },
                    gym=request.gym,
                )
                messages.success(request, f"Entree de stock enregistree : {product.name} - {quantity}.")
                return redirect("products:detail", product_id=product.id)
            except ValueError as exc:
                messages.error(request, str(exc))
    else:
        form = StockMovementForm()

    context = {
        "gym": request.gym,
        "product": product,
        "form": form,
        "title": f"Entree de stock - {product.name}",
    }
    return render(request, "products/stock_movement_form.html", context)


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def stock_movement_list(request):
    gym = request.gym
    movements = movements_queryset(gym).order_by("-created_at")
    product_id = request.GET.get("product")
    movement_type = request.GET.get("movement_type")

    if product_id:
        movements = movements.filter(product_id=product_id, product__gym=gym)
    if movement_type:
        movements = movements.filter(movement_type=movement_type)

    paginator = Paginator(movements, 30)
    movements_page = paginator.get_page(request.GET.get("page"))

    context = {
        "gym": gym,
        "movements": movements_page,
        "products": Product.objects.filter(gym=gym, is_active=True).order_by("name"),
        "selected_product": product_id,
        "selected_type": movement_type,
        "movement_types": StockMovement.MOVEMENT_TYPE,
        **build_product_kpis(gym),
    }
    return render(request, "products/stock_movement_list.html", context)


@login_required
@module_required("PRODUCTS")
@role_required(PRODUCT_ROLES)
def stock_dashboard(request):
    gym = request.gym
    kpis = build_product_kpis(gym)
    context = {
        "gym": gym,
        "total_products": kpis["total_products"],
        "total_value": kpis["stock_value_total"],
        "low_stock_products": kpis["low_stock_products"],
        "out_of_stock_products": kpis["out_of_stock_products"],
        "top_value_products": kpis["top_value_products"],
        "recent_movements": kpis["recent_stock_movements"],
        **kpis,
    }
    return render(request, "products/stock_dashboard.html", context)
