import json
import re
import decimal
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from django.db.models import Q
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.permissions import require_permission
from .models import MedicineCatalog, PharmacyItem, PharmacyBatch, DoctorFavorite, DispensedItem, PharmacyBill
from . import stock


def _get_clinic(request):
    return request.user.staff_profile.clinic


@require_permission('can_view_pharmacy')
def pharmacy_dashboard(request):
    clinic = _get_clinic(request)

    # Pending dispense: all today's visits without a bill (any status except no_show/cancelled)
    from reception.models import Visit
    from django.utils import timezone as tz
    today = tz.localdate()
    pending_dispense = (
        Visit.objects
        .filter(clinic=clinic, visit_date=today)
        .exclude(status__in=['no_show', 'cancelled'])
        .exclude(pharmacy_bill__isnull=False)
        .select_related('patient')
        .prefetch_related('prescription__doctor')
        .order_by('token_number')
    )

    items = (
        PharmacyItem.objects
        .filter(clinic=clinic)
        .select_related('medicine')
        .prefetch_related('batches', 'batches__receipts')
        .order_by('medicine__name', 'custom_name')
    )

    low_stock_items = [i for i in items if i.low_stock]
    out_of_stock_items = [i for i in items if not i.in_stock]
    total_in_stock = sum(1 for i in items if i.in_stock)
    low_stock_count = len(low_stock_items)

    import datetime
    from django.utils import timezone as tz
    today = tz.localdate()
    today_plus_90 = (today + datetime.timedelta(days=90)).strftime('%Y-%m-%d')
    expiring_3m_count = 0
    expiring_6m_count = 0
    expired_items_count = 0
    for item in items:
        item_has_expired = False
        for batch in item.batches.all():
            if batch.quantity > 0 and batch.expiry_date:
                days = (batch.expiry_date - today).days
                if days < 0:
                    item_has_expired = True
                elif days <= 90:
                    expiring_3m_count += 1
                elif days <= 180:
                    expiring_6m_count += 1
        if item_has_expired:
            expired_items_count += 1

    # Layer 1: batches with ₹0 price that still have stock — warn the pharmacist
    zero_price_batches = list(
        PharmacyBatch.objects
        .filter(item__clinic=clinic, unit_price=0, quantity__gt=0)
        .select_related('item__medicine')
        .order_by('item__medicine__name', 'item__custom_name')
    )

    return render(request, 'pharmacy/dashboard.html', {
        'duplicate_groups': stock.duplicate_groups(items),
        'items': items,
        'clinic': clinic,
        'low_stock_items': low_stock_items,
        'out_of_stock_items': out_of_stock_items,
        'total_in_stock': total_in_stock,
        'low_stock_count': low_stock_count,
        'expiring_3m_count': expiring_3m_count,
        'expiring_6m_count': expiring_6m_count,
        'expired_items_count': expired_items_count,
        'today_plus_90': today_plus_90,
        'pending_dispense': pending_dispense,
        'zero_price_batches': zero_price_batches,
    })


def _wants_json(request):
    return 'application/json' in request.headers.get('Accept', '')


def _read_batch_fields(post, require_price=True):
    """Parse the batch fields shared by add/edit forms. Raises StockInputError."""
    fields = {
        'batch_number': stock.clean_batch_number(post.get('batch_number')),
        'expiry_date': stock.parse_expiry(post.get('expiry_date')),
        'quantity': stock.parse_quantity(post.get('quantity')),
        'unit_price': stock.parse_price(post.get('unit_price'), 'Unit price (MRP per unit)'),
        'purchase_price': stock.parse_price(post.get('purchase_price'), 'Purchase price'),
        'purchase_gst_percent': stock.parse_gst(post.get('purchase_gst_percent'), 'Purchase GST %'),
    }
    # Layer 3: reject zero/missing price at the server side
    if require_price and fields['unit_price'] <= 0:
        raise stock.StockInputError(
            'Unit price (MRP per unit) must be greater than ₹0. '
            'Medicines with no price will bill patients ₹0.'
        )
    return fields


def _merged_message(request, item, batch, added):
    from django.contrib import messages
    messages.info(
        request,
        f'Batch {batch.batch_number} of {item.display_name} was already in stock — '
        f'added {added} units to it (now {batch.quantity}).'
    )


@require_permission('can_edit_inventory')
def add_stock_view(request):
    clinic = _get_clinic(request)

    if request.method == 'POST':
        def fail(msg):
            if _wants_json(request):
                return JsonResponse({'ok': False, 'error': msg}, status=400)
            return render(request, 'pharmacy/add_stock.html', {'error': msg})

        catalog_id = request.POST.get('catalog_id')
        medicine = None
        if catalog_id:
            medicine = MedicineCatalog.objects.filter(pk=catalog_id).first() if str(catalog_id).isdigit() else None
        try:
            custom_name = stock.parse_text(request.POST.get('custom_name'), 250, 'Medicine name')
            custom_generic_name = stock.parse_text(request.POST.get('custom_generic_name'), 250, 'Generic name')
            reorder_raw = request.POST.get('reorder_level')
            if not medicine and not custom_name:
                return fail('Please select a medicine from catalog or enter a custom name.')
            reorder_level = stock.parse_quantity(reorder_raw, 'Reorder level') if str(reorder_raw or '').strip() else 10
            fields = _read_batch_fields(request.POST)
        except stock.StockInputError as e:
            return fail(str(e))

        # Same medicine already in inventory (ignoring case, spacing, "Tab"/"Tablet" etc.)?
        item = stock.find_matching_item(clinic, medicine=medicine, custom_name=custom_name)
        if item:
            item.reorder_level = reorder_level
            update = ['reorder_level', 'updated_at']
            if medicine and not item.medicine_id:
                # A scanned/custom entry is the same as this catalog medicine — link it
                item.medicine = medicine
                update.append('medicine')
            if not item.medicine_id and custom_generic_name:
                item.custom_generic_name = custom_generic_name
                update.append('custom_generic_name')
            item.save(update_fields=update)
        else:
            item = PharmacyItem.objects.create(
                clinic=clinic,
                medicine=medicine,
                custom_name=custom_name if not medicine else '',
                custom_generic_name=custom_generic_name if not medicine else '',
                reorder_level=reorder_level,
            )

        batch, merged = stock.add_stock(item, **fields, added_by=request.user.staff_profile)
        if _wants_json(request):
            return JsonResponse({
                'ok': True, 'item_id': item.pk, 'item_name': item.display_name,
                'batch_id': batch.pk, 'merged': merged, 'batch_quantity': batch.quantity,
            })
        if merged:
            _merged_message(request, item, batch, fields['quantity'])
        return redirect('pharmacy:dashboard')

    # On GET: check if the URL has an item_id shortcut (from "Add Batch" button)
    prefill_item = None
    suggested_price = ''
    suggested_purchase_price = ''
    suggested_purchase_gst = ''
    item_id = request.GET.get('item_id')
    if item_id and str(item_id).isdigit():
        prefill_item = PharmacyItem.objects.filter(pk=item_id, clinic=clinic).select_related('medicine').prefetch_related('batches').first()
        if prefill_item:
            last_batch = prefill_item.batches.order_by('-received_date', '-id').first()
            if last_batch:
                if last_batch.unit_price > 0:
                    suggested_price = str(last_batch.unit_price)
                if last_batch.purchase_price > 0:
                    suggested_purchase_price = str(last_batch.purchase_price)
                if last_batch.purchase_gst_percent > 0:
                    suggested_purchase_gst = str(last_batch.purchase_gst_percent)

    return render(request, 'pharmacy/add_stock.html', {
        'prefill_item': prefill_item,
        'suggested_price': suggested_price,
        'suggested_purchase_price': suggested_purchase_price,
        'suggested_purchase_gst': suggested_purchase_gst,
    })


@require_permission('can_edit_inventory')
def add_batch_view(request, pk):
    """Adds a batch to an existing PharmacyItem (tops up the batch if the number already exists)."""
    clinic = _get_clinic(request)
    item = get_object_or_404(PharmacyItem, pk=pk, clinic=clinic)

    if request.method == 'POST':
        try:
            fields = _read_batch_fields(request.POST)
        except stock.StockInputError as e:
            return render(request, 'pharmacy/add_batch.html', {'item': item, 'error': str(e)})
        batch, merged = stock.add_stock(item, **fields, added_by=request.user.staff_profile)
        if merged:
            _merged_message(request, item, batch, fields['quantity'])
        return redirect('pharmacy:dashboard')

    # GET: pre-fill price from most recently added batch so pharmacist doesn't re-type unchanged MRPs
    last_batch = item.batches.order_by('-received_date', '-id').first()
    suggested_price = str(last_batch.unit_price) if last_batch and last_batch.unit_price > 0 else ''
    suggested_purchase_price = str(last_batch.purchase_price) if last_batch and last_batch.purchase_price > 0 else ''
    suggested_purchase_gst = str(last_batch.purchase_gst_percent) if last_batch and last_batch.purchase_gst_percent > 0 else ''
    return render(request, 'pharmacy/add_batch.html', {
        'item': item,
        'suggested_price': suggested_price,
        'suggested_purchase_price': suggested_purchase_price,
        'suggested_purchase_gst': suggested_purchase_gst,
    })


@require_permission('can_edit_inventory')
def edit_batch_view(request, pk):
    """Edit a specific PharmacyBatch."""
    clinic = _get_clinic(request)
    batch = get_object_or_404(PharmacyBatch, pk=pk, item__clinic=clinic)

    if request.method == 'POST':
        def fail(msg):
            return render(request, 'pharmacy/edit_batch.html', {'batch': batch, 'error': msg})
        try:
            fields = _read_batch_fields(request.POST)
            custom_generic_name = stock.parse_text(request.POST.get('custom_generic_name'), 250, 'Generic composition')
        except stock.StockInputError as e:
            return fail(str(e))

        clash = stock.batch_number_taken(batch.item, fields['batch_number'], exclude_pk=batch.pk)
        if clash:
            return fail(
                f'Batch {clash.batch_number} already exists for this medicine. '
                f'Edit that batch instead, or delete this one.'
            )

        for name, value in fields.items():
            setattr(batch, name, value)
        try:
            with transaction.atomic():
                batch.save()
        except IntegrityError:
            return fail('Another batch with this number was just added. Please reload and try again.')
        # Also save generic composition on the item if it's a custom medicine
        if not batch.item.medicine:
            batch.item.custom_generic_name = custom_generic_name
            batch.item.save(update_fields=['custom_generic_name', 'updated_at'])
        return redirect('pharmacy:dashboard')

    return render(request, 'pharmacy/edit_batch.html', {'batch': batch})


@require_permission('can_edit_inventory')
@require_POST
def delete_batch_view(request, pk):
    """Remove a batch. Sold batches are archived (bills still need them); others are deleted.
    If the medicine has no batches left it is removed too."""
    from django.contrib import messages
    clinic = _get_clinic(request)
    batch = get_object_or_404(PharmacyBatch, pk=pk, item__clinic=clinic)
    item = batch.item
    with transaction.atomic():
        stock.remove_batch(batch)
        if not item.batches.exists():
            stock.remove_item(item)
    label = f'Batch {batch.batch_number}' if batch.batch_number else 'Batch'
    messages.success(request, f'{label} of {item.display_name} removed from inventory.')
    return redirect('pharmacy:dashboard')


@require_permission('can_edit_inventory')
def edit_item_view(request, pk):
    """Edit a PharmacyItem's name, generic composition, and reorder level."""
    clinic = _get_clinic(request)
    item = get_object_or_404(PharmacyItem, pk=pk, clinic=clinic)

    if request.method == 'POST':
        try:
            reorder_level = stock.parse_quantity(request.POST.get('reorder_level'), 'Reorder level')
            custom_name = stock.parse_text(request.POST.get('custom_name'), 250, 'Medicine name')
            custom_generic_name = stock.parse_text(request.POST.get('custom_generic_name'), 250, 'Generic composition')
        except stock.StockInputError as e:
            return render(request, 'pharmacy/edit_stock.html', {'item': item, 'error': str(e)})
        item.reorder_level = reorder_level
        # Only custom medicines (no catalog link) can have their name/generic edited
        if not item.medicine:
            if custom_name:
                item.custom_name = custom_name
            item.custom_generic_name = custom_generic_name
        item.save()
        return redirect('pharmacy:dashboard')

    return render(request, 'pharmacy/edit_stock.html', {'item': item})


@require_permission('can_edit_inventory')
@require_POST
def delete_item_view(request, pk):
    """Remove a medicine. If it was ever sold it is archived instead, so old bills keep working."""
    from django.contrib import messages
    clinic = _get_clinic(request)
    item = get_object_or_404(PharmacyItem, pk=pk, clinic=clinic)
    stock.remove_item(item)
    messages.success(request, f'{item.display_name} removed from inventory.')
    return redirect('pharmacy:dashboard')


@require_permission('can_edit_inventory')
def merge_item_view(request, pk):
    """Merge a duplicate medicine into another one (stock, batches and sales history move over)."""
    from django.contrib import messages
    clinic = _get_clinic(request)
    item = get_object_or_404(PharmacyItem.objects.select_related('medicine'), pk=pk, clinic=clinic)
    others = list(
        PharmacyItem.objects.filter(clinic=clinic).exclude(pk=item.pk)
        .select_related('medicine').prefetch_related('batches')
        .order_by('medicine__name', 'custom_name')
    )
    key = stock.item_key(item)
    suggested = [o for o in others if stock.keys_match(stock.item_key(o), key)]
    error = None

    if request.method == 'POST':
        target_id = request.POST.get('target_id', '')
        target = next((o for o in others if str(o.pk) == target_id), None)
        if not target:
            error = 'Please choose the medicine to keep.'
        else:
            try:
                stock.merge_items(item, target)
            except stock.StockInputError as e:
                error = str(e)
            else:
                messages.success(request, f'Merged {item.display_name} into {target.display_name}.')
                return redirect('pharmacy:dashboard')

    return render(request, 'pharmacy/merge_item.html', {
        'item': item, 'suggested': suggested, 'others': others, 'error': error,
    })


@require_permission('can_edit_inventory')
@require_POST
def stock_check_api(request):
    """POST JSON [{name, batch_number}] → which scanned lines are already in stock.
    Lets the scan screen warn before the same bill is saved twice."""
    clinic = _get_clinic(request)
    try:
        rows = json.loads(request.body).get('items', [])
    except (json.JSONDecodeError, AttributeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)
    results = []
    for row in rows[:100]:
        name = str((row or {}).get('name') or '').strip()
        bn = str((row or {}).get('batch_number') or '').strip()
        item = stock.find_matching_item(clinic, custom_name=name) if name else None
        info = {'item_name': None, 'batch_quantity': None}
        if item and not item.is_archived:
            info['item_name'] = item.display_name
            batch = PharmacyBatch.objects.filter(item=item, batch_number__iexact=bn).first() if bn else None
            if batch:
                info['batch_quantity'] = batch.quantity
        results.append(info)
    return JsonResponse({'ok': True, 'items': results})


@require_permission('can_edit_inventory')
@require_POST
def flag_reorder_view(request, pk):
    clinic = _get_clinic(request)
    item = get_object_or_404(PharmacyItem, pk=pk, clinic=clinic)
    item.reorder_flagged = not item.reorder_flagged
    item.save(update_fields=['reorder_flagged', 'updated_at'])
    return redirect('pharmacy:dashboard')


@require_permission('can_view_pharmacy')
def pharmacy_search_api(request):
    """JSON search inventory for this clinic."""
    clinic = _get_clinic(request)
    q = request.GET.get('q', '').strip()
    if len(q) < 1:
        return JsonResponse({'items': []})
    qs = (
        PharmacyItem.objects
        .filter(clinic=clinic)
        .filter(
            Q(medicine__name__icontains=q) |
            Q(medicine__generic_name__icontains=q) |
            Q(custom_name__icontains=q) |
            Q(custom_generic_name__icontains=q)
        )
        .select_related('medicine')
        .prefetch_related('batches')[:20]
    )
    results = [
        {
            'id': item.pk,
            'name': item.display_name,
            'quantity': item.total_quantity,
            'in_stock': item.in_stock,
        }
        for item in qs
    ]
    return JsonResponse({'items': results})


@require_permission('can_view_pharmacy')
def catalog_search_api(request):
    """JSON search MedicineCatalog (for add stock & favorites)."""
    q = request.GET.get('q', '').strip()
    if len(q) < 2:
        return JsonResponse({'items': []})
    qs = MedicineCatalog.objects.filter(
        Q(name__icontains=q) | Q(generic_name__icontains=q)
    )[:20]
    results = [
        {
            'id': m.pk,
            'name': m.name,
            'generic_name': m.generic_name,
            'form': m.form,
            'manufacturer': m.manufacturer,
            'category': m.category,
        }
        for m in qs
    ]
    return JsonResponse({'items': results})


# ---------------------------------------------------------------------------
# Helper: calculate suggested quantity from dosage + duration strings
# ---------------------------------------------------------------------------

_UNIT_DISPENSE_KEYWORDS = re.compile(
    r'\b(syrup|ointment|cream|lotion|gel|drops|drop|suspension|solution|linctus|'
    r'emulsion|spray|inhaler|nebulization|patch|sachet|powder|dusting|liniment|oil)\b',
    re.IGNORECASE,
)


def _calc_qty(dosage, duration, drug_name='', frequency=''):
    """
    Calculate suggested quantity to dispense based on dosage schedule and duration.
    dosage:    e.g. "1-0-1" or "1-1-1"
    duration:  e.g. "5 days", "2 weeks", "1 month", "10 din"
    drug_name: e.g. "Tab Metformin 500mg" or "Betnovate Cream" or "Cough Syrup"
    frequency: e.g. "Twice daily after meals", "Once weekly"

    For unit-dispensed forms (syrup, ointment, cream, lotion, gel, drops, etc.)
    the quantity is always 1 — these come as a single bottle/tube/vial.
    """
    if drug_name and _UNIT_DISPENSE_KEYWORDS.search(drug_name):
        return 1

    parts = [p.strip() for p in dosage.split('-')]
    per_dose = sum(int(p) for p in parts if p.isdigit())
    days = 0
    dur_lower = (duration or '').lower().strip()
    m = re.search(r'(\d+)\s*(?:day|din)', dur_lower)
    if m:
        days = int(m.group(1))
    else:
        m = re.search(r'(\d+)\s*week', dur_lower)
        if m:
            days = int(m.group(1)) * 7
        else:
            m = re.search(r'(\d+)\s*month', dur_lower)
            if m:
                days = int(m.group(1)) * 30
            else:
                # Bare number with no unit — treat as days (e.g. doctor typed "15")
                m = re.fullmatch(r'\d+', dur_lower)
                if m:
                    days = int(dur_lower)

    if days == 0:
        return 1

    # Weekly frequency: quantity = doses_per_week × total_weeks
    # per_dose may be 0 if AI returned "0-0-0" for a weekly med — default to 1
    freq_lower = (frequency or '').lower()
    if 'week' in freq_lower:
        per_occurrence = per_dose if per_dose > 0 else 1
        weeks = days // 7
        return max(1, per_occurrence * weeks)

    if per_dose > 0:
        return per_dose * days
    return 1


# ---------------------------------------------------------------------------
# Dispense view
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
def dispense_view(request, visit_id):
    """GET only. Shows the dispensing screen for a visit."""
    from reception.models import Visit

    clinic = _get_clinic(request)
    visit = get_object_or_404(Visit, id=visit_id, clinic=clinic)

    # Load prescription if it exists
    existing_rx = getattr(visit, 'prescription', None)

    medicine_rows = []
    if existing_rx:
        for pm in existing_rx.medicines.all():
            suggested_qty = _calc_qty(pm.dosage, pm.duration, pm.drug_name, pm.frequency)
            # Try to match pharmacy item by name (case-insensitive)
            # Stage 1: inventory name contains prescription name (or exact match)
            drug_name_clean = pm.drug_name.strip()
            item = (
                PharmacyItem.objects
                .filter(clinic=clinic)
                .filter(
                    Q(medicine__name__iexact=drug_name_clean) |
                    Q(custom_name__iexact=drug_name_clean) |
                    Q(medicine__name__icontains=drug_name_clean) |
                    Q(custom_name__icontains=drug_name_clean)
                )
                .select_related('medicine')
                .prefetch_related('batches')
                .first()
            )
            # Stage 2: prescription name contains inventory name
            # e.g. drug_name="Tab Ultracet" while inventory is stored as "Ultracet"
            if not item:
                drug_lower = drug_name_clean.lower()
                for candidate in PharmacyItem.objects.filter(clinic=clinic).select_related('medicine').prefetch_related('batches'):
                    inv_name = (candidate.medicine.name if candidate.medicine else candidate.custom_name or '').lower()
                    if inv_name and inv_name in drug_lower:
                        item = candidate
                        break
            batch = item.use_first_batch if item else None
            # Use total_quantity across ALL batches so multi-batch dispensing shows correct stock
            total_qty = item.total_quantity if item else 0
            medicine_rows.append({
                'prescription_med_id': pm.pk,
                'drug_name': pm.drug_name,
                'dosage': pm.dosage,
                'duration': pm.duration,
                'suggested_qty': suggested_qty,
                'item_id': item.pk if item else None,
                'item_name': item.display_name if item else '',
                'batch_id': batch.pk if batch else None,
                'unit_price': str(batch.unit_price) if batch else '0',
                'stock_qty': total_qty,
                'in_stock': item.in_stock if item else False,
            })

    # Also build a list of all pharmacy items for manual addition
    all_items = (
        PharmacyItem.objects.filter(clinic=clinic)
        .select_related('medicine')
        .prefetch_related('batches')
        .order_by('medicine__name', 'custom_name')
    )

    # Check if already billed
    already_billed = hasattr(visit, 'pharmacy_bill')

    # Layer 2: warn about any matched medicines whose first batch has price=0
    zero_price_names = [
        row['drug_name'] for row in medicine_rows
        if row['item_id'] and row['unit_price'] == '0'
    ]

    return render(request, 'pharmacy/dispense.html', {
        'visit': visit,
        'patient': visit.patient,
        'clinic': clinic,
        'existing_rx': existing_rx,
        'medicine_rows': medicine_rows,
        'all_items': all_items,
        'already_billed': already_billed,
        'zero_price_names': zero_price_names,
    })


# ---------------------------------------------------------------------------
# Confirm dispense API (POST JSON)
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
def confirm_dispense_api(request, visit_id):
    """POST JSON. Creates DispensedItem records, decrements stock, creates bill."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST required'}, status=405)

    from reception.models import Visit

    clinic = _get_clinic(request)
    visit = get_object_or_404(Visit, id=visit_id, clinic=clinic)

    # Prevent double billing
    if hasattr(visit, 'pharmacy_bill'):
        return JsonResponse({'ok': False, 'error': 'This visit already has a bill.'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)

    items_data = data.get('items', [])
    discount_percent = int(data.get('discount', 0) or 0)
    discount_type = data.get('discount_type', 'pct')  # 'pct' or 'amount'
    try:
        discount_flat = decimal.Decimal(str(data.get('discount_flat', 0) or 0))
    except decimal.InvalidOperation:
        discount_flat = decimal.Decimal('0')
    payment_mode = data.get('payment_mode', 'cash')

    today = timezone.now().date()

    if not items_data:
        return JsonResponse({'ok': False, 'error': 'No items to dispense.'}, status=400)

    from django.db.models import Sum

    # Validate all items before writing anything — check stock and price.
    # Quantities are totalled per medicine, so the same medicine on two lines can't oversell.
    requested = {}
    for item_data in items_data:
        batch_id = item_data.get('batch_id')
        try:
            qty = stock.parse_quantity(item_data.get('qty', 0))
        except stock.StockInputError:
            qty = 0
        if not batch_id or qty <= 0:
            return JsonResponse({'ok': False, 'error': 'Invalid item data.'}, status=400)
        item_data['qty'] = qty
        batch = get_object_or_404(PharmacyBatch, pk=batch_id, item__clinic=clinic)
        pharmacy_item = batch.item
        requested[pharmacy_item.pk] = requested.get(pharmacy_item.pk, 0) + qty
        qty = requested[pharmacy_item.pk]
        # Only count non-expired batches — expired stock must not be dispensed
        total_available = pharmacy_item.batches.filter(
            quantity__gt=0
        ).exclude(
            expiry_date__lt=today
        ).aggregate(
            total=Sum('quantity')
        )['total'] or 0
        if total_available < qty:
            return JsonResponse({
                'ok': False,
                'error': (
                    f'Not enough stock for {pharmacy_item.display_name}. '
                    f'Available (non-expired): {total_available}'
                )
            }, status=400)
        # Layer 2: block dispense if the billing batch (first non-expired FEFO batch) has price=0
        first_fefo = (
            pharmacy_item.batches
            .filter(quantity__gt=0)
            .exclude(expiry_date__lt=today)
            .order_by('expiry_date')
            .first()
        )
        billing_price_check = first_fefo.unit_price if first_fefo else decimal.Decimal('0')
        if billing_price_check <= 0:
            return JsonResponse({
                'ok': False,
                'error': (
                    f'Cannot dispense {pharmacy_item.display_name} — MRP is ₹0. '
                    f'Please go to Pharmacy → Edit Batch and set the correct price first.'
                )
            }, status=400)

    # All validations passed — write atomically
    with transaction.atomic():
        # Lock the visit: a double-tap on "Confirm" must not bill twice
        Visit.objects.select_for_update().get(pk=visit.pk)
        if PharmacyBill.objects.filter(visit=visit).exists():
            return JsonResponse({'ok': False, 'error': 'This visit already has a bill.'}, status=400)
        subtotal = decimal.Decimal('0.00')

        for item_data in items_data:
            batch_id = item_data['batch_id']
            qty = int(item_data['qty'])
            prescription_med_id = item_data.get('prescription_med_id')
            is_substitute = bool(item_data.get('is_substitute', False))
            notes = (item_data.get('notes') or '')[:200]

            # Load the preferred (first) batch to identify the PharmacyItem
            first_batch = PharmacyBatch.objects.select_for_update().get(pk=batch_id)
            pharmacy_item = first_batch.item
            # Use the first (FEFO) batch's price for ALL splits of this medicine.
            # Overflow batches may have unit_price=0 if added without a price — using
            # their individual price would silently under-bill patients.
            billing_price = first_batch.unit_price

            # FEFO multi-batch: get all non-expired batches with stock, lock them
            fefo_batches = list(
                PharmacyBatch.objects
                .select_for_update()
                .filter(item=pharmacy_item, quantity__gt=0)
                .exclude(expiry_date__lt=today)
                .order_by('expiry_date')
            )

            remaining = qty
            for batch in fefo_batches:
                if remaining <= 0:
                    break
                use = min(batch.quantity, remaining)

                batch.quantity -= use
                batch.save(update_fields=['quantity', 'updated_at'])

                DispensedItem.objects.create(
                    visit=visit,
                    prescription_med_id=prescription_med_id or None,
                    pharmacy_item=pharmacy_item,
                    batch=batch,
                    quantity_dispensed=use,
                    unit_price=billing_price,  # always use first batch's price
                    is_substitute=is_substitute,
                    notes=notes,
                    dispensed_by=request.user.staff_profile,
                )
                subtotal += billing_price * use
                remaining -= use

            if remaining > 0:
                # Stock changed since validation — undo everything rather than under-dispense
                transaction.set_rollback(True)
                return JsonResponse({
                    'ok': False,
                    'error': f'Not enough stock for {pharmacy_item.display_name}. Please refresh and try again.',
                }, status=400)

        # Calculate final amount with optional GST
        # Support both flat ₹ discount and % discount
        if discount_type == 'amount' and discount_flat > 0:
            bill_discount_amount = min(discount_flat, subtotal).quantize(decimal.Decimal('0.01'))
            bill_discount_percent = 0
        else:
            bill_discount_amount = decimal.Decimal('0')
            bill_discount_percent = discount_percent
        computed_discount = (
            bill_discount_amount if bill_discount_amount > 0
            else (subtotal * decimal.Decimal(bill_discount_percent) / 100)
        )
        taxable_amount = subtotal - computed_discount
        gst_percent = clinic.default_gst_percent
        gst_amount = (taxable_amount * gst_percent / 100).quantize(decimal.Decimal('0.01'))
        final_amount = taxable_amount + gst_amount

        bill = PharmacyBill.objects.create(
            visit=visit,
            clinic=clinic,
            bill_number=PharmacyBill.generate_bill_number(clinic.pk),
            subtotal=subtotal,
            discount_percent=bill_discount_percent,
            discount_amount=bill_discount_amount,
            gst_percent=gst_percent,
            gst_amount=gst_amount,
            final_amount=final_amount,
            payment_mode=payment_mode,
            created_by=request.user.staff_profile,
        )

    return JsonResponse({'ok': True, 'bill_id': bill.pk})


# ---------------------------------------------------------------------------
# Bill view
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
def bill_view(request, bill_id):
    """GET. Shows a printable bill/receipt."""
    clinic = _get_clinic(request)
    bill = get_object_or_404(PharmacyBill, pk=bill_id, clinic=clinic)
    from core.whatsapp import make_share_token, whatsapp_link, display_number
    from django.urls import reverse
    share_url = request.build_absolute_uri(
        reverse('pharmacy:public_bill', args=[make_share_token('pharmacy_bill', bill.pk)])
    )
    patient = bill.visit.patient
    context = _bill_context(bill)
    context.update({
        'wa_url': whatsapp_link(patient.phone, _bill_whatsapp_text(bill, share_url)),
        'wa_number': display_number(patient.phone),
    })
    return render(request, 'pharmacy/bill.html', context)


def _bill_whatsapp_text(bill, share_url):
    clinic = bill.clinic
    lines = [
        f'Dear {bill.visit.patient.full_name},',
        '',
        f'Your medicine bill from *{clinic.name}* is ready.',
        f'Bill No: *{bill.bill_number}*',
        f'Amount: *₹{bill.final_amount:,.2f}*',
        '',
        'View / download your bill:',
        share_url,
        '',
        f'— {clinic.name}',
    ]
    return '\n'.join(lines)


def public_bill_view(request, token):
    """Patient's WhatsApp link to their medicine bill — no login, read-only."""
    from core.whatsapp import read_share_token
    from django.http import Http404
    bill_id = read_share_token('pharmacy_bill', token)
    if not bill_id or not bill_id.isdigit():
        raise Http404
    bill = get_object_or_404(PharmacyBill.objects.select_related('clinic', 'visit__patient'), pk=int(bill_id))
    context = _bill_context(bill)
    context['is_public'] = True
    response = render(request, 'pharmacy/bill.html', context)
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def _bill_context(bill):
    """Everything bill.html shows, shared by the staff page and the patient's link."""
    clinic = bill.clinic
    raw_items = bill.visit.dispensed_items.select_related(
        'pharmacy_item', 'pharmacy_item__medicine', 'batch'
    ).order_by('pk')
    # Show each medicine + batch once. Older bills can have the same batch split over
    # two rows (from duplicate batches that have since been merged).
    grouped = {}
    for di in raw_items:
        key = (di.pharmacy_item_id, di.batch_id, di.unit_price, di.is_substitute)
        if key in grouped:
            g = grouped[key]
            g.quantity_dispensed += di.quantity_dispensed
            g.quantity_returned = (g.quantity_returned or 0) + (di.quantity_returned or 0)
        else:
            grouped[key] = di
    dispensed_items = list(grouped.values())
    # Pre-calculate line amounts (avoids widthratio integer truncation in template)
    for item in dispensed_items:
        item.line_amount = item.quantity_dispensed * item.unit_price
    prescription = getattr(bill.visit, 'prescription', None)
    if bill.discount_amount > 0:
        discount_amount = bill.discount_amount.quantize(decimal.Decimal('0.01'))
    else:
        discount_amount = (bill.subtotal * bill.discount_percent / 100).quantize(decimal.Decimal('0.01'))
    # CGST + SGST split (each = gst_percent / 2)
    half_gst_percent = (bill.gst_percent / 2) if bill.gst_percent else decimal.Decimal('0')
    half_gst_amount = (bill.gst_amount / 2).quantize(decimal.Decimal('0.01')) if bill.gst_percent else decimal.Decimal('0')

    return {
        'bill': bill,
        'visit': bill.visit,
        'patient': bill.visit.patient,
        'clinic': clinic,
        'dispensed_items': dispensed_items,
        'prescription': prescription,
        'discount_amount': discount_amount,
        'half_gst_percent': half_gst_percent,
        'half_gst_amount': half_gst_amount,
    }


@require_permission('can_dispense_bill')
@require_POST
def pharmacy_settings_view(request):
    """POST. Save clinic-level pharmacy settings (default discount %)."""
    from django.contrib import messages
    clinic = _get_clinic(request)
    try:
        disc = int(request.POST.get('default_discount', 0))
        clinic.default_medicine_discount = max(0, min(100, disc))
        clinic.save(update_fields=['default_medicine_discount'])
        messages.success(request, f'Default discount set to {clinic.default_medicine_discount}%.')
    except (ValueError, TypeError):
        messages.error(request, 'Invalid discount value.')
    return redirect('pharmacy:dashboard')


# ---------------------------------------------------------------------------
# Item detail API
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
@require_GET
def item_detail_api(request):
    """GET JSON. Returns item + FEFO batch info for use in dispense manual-add."""
    clinic = _get_clinic(request)
    item_id = request.GET.get('id')
    item = get_object_or_404(PharmacyItem, pk=item_id, clinic=clinic)
    batch = item.use_first_batch
    return JsonResponse({
        'id': item.pk,
        'name': item.display_name,
        'batch_id': batch.pk if batch else None,
        'unit_price': str(batch.unit_price) if batch else '0',
        'stock_qty': batch.quantity if batch else 0,
        'in_stock': item.in_stock,
    })


# ---------------------------------------------------------------------------
# Alternatives API
# ---------------------------------------------------------------------------

@require_permission('can_view_pharmacy')
def alternatives_api(request, item_id):
    """GET JSON. Returns other PharmacyItems with the same generic that have stock."""
    clinic = _get_clinic(request)
    item = get_object_or_404(PharmacyItem, pk=item_id, clinic=clinic)

    generic = item.display_generic  # could be empty

    results = []
    if generic:
        qs = (
            PharmacyItem.objects.filter(clinic=clinic)
            .exclude(pk=item_id)
            .filter(
                Q(medicine__generic_name__iexact=generic) |
                Q(custom_generic_name__iexact=generic)
            )
            .select_related('medicine')
            .prefetch_related('batches')
        )
        for alt in qs:
            if alt.in_stock:
                fefo = alt.use_first_batch
                results.append({
                    'id': alt.pk,
                    'name': alt.display_name,
                    'generic': alt.display_generic,
                    'stock_qty': alt.total_quantity,
                    'unit_price': str(fefo.unit_price) if fefo else '0',
                    'batch_id': fefo.pk if fefo else None,
                    'expiry': fefo.expiry_date.strftime('%Y-%m') if fefo and fefo.expiry_date else None,
                })

    # Fallback: fuzzy name match if no generic results
    if not results:
        item_name = item.display_name.lower()
        # Use first significant word (skip common prefixes like Tab/Cap/Syp)
        words = [w for w in item_name.split() if w not in ('tab', 'cap', 'syp', 'inj', 'oint', 'gel', 'drop')]
        if words:
            search_term = words[0]
            qs2 = (
                PharmacyItem.objects.filter(clinic=clinic)
                .exclude(pk=item_id)
                .filter(
                    Q(medicine__name__icontains=search_term) |
                    Q(custom_name__icontains=search_term)
                )
                .select_related('medicine')
                .prefetch_related('batches')
            )
            for alt in qs2:
                if alt.in_stock:
                    fefo = alt.use_first_batch
                    results.append({
                        'id': alt.pk,
                        'name': alt.display_name,
                        'generic': alt.display_generic,
                        'stock_qty': alt.total_quantity,
                        'unit_price': str(fefo.unit_price) if fefo else '0',
                        'batch_id': fefo.pk if fefo else None,
                        'expiry': fefo.expiry_date.strftime('%Y-%m') if fefo and fefo.expiry_date else None,
                    })

    # Sort by expiry ascending (FEFO)
    results.sort(key=lambda x: x['expiry'] or '9999-99')

    return JsonResponse({'alternatives': results})


# ---------------------------------------------------------------------------
# Add stock via bill scan
# ---------------------------------------------------------------------------

@require_permission('can_edit_inventory')
def add_stock_scan_view(request):
    """GET only — renders the scan upload page. Actual scanning is done by prescription scan_bill_api."""
    return render(request, 'pharmacy/add_stock_scan.html')


# ---------------------------------------------------------------------------
# Walk-in dispense
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
def walk_in_view(request):
    """Direct walk-in dispense — search/register patient then go straight to dispense."""
    from reception.models import Patient, Visit
    from django.utils import timezone as tz

    clinic = _get_clinic(request)

    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'select':
            patient_id = request.POST.get('patient_id', '')
            patient = get_object_or_404(Patient, pk=patient_id, clinic=clinic)
        elif action == 'register':
            full_name = request.POST.get('full_name', '').strip()
            phone = request.POST.get('phone', '').strip()
            if not full_name or not phone:
                from django.contrib import messages as _messages
                _messages.error(request, 'Name and phone are required.')
                return render(request, 'pharmacy/walk_in.html', {'clinic': clinic})
            try:
                age_val = int(request.POST.get('age') or 0) or None
            except (ValueError, TypeError):
                age_val = None
            patient, _ = Patient.objects.get_or_create(
                phone=phone, clinic=clinic,
                defaults={
                    'full_name': full_name,
                    'age': age_val,
                    'gender': request.POST.get('gender', 'M'),
                }
            )
        else:
            return redirect('pharmacy:walk_in')

        # Find today's visit or create one
        today = tz.localdate()
        visit = Visit.objects.filter(patient=patient, clinic=clinic, visit_date=today).first()
        if not visit:
            last = Visit.objects.filter(clinic=clinic, visit_date=today).order_by('-token_number').first()
            token = (last.token_number + 1) if last else 1
            visit = Visit.objects.create(
                patient=patient, clinic=clinic,
                visit_date=today, token_number=token,
                status='done',
            )
        return redirect('pharmacy:dispense', visit_id=visit.id)

    return render(request, 'pharmacy/walk_in.html', {'clinic': clinic})


# ---------------------------------------------------------------------------
# Edit / Re-dispense bill
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
def medicine_return_view(request, bill_id=None):
    """Show return form. GET with bill_id pre-loads the bill."""
    clinic = _get_clinic(request)
    bill = None
    dispensed_items = []
    error = None

    if request.method == 'POST' and not bill_id:
        # Step 1: lookup bill by number
        bill_number = request.POST.get('bill_number', '').strip()
        try:
            bill = PharmacyBill.objects.get(bill_number=bill_number, clinic=clinic)
            return redirect('pharmacy:return_bill', bill_id=bill.pk)
        except PharmacyBill.DoesNotExist:
            error = f'Bill number "{bill_number}" not found.'

    if bill_id:
        bill = get_object_or_404(PharmacyBill, pk=bill_id, clinic=clinic)
        dispensed_items = bill.visit.dispensed_items.select_related(
            'pharmacy_item', 'batch'
        ).all()
        # annotate with line_amount
        dispensed_items = list(dispensed_items)
        for item in dispensed_items:
            item.line_amount = item.quantity_dispensed * item.unit_price

    return render(request, 'pharmacy/return.html', {
        'clinic': clinic,
        'bill': bill,
        'dispensed_items': dispensed_items,
        'error': error,
    })


@require_permission('can_dispense_bill')
@require_POST
def process_return_view(request, bill_id):
    """Process the medicine return: restore inventory, record return."""
    import json as _json
    clinic = _get_clinic(request)
    bill = get_object_or_404(PharmacyBill, pk=bill_id, clinic=clinic)

    try:
        data = _json.loads(request.body)
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Invalid request.'}, status=400)

    returns = data.get('returns', [])  # [{dispensed_item_id, return_qty}, ...]
    if not returns:
        return JsonResponse({'ok': False, 'error': 'No items to return.'}, status=400)

    with transaction.atomic():
        total_returned = decimal.Decimal('0.00')
        processed = 0
        for r in returns:
            di_id = r.get('dispensed_item_id')
            return_qty = int(r.get('return_qty', 0) or 0)
            if return_qty <= 0:
                continue
            di = get_object_or_404(DispensedItem, pk=di_id, visit=bill.visit)
            if return_qty > di.quantity_dispensed:
                return JsonResponse({
                    'ok': False,
                    'error': f'Cannot return more than dispensed for {di.pharmacy_item.display_name}.'
                }, status=400)
            # Restore inventory (brings an archived batch back if needed)
            stock.restore_returned_stock(di.batch_id, return_qty)
            # Record the return on the dispensed item
            di.quantity_returned = (di.quantity_returned or 0) + return_qty
            di.save(update_fields=['quantity_returned'])
            total_returned += di.unit_price * return_qty
            processed += 1

    if processed == 0:
        return JsonResponse({'ok': False, 'error': 'No items to return.'}, status=400)

    return JsonResponse({
        'ok': True,
        'total_returned': str(total_returned),
        'redirect': f'/pharmacy/bill/{bill.pk}/',
    })


@require_permission('can_dispense_bill')
@require_POST
def edit_bill_view(request, bill_id):
    """POST. Reverse a bill — restore stock and delete bill so dispense can redo."""
    clinic = _get_clinic(request)
    bill = get_object_or_404(PharmacyBill, pk=bill_id, clinic=clinic)
    visit = bill.visit
    with transaction.atomic():
        for di in visit.dispensed_items.all():
            stock.restore_returned_stock(di.batch_id, di.quantity_dispensed)
        visit.dispensed_items.all().delete()
        bill.delete()
    from django.contrib import messages as _messages
    _messages.success(request, 'Bill reversed. Please re-dispense.')
    return redirect('pharmacy:dispense', visit_id=visit.id)


# ---------------------------------------------------------------------------
# Bill history
# ---------------------------------------------------------------------------

@require_permission('can_dispense_bill')
def bill_list_view(request):
    """List all bills for the clinic with date/search filtering."""
    clinic = _get_clinic(request)
    from django.utils import timezone as tz
    from django.db.models import Sum, Count
    import datetime

    range_param = request.GET.get('range', '30')
    try:
        days = int(range_param)
        if days not in (1, 7, 30, 90, 365):
            days = 30
    except ValueError:
        days = 30
    today = tz.localdate()   # India date, not UTC (bills after midnight IST belong to today)
    since = today - datetime.timedelta(days=days - 1)

    bills_qs = (
        PharmacyBill.objects
        .filter(clinic=clinic, created_at__date__gte=since)
        .select_related('visit__patient', 'created_by')
        .order_by('-created_at')
    )

    # Optional search by patient name or bill number
    search = request.GET.get('q', '').strip()
    if search:
        bills_qs = bills_qs.filter(
            visit__patient__full_name__icontains=search
        ) | PharmacyBill.objects.filter(
            clinic=clinic, created_at__date__gte=since,
            bill_number__icontains=search
        ).select_related('visit__patient', 'created_by').order_by('-created_at')

    total_revenue = bills_qs.aggregate(t=Sum('final_amount'))['t'] or 0

    return render(request, 'pharmacy/bill_list.html', {
        'clinic': clinic,
        'bills': bills_qs,
        'days': days,
        'since': since,
        'today': today,
        'search': search,
        'range_choices': [(1, 'Today'), (7, '7 Days'), (30, '30 Days'), (90, '3 Months'), (365, '1 Year')],
        'total_revenue': total_revenue,
        'total_bills': bills_qs.count(),
    })


# ---------------------------------------------------------------------------
# Inventory analytics
# ---------------------------------------------------------------------------

@require_permission('can_view_analytics')
def pharmacy_analytics_view(request):
    """Pharmacy analytics: dispensing history, top medicines, returns, revenue."""
    clinic = _get_clinic(request)
    from django.utils import timezone as tz
    from django.db.models import Sum, Count, F, ExpressionWrapper, DecimalField
    from django.db.models.functions import TruncDate
    import datetime
    import json as _json

    range_param = request.GET.get('range', '30')
    try:
        days = int(range_param)
        if days not in (7, 30, 90, 365):
            days = 30
    except ValueError:
        days = 30
    today = tz.now().date()
    since = today - datetime.timedelta(days=days - 1)

    # Revenue by day for chart
    daily_revenue = (
        PharmacyBill.objects
        .filter(clinic=clinic, created_at__date__gte=since)
        .annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(total=Sum('final_amount'), bill_count=Count('id'))
        .order_by('day')
    )
    daily_map = {r['day']: {'total': float(r['total'] or 0), 'count': r['bill_count']}
                 for r in daily_revenue}
    chart_labels = []
    chart_revenue = []
    chart_bills = []
    for i in range(days):
        d = since + datetime.timedelta(days=i)
        chart_labels.append(d.strftime('%d %b'))
        chart_revenue.append(daily_map.get(d, {}).get('total', 0))
        chart_bills.append(daily_map.get(d, {}).get('count', 0))

    # Top dispensed medicines by quantity
    top_medicines_qs = (
        DispensedItem.objects
        .filter(visit__clinic=clinic, dispensed_at__date__gte=since)
        .values('pharmacy_item__medicine__name', 'pharmacy_item__custom_name')
        .annotate(
            total_qty=Sum('quantity_dispensed'),
            total_rev=Sum(ExpressionWrapper(
                F('quantity_dispensed') * F('unit_price'),
                output_field=DecimalField()
            ))
        )
        .order_by('-total_qty')[:15]
    )
    top_meds_list = []
    for row in top_medicines_qs:
        name = row['pharmacy_item__medicine__name'] or row['pharmacy_item__custom_name'] or 'Unknown'
        top_meds_list.append({
            'name': name,
            'qty': row['total_qty'],
            'rev': float(row['total_rev'] or 0),
        })

    # Recent returns
    returns_qs = (
        DispensedItem.objects
        .filter(visit__clinic=clinic, dispensed_at__date__gte=since, quantity_returned__gt=0)
        .select_related('pharmacy_item__medicine', 'visit__patient')
        .order_by('-dispensed_at')[:50]
    )

    # Summary totals
    total_revenue = PharmacyBill.objects.filter(
        clinic=clinic, created_at__date__gte=since
    ).aggregate(t=Sum('final_amount'))['t'] or 0

    total_bills = PharmacyBill.objects.filter(
        clinic=clinic, created_at__date__gte=since
    ).count()

    total_items_dispensed = DispensedItem.objects.filter(
        visit__clinic=clinic, dispensed_at__date__gte=since
    ).aggregate(t=Sum('quantity_dispensed'))['t'] or 0

    total_returned = DispensedItem.objects.filter(
        visit__clinic=clinic, dispensed_at__date__gte=since
    ).aggregate(t=Sum('quantity_returned'))['t'] or 0

    return render(request, 'pharmacy/analytics.html', {
        'clinic': clinic,
        'days': days,
        'since': since,
        'today': today,
        'range_choices': [(7, '7 Days'), (30, '30 Days'), (90, '3 Months'), (365, '1 Year')],
        'chart_labels': _json.dumps(chart_labels),
        'chart_revenue': _json.dumps(chart_revenue),
        'chart_bills': _json.dumps(chart_bills),
        'top_meds_list': top_meds_list,
        'returns_qs': returns_qs,
        'total_revenue': total_revenue,
        'total_bills': total_bills,
        'total_items_dispensed': total_items_dispensed,
        'total_returned': total_returned,
    })


# ---------------------------------------------------------------------------
# Pharmacy Ledger — 30-day combined timeline of purchases, sales, returns
# ---------------------------------------------------------------------------

@require_permission('can_view_analytics')
def ledger_view(request):
    """30-day combined ledger: purchases (stock in), sales (bills), returns. Doctor/admin only."""
    import json as _json
    import datetime as dt
    from django.utils import timezone as tz
    from django.db.models import Sum

    clinic = _get_clinic(request)
    today = tz.localdate()
    since = today - dt.timedelta(days=29)  # 30 days incl. today

    # ── Purchases (stock received) — one row per stock entry, on the day it came in ──
    from .models import StockReceipt
    receipts = list(
        StockReceipt.objects
        .filter(batch__item__clinic=clinic, received_date__gte=since)
        .select_related('batch__item__medicine')
        .order_by('-received_date', '-pk')
    )
    purchase_total = sum(r.cost for r in receipts)

    # ── Sales (pharmacy bills) ──────────────────────────────────────────────
    bills = (
        PharmacyBill.objects
        .filter(clinic=clinic, created_at__date__gte=since)
        .select_related('visit__patient')
        .order_by('-created_at')
    )
    sales_total = bills.aggregate(t=Sum('final_amount'))['t'] or 0

    # ── Returns ────────────────────────────────────────────────────────────
    returns = (
        DispensedItem.objects
        .filter(visit__clinic=clinic, quantity_returned__gt=0, dispensed_at__date__gte=since)
        .select_related('pharmacy_item', 'visit__patient')
        .order_by('-dispensed_at')
    )
    returns_total = sum(r.quantity_returned * r.unit_price for r in returns)

    # ── Expiry losses (expired batches with remaining stock) ───────────────
    expired_batches = (
        PharmacyBatch.objects
        .filter(item__clinic=clinic, expiry_date__lt=today, quantity__gt=0)
        .select_related('item')
        .order_by('expiry_date')
    )
    def _expiry_loss_value(b):
        if b.purchase_price > 0:
            return b.purchase_price * (1 + b.purchase_gst_percent / decimal.Decimal('100')) * b.quantity
        return b.unit_price * b.quantity
    expiry_losses_total = sum(_expiry_loss_value(b) for b in expired_batches)

    # ── Build combined timeline entries ────────────────────────────────────
    entries = []
    for r in receipts:
        cost = r.cost
        b = r.batch
        entries.append({
            'date': r.received_date,
            'type': 'purchase',
            'label': b.item.display_name,
            'detail': f'Batch {b.batch_number}' if b.batch_number else 'No batch no.',
            'qty': r.quantity,
            'unit_price': r.purchase_price if r.purchase_price > 0 else r.unit_price,
            'purchase_price': r.purchase_price,
            'purchase_gst': r.purchase_gst_percent,
            'mrp': r.unit_price,
            'amount': cost,
            'in': cost,
            'out': None,
        })
    for bill in bills:
        entries.append({
            'date': tz.localtime(bill.created_at).date(),
            'type': 'sale',
            'label': bill.visit.patient.full_name,
            'detail': bill.bill_number,
            'qty': None,
            'unit_price': None,
            'amount': bill.final_amount,
            'in': None,
            'out': bill.final_amount,
        })
    for ret in returns:
        val = ret.quantity_returned * ret.unit_price
        entries.append({
            'date': tz.localtime(ret.dispensed_at).date(),
            'type': 'return',
            'label': ret.pharmacy_item.display_name,
            'detail': f'Return — {ret.visit.patient.full_name}',
            'qty': ret.quantity_returned,
            'unit_price': ret.unit_price,
            'amount': val,
            'in': None,
            'out': None,
            'return_amount': val,
        })

    # Sort descending by date
    entries.sort(key=lambda e: e['date'], reverse=True)

    # ── Daily summary for sparkline chart ──────────────────────────────────
    from collections import defaultdict
    daily_sales = defaultdict(float)
    daily_purchases = defaultdict(float)
    for bill in bills:
        daily_sales[str(tz.localtime(bill.created_at).date())] += float(bill.final_amount)
    for r in receipts:
        daily_purchases[str(r.received_date)] += float(r.cost)

    chart_labels = []
    chart_sales_data = []
    chart_purchase_data = []
    for i in range(29, -1, -1):
        d = str(today - dt.timedelta(days=i))
        chart_labels.append(d[5:])  # MM-DD
        chart_sales_data.append(round(daily_sales.get(d, 0), 2))
        chart_purchase_data.append(round(daily_purchases.get(d, 0), 2))

    profit = float(sales_total) - float(purchase_total) - float(returns_total)

    return render(request, 'pharmacy/ledger.html', {
        'clinic': clinic,
        'today': today,
        'since': since,
        'entries': entries,
        'purchase_total': purchase_total,
        'sales_total': sales_total,
        'returns_total': returns_total,
        'expiry_losses_total': expiry_losses_total,
        'expired_batches': expired_batches,
        'profit': profit,
        'chart_labels': _json.dumps(chart_labels),
        'chart_sales': _json.dumps(chart_sales_data),
        'chart_purchases': _json.dumps(chart_purchase_data),
    })


@require_permission('can_edit_inventory')
def import_medicines_view(request):
    """
    Let a user who belongs to multiple clinics copy the medicine list
    (PharmacyItem records, WITHOUT batches) from one of their other clinics
    into their currently-active clinic.
    """
    from django.contrib import messages

    current_clinic = _get_clinic(request)
    all_memberships = request.user.all_clinic_memberships
    other_memberships = [m for m in all_memberships if m.clinic_id != current_clinic.id]

    if not other_memberships:
        messages.error(request, "You only have access to one clinic — nothing to import from.")
        return redirect('pharmacy:dashboard')

    # ── What already exists in the current clinic (for duplicate detection) ──
    existing_items = (
        PharmacyItem.objects.filter(clinic=current_clinic).select_related('medicine')
    )
    existing_catalog_ids = {
        item.medicine_id for item in existing_items if item.medicine_id
    }
    existing_custom_names = {
        item.custom_name.strip().lower()
        for item in existing_items
        if not item.medicine_id and item.custom_name
    }

    # ── Resolve source clinic from GET param (preview) or POST param (import) ──
    source_id = None
    if request.method == 'POST':
        source_id = request.POST.get('source')
    else:
        source_id = request.GET.get('source')

    source_clinic = None
    source_items = []   # list of dicts: {item, already_exists}

    if source_id:
        # Security: source must be one of the user's own clinics
        source_membership = next(
            (m for m in other_memberships if str(m.clinic_id) == str(source_id)),
            None,
        )
        if source_membership:
            source_clinic = source_membership.clinic
            qs = (
                PharmacyItem.objects.filter(clinic=source_clinic)
                .select_related('medicine')
                .order_by('medicine__name', 'custom_name')
            )
            for item in qs:
                if item.medicine_id:
                    already_exists = item.medicine_id in existing_catalog_ids
                else:
                    already_exists = item.custom_name.strip().lower() in existing_custom_names
                source_items.append({'item': item, 'already_exists': already_exists})

    # ── POST: perform the actual import ──
    if request.method == 'POST' and not source_clinic:
        # Invalid or unowned source — silently ignore
        return redirect('pharmacy:dashboard')

    if request.method == 'POST' and source_clinic:
        selected_ids = set(request.POST.getlist('items'))
        imported_count = 0
        skipped_count = 0

        with transaction.atomic():
            # Re-fetch from DB, scoped to source_clinic — never trust user-submitted IDs blindly
            items_to_process = (
                PharmacyItem.objects.filter(pk__in=selected_ids, clinic=source_clinic)
                .select_related('medicine')
            )
            for item in items_to_process:
                if item.medicine_id:
                    already_exists = item.medicine_id in existing_catalog_ids
                else:
                    already_exists = item.custom_name.strip().lower() in existing_custom_names

                if already_exists:
                    skipped_count += 1
                    continue

                PharmacyItem.objects.create(
                    clinic=current_clinic,
                    medicine=item.medicine,
                    custom_name=item.custom_name,
                    custom_generic_name=item.custom_generic_name,
                    reorder_level=item.reorder_level,
                )
                imported_count += 1

        if imported_count:
            msg = f"Imported {imported_count} medicine(s) from {source_clinic.name}."
            if skipped_count:
                msg += f" {skipped_count} already existed and were skipped."
            messages.success(request, msg)
        else:
            messages.warning(request, "No new medicines imported — all selected items already exist in this clinic.")

        return redirect('pharmacy:dashboard')

    # ── GET: render preview page ──
    new_count = sum(1 for s in source_items if not s['already_exists'])
    return render(request, 'pharmacy/import_medicines.html', {
        'clinic': current_clinic,
        'other_memberships': other_memberships,
        'source_clinic': source_clinic,
        'source_items': source_items,
        'source_id': source_id or '',
        'new_count': new_count,
    })


# ---------------------------------------------------------------------------
# Inventory Analytics — doctor/admin only cost analysis + P&L statement
# ---------------------------------------------------------------------------

@require_permission('can_view_analytics')
def inventory_analytics_view(request):
    """Doctor/admin only. Per-item cost breakdown and P&L statement."""
    import datetime as dt
    from django.db.models import Sum

    clinic = _get_clinic(request)
    today = timezone.localdate()

    # Period picker for the P&L section
    range_param = request.GET.get('range', '30')
    try:
        days = int(range_param)
        if days not in (30, 90, 365):
            days = 30
    except ValueError:
        days = 30
    since = today - dt.timedelta(days=days - 1)

    # ── Section 1: Inventory Valuation (current snapshot) ──────────────────
    items = (
        PharmacyItem.objects
        .filter(clinic=clinic)
        .select_related('medicine')
        .prefetch_related('batches')
        .order_by('medicine__name', 'custom_name')
    )

    def _item_cost(batches):
        total = decimal.Decimal('0')
        for b in batches:
            if b.purchase_price > 0:
                total += b.purchase_price * (1 + b.purchase_gst_percent / decimal.Decimal('100')) * b.quantity
            else:
                total += b.unit_price * b.quantity
        return total

    inv_rows = []
    total_stock_units = 0
    total_mrp_value = decimal.Decimal('0')
    total_cost_value = decimal.Decimal('0')

    for item in items:
        batches = list(item.batches.all())
        item_qty = sum(b.quantity for b in batches)
        if item_qty == 0:
            continue
        item_mrp = sum(b.unit_price * b.quantity for b in batches)
        item_cost = _item_cost(batches)
        avg_unit_mrp = item_mrp / item_qty
        avg_unit_cost = item_cost / item_qty
        margin_pct = (
            (avg_unit_mrp - avg_unit_cost) / avg_unit_mrp * 100
            if avg_unit_mrp > 0 else decimal.Decimal('0')
        )
        inv_rows.append({
            'item': item,
            'qty': item_qty,
            'avg_unit_mrp': avg_unit_mrp,
            'avg_unit_cost': avg_unit_cost,
            'total_mrp': item_mrp,
            'total_cost': item_cost,
            'margin_pct': margin_pct,
        })
        total_stock_units += item_qty
        total_mrp_value += item_mrp
        total_cost_value += item_cost

    # Sort by total cost value descending (most capital-intensive items first)
    inv_rows.sort(key=lambda r: r['total_cost'], reverse=True)

    overall_margin = (
        (total_mrp_value - total_cost_value) / total_mrp_value * 100
        if total_mrp_value > 0 else decimal.Decimal('0')
    )

    # ── Section 2: P&L Statement (period) ──────────────────────────────────
    from .models import StockReceipt
    purchase_total = sum(
        (r.cost for r in StockReceipt.objects.filter(batch__item__clinic=clinic, received_date__gte=since)),
        decimal.Decimal('0'),
    )

    sales_total = (
        PharmacyBill.objects
        .filter(clinic=clinic, created_at__date__gte=since)
        .aggregate(t=Sum('final_amount'))['t'] or decimal.Decimal('0')
    )

    returns_total = sum(
        r.quantity_returned * r.unit_price
        for r in DispensedItem.objects.filter(
            visit__clinic=clinic, quantity_returned__gt=0,
            dispensed_at__date__gte=since,
        )
    )

    # Expiry losses — all expired batches with remaining stock (all-time write-off exposure)
    expiry_loss_total = sum(
        (b.purchase_price * (1 + b.purchase_gst_percent / decimal.Decimal('100')) * b.quantity)
        if b.purchase_price > 0 else (b.unit_price * b.quantity)
        for b in PharmacyBatch.objects.filter(
            item__clinic=clinic, expiry_date__lt=today, quantity__gt=0
        )
    )

    net = decimal.Decimal(str(sales_total)) - purchase_total - decimal.Decimal(str(returns_total))

    return render(request, 'pharmacy/inventory_analytics.html', {
        'clinic': clinic,
        'today': today,
        'since': since,
        'days': days,
        'range_choices': [(30, '30 Days'), (90, '3 Months'), (365, '1 Year')],
        'inv_rows': inv_rows,
        'total_stock_units': total_stock_units,
        'total_mrp_value': total_mrp_value,
        'total_cost_value': total_cost_value,
        'overall_margin': overall_margin,
        'purchase_total': purchase_total,
        'sales_total': sales_total,
        'returns_total': returns_total,
        'expiry_loss_total': expiry_loss_total,
        'net': net,
    })


# ---------------------------------------------------------------------------
# Inventory Report — printable stock list with PDF export
# ---------------------------------------------------------------------------

@require_permission('can_view_pharmacy')
def inventory_report_view(request):
    """Printable inventory snapshot — all items with batch details, MRP, and purchase cost."""
    import datetime as dt
    from django.utils import timezone as tz

    clinic = _get_clinic(request)
    today = tz.localdate()

    items = (
        PharmacyItem.objects
        .filter(clinic=clinic)
        .select_related('medicine')
        .prefetch_related('batches')
        .order_by('medicine__name', 'custom_name')
    )

    # Build rich item list with totals and per-batch detail
    report_items = []
    total_mrp_value = decimal.Decimal('0')
    total_cost_value = decimal.Decimal('0')
    total_units = 0

    for item in items:
        batches = list(item.batches.order_by('expiry_date'))
        item_qty = sum(b.quantity for b in batches)
        item_mrp = sum(b.unit_price * b.quantity for b in batches)
        item_cost = sum(
            (b.purchase_price * (1 + b.purchase_gst_percent / decimal.Decimal('100')) * b.quantity)
            if b.purchase_price > 0
            else (b.unit_price * b.quantity)
            for b in batches
        )
        total_mrp_value += item_mrp
        total_cost_value += item_cost
        total_units += item_qty

        batch_details = []
        for b in batches:
            cost_per_unit = (
                b.purchase_price * (1 + b.purchase_gst_percent / decimal.Decimal('100'))
                if b.purchase_price > 0 else decimal.Decimal('0')
            )
            days_to_expiry = (b.expiry_date - today).days if b.expiry_date else None
            batch_details.append({
                'batch': b,
                'cost_per_unit': cost_per_unit,
                'days_to_expiry': days_to_expiry,
                'is_expired': b.expiry_date and b.expiry_date < today,
                'is_near_expiry': days_to_expiry is not None and 0 <= days_to_expiry <= 90,
            })

        report_items.append({
            'item': item,
            'batches': batch_details,
            'total_qty': item_qty,
            'total_mrp_value': item_mrp,
            'total_cost_value': item_cost,
        })

    # Cost/P&L data is sensitive — only show to users with analytics access (doctor/admin)
    show_cost = getattr(request.user.staff_profile, 'can_view_analytics', False)

    return render(request, 'pharmacy/inventory_report.html', {
        'clinic': clinic,
        'today': today,
        'report_items': report_items,
        'total_mrp_value': total_mrp_value,
        'total_cost_value': total_cost_value,
        'total_units': total_units,
        'total_items': len(report_items),
        'show_cost': show_cost,
    })
