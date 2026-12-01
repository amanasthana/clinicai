import json
from collections import Counter
from datetime import timedelta

import anthropic

from django.conf import settings
from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.http import StreamingHttpResponse
from django.core.exceptions import ValidationError
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.permissions import require_permission
from .models import Patient, Visit, next_token_for_clinic
from .forms import PatientForm, VitalsForm, QuickVisitForm, PatientEditForm


@require_permission('can_register_patients')
def dashboard_view(request):
    """
    Main reception dashboard.
    Shows today's queue + patient phone search bar.
    This is the primary screen for receptionists.
    """
    # Platform superusers have no clinic; '/' is the post-login landing page,
    # so send them to the admin panel instead of crashing on staff_profile.
    if not hasattr(request.user, 'staff_profile'):
        return redirect('accounts:admin_panel')
    clinic = request.user.staff_profile.clinic
    today = timezone.localdate()

    queue = (
        Visit.objects.filter(clinic=clinic, visit_date=today)
        .select_related('patient')
        .order_by('token_number')
    )

    # Today's stats — exclude no_show/cancelled from meaningful counts
    waiting = queue.filter(status='waiting').count()
    in_consult = queue.filter(status='in_consultation').count()
    done = queue.filter(status='done').count()
    total_today = waiting + in_consult + done  # actual patients seen/being seen

    # Weekly stats (last 7 days including today) — exclude no_show/cancelled
    week_ago = today - timedelta(days=6)
    week_visits = (
        Visit.objects
        .filter(clinic=clinic, visit_date__gte=week_ago)
        .exclude(status__in=['no_show', 'cancelled'])
        .count()
    )
    total_patients = Patient.objects.filter(clinic=clinic).count()
    new_patients_week = Patient.objects.filter(
        clinic=clinic, created_at__date__gte=week_ago
    ).count()

    staff = request.user.staff_profile
    return render(request, 'reception/dashboard.html', {
        # First-login guided tour for the clinic's doctor/admin (replayable via "Take the tour")
        'show_tour': not staff.tour_completed and staff.role in ('admin', 'doctor'),
        'tour_name': staff.display_name,
        'clinic': clinic,
        'queue': queue,
        'today': today,
        'stats': {
            'total': total_today,
            'waiting': waiting,
            'in_consult': in_consult,
            'done': done,
        },
        'week_stats': {
            'visits': week_visits,
            'total_patients': total_patients,
            'new_patients': new_patients_week,
        },
    })


@require_permission('can_register_patients')
def new_patient_view(request):
    """
    Register a new patient and add them to today's queue.
    Pre-fills phone number from query param if coming from search.
    """
    clinic = request.user.staff_profile.clinic
    initial_phone = request.GET.get('phone', '')
    form = PatientForm(request.POST or None, initial={'phone': initial_phone})

    if request.method == 'POST' and form.is_valid():
        patient = form.save(commit=False)
        patient.clinic = clinic

        # Check if patient already exists (same phone)
        existing = Patient.objects.filter(clinic=clinic, phone=patient.phone).first()
        if existing:
            messages.warning(
                request,
                f'{existing.full_name} is already registered with this phone number. '
                f'Adding to today\'s queue.'
            )
            patient = existing
        else:
            patient.save()

        # Create a visit (token)
        chief_complaint = form.cleaned_data.get('chief_complaint', '')
        token = next_token_for_clinic(clinic.id)
        visit = Visit.objects.create(
            patient=patient,
            clinic=clinic,
            token_number=token,
            chief_complaint=chief_complaint,
        )
        messages.success(
            request,
            f'Token #{token} assigned to {patient.full_name}.'
        )
        return redirect('reception:dashboard')

    return render(request, 'reception/new_patient.html', {'form': form, 'clinic': clinic})


@require_permission('can_register_patients')
def patient_detail_view(request, pk):
    """Patient detail + visit history."""
    clinic = request.user.staff_profile.clinic
    patient = get_object_or_404(Patient, id=pk, clinic=clinic)
    visits = patient.visits.order_by('-visit_date', '-created_at')

    quick_form = QuickVisitForm(request.POST or None)
    if request.method == 'POST' and quick_form.is_valid():
        token = next_token_for_clinic(clinic.id)
        Visit.objects.create(
            patient=patient,
            clinic=clinic,
            token_number=token,
            chief_complaint=quick_form.cleaned_data.get('chief_complaint', ''),
        )
        messages.success(request, f'Token #{token} assigned. Patient added to today\'s queue.')
        return redirect('reception:dashboard')

    return render(request, 'reception/patient_detail.html', {
        'patient': patient,
        'visits': visits,
        'quick_form': quick_form,
        'clinic': clinic,
    })


@require_permission('can_register_patients')
def patient_edit_view(request, pk):
    """Edit patient demographics (name, age, gender, allergies, etc.)."""
    clinic = request.user.staff_profile.clinic
    patient = get_object_or_404(Patient, id=pk, clinic=clinic)
    form = PatientEditForm(request.POST or None, instance=patient)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Patient profile updated.')
        return redirect('reception:patient_detail', pk=pk)

    return render(request, 'reception/patient_edit.html', {
        'form': form,
        'patient': patient,
        'clinic': clinic,
    })


@require_permission('can_manage_staff')
def patient_delete_view(request, pk):
    """Delete a patient record. Only doctors/admins can do this."""
    clinic = request.user.staff_profile.clinic
    patient = get_object_or_404(Patient, id=pk, clinic=clinic)

    visit_count = patient.visits.count()

    if request.method == 'POST':
        confirm = request.POST.get('confirm', '')
        if confirm == 'DELETE':
            patient_name = patient.full_name
            patient.delete()
            messages.success(request, f'Patient "{patient_name}" and all their records have been deleted.')
            return redirect('reception:dashboard')
        else:
            messages.error(request, 'Type DELETE to confirm.')

    return render(request, 'reception/patient_delete.html', {
        'patient': patient,
        'visit_count': visit_count,
        'clinic': clinic,
    })


@require_permission('can_register_patients')
@login_required
def collect_fee_view(request, pk):
    """
    GET : Show fee collection form (pre-filled with clinic default).
    POST: Save fee + generate receipt number → redirect to OPD receipt.
    Accessible by both receptionists and doctors.
    """
    visit = get_object_or_404(Visit, id=pk, clinic=request.user.staff_profile.clinic)
    clinic = visit.clinic

    if request.method == 'POST':
        fee_str   = request.POST.get('consultation_fee', '').strip()
        mode      = request.POST.get('payment_mode', 'cash')
        try:
            fee = float(fee_str)
            if fee < 0:
                raise ValueError
        except ValueError:
            from django.http import HttpResponseBadRequest
            return HttpResponseBadRequest('Invalid fee amount')

        # Generate receipt only if not already generated
        if not visit.fee_receipt_number:
            visit.fee_receipt_number = Visit.generate_receipt_number()

        visit.consultation_fee = fee
        visit.payment_mode     = mode
        visit.fee_paid_at      = timezone.now()
        visit.save(update_fields=['consultation_fee', 'payment_mode', 'fee_paid_at', 'fee_receipt_number'])
        return redirect('reception:opd_receipt', pk=visit.id)

    default_fee = clinic.default_opd_fee or ''
    # If fee already collected, pre-fill with existing values
    if visit.consultation_fee is not None:
        default_fee = visit.consultation_fee

    return render(request, 'reception/collect_fee.html', {
        'visit':       visit,
        'patient':     visit.patient,
        'clinic':      clinic,
        'default_fee': default_fee,
        'already_paid': visit.fee_paid_at is not None,
    })


@login_required
def opd_receipt_view(request, pk):
    """Printable OPD consultation fee receipt."""
    visit = get_object_or_404(Visit, id=pk, clinic=request.user.staff_profile.clinic)
    if not visit.fee_receipt_number:
        return redirect('reception:collect_fee', pk=pk)

    doctor = None
    try:
        rx = visit.prescription
        doctor = rx.doctor
    except Exception:
        pass
    # Fallback: find any doctor staff at this clinic
    if not doctor:
        from accounts.models import StaffMember
        doctor = StaffMember.objects.filter(clinic=visit.clinic, role='doctor').first()

    from core.whatsapp import make_share_token, whatsapp_link, display_number
    share_url = request.build_absolute_uri(
        reverse('reception:public_opd_receipt', args=[make_share_token('opd_receipt', visit.pk)])
    )
    return render(request, 'reception/opd_receipt.html', {
        'visit':   visit,
        'patient': visit.patient,
        'clinic':  visit.clinic,
        'doctor':  doctor,
        'wa_url':  whatsapp_link(visit.patient.phone, _opd_receipt_whatsapp_text(visit, share_url)),
        'wa_number': display_number(visit.patient.phone),
    })


def _opd_receipt_whatsapp_text(visit, share_url):
    clinic = visit.clinic
    paid_on = (visit.fee_paid_at or visit.created_at)
    paid_on = timezone.localtime(paid_on).strftime('%d %b %Y') if paid_on else ''
    if visit.payment_mode == 'waived':
        amount_line = 'Consultation fee: *Waived*'
    else:
        fee = visit.consultation_fee or 0
        mode = visit.get_payment_mode_display() if visit.payment_mode else ''
        amount_line = f'Amount paid: *₹{fee:,.0f}*' + (f' ({mode})' if mode else '')
    lines = [
        f'Dear {visit.patient.full_name},',
        '',
        f'Thank you for visiting *{clinic.name}*.',
        f'OPD fee receipt: *{visit.fee_receipt_number}*',
        amount_line + (f' on {paid_on}' if paid_on else ''),
        '',
        'View / download your receipt:',
        share_url,
        '',
        f'— {clinic.name}',
    ]
    return '\n'.join(lines)


def public_opd_receipt_view(request, token):
    """Patient's WhatsApp link to their OPD fee receipt — no login, read-only."""
    from core.whatsapp import read_share_token
    from django.http import Http404
    visit_id = read_share_token('opd_receipt', token)
    if not visit_id:
        raise Http404
    try:
        visit = Visit.objects.select_related('patient', 'clinic').get(id=visit_id)
    except (Visit.DoesNotExist, ValueError, ValidationError):
        raise Http404
    if not visit.fee_receipt_number:
        raise Http404
    doctor = getattr(getattr(visit, 'prescription', None), 'doctor', None)
    if not doctor:
        from accounts.models import StaffMember
        doctor = StaffMember.objects.filter(clinic=visit.clinic, role='doctor').first()
    response = render(request, 'reception/opd_receipt.html', {
        'visit': visit, 'patient': visit.patient, 'clinic': visit.clinic,
        'doctor': doctor, 'is_public': True,
    })
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@require_permission('can_register_patients')
def visit_detail_view(request, pk):
    """View/edit vitals for a specific visit."""
    clinic = request.user.staff_profile.clinic
    visit = get_object_or_404(Visit, id=pk, clinic=clinic)
    form = VitalsForm(request.POST or None, instance=visit)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Vitals updated.')
        return redirect('reception:dashboard')

    return render(request, 'reception/visit_detail.html', {
        'visit': visit,
        'form': form,
        'clinic': clinic,
    })


@require_permission('can_view_analytics')
def analytics_view(request):
    """
    Clinical analytics dashboard.
    Shows patient volume trends, top chief complaints, and top prescribed medicines.
    """
    staff = request.user.staff_profile
    clinic = staff.clinic
    today = timezone.localdate()

    # ── Date range picker ──────────────────────────────────────────────────
    range_param = request.GET.get('range', '30')
    try:
        days = int(range_param)
        if days not in (7, 30, 90, 365):
            days = 30
    except ValueError:
        days = 30
    since = today - timedelta(days=days - 1)

    visits_qs = (
        Visit.objects
        .filter(clinic=clinic, visit_date__gte=since)
        .exclude(status__in=['no_show', 'cancelled'])
    )

    # ── 1. Patient volume — daily counts ──────────────────────────────────
    daily_counts_qs = (
        visits_qs
        .annotate(day=TruncDate('visit_date'))
        .values('day')
        .annotate(count=Count('id'))
        .order_by('day')
    )
    # Fill in zeros for missing days
    daily_map = {row['day']: row['count'] for row in daily_counts_qs}
    volume_labels = []
    volume_data = []
    for i in range(days):
        d = since + timedelta(days=i)
        volume_labels.append(d.strftime('%d %b'))
        volume_data.append(daily_map.get(d, 0))

    # ── 2. Top chief complaints ─────────────────────────────────────────
    complaints_raw = (
        visits_qs
        .exclude(chief_complaint='')
        .values_list('chief_complaint', flat=True)
    )
    # Tokenise: split on common separators, lowercase, strip
    word_counter: Counter = Counter()
    skip = {'c/o', 'k/o', 'h/o', 'a/h', 'with', 'and', 'the', 'of', 'for',
            'has', 'in', 'on', 'at', 'to', 'no', 'not', 'is', 'was', 'since',
            'days', 'day', 'weeks', 'week', 'months', 'month', 'patient',
            'presenting', 'complaints', 'complaint'}
    import re
    for complaint in complaints_raw:
        # Extract key phrases: split on common punctuation + "since", "with", etc.
        # First try to get phrases like "fever since 3 days" → "fever"
        phrases = re.split(r'[,/\n&+|]', complaint.lower())
        for phrase in phrases:
            phrase = phrase.strip()
            if 2 <= len(phrase) <= 60:
                # Multi-word: keep as-is if short enough, else take first 2 words
                words = phrase.split()
                if len(words) == 1:
                    key = words[0]
                else:
                    # Drop trailing "since X days" clutter → first 2 words
                    key = ' '.join(words[:2])
                # Remove numbers and very short tokens
                key = re.sub(r'\d+', '', key).strip()
                if key and len(key) >= 3 and key not in skip:
                    word_counter[key] += 1
    top_complaints = word_counter.most_common(10)

    # ── 3. Top prescribed medicines ─────────────────────────────────────
    from prescription.models import PrescriptionMedicine
    import re as _re
    drug_names_qs = (
        PrescriptionMedicine.objects
        .filter(prescription__visit__clinic=clinic, prescription__visit__visit_date__gte=since)
        .values_list('drug_name', flat=True)
    )
    drug_counter: Counter = Counter()
    for name in drug_names_qs:
        # Normalise: lowercase, strip form prefix (Tab/Cap/Syp/Inj/Gel/Oint/Cream/Drop)
        clean = _re.sub(r'^(tab\.?|cap\.?|syp\.?|inj\.?|gel|oint\.?|cream|drop|susp\.?)\s+', '', name.strip().lower())
        # Keep just the first word (drug name) up to 30 chars
        first = clean.split()[0] if clean else ''
        if first and len(first) >= 3:
            drug_counter[first.capitalize()] += 1
    top_medicines = drug_counter.most_common(10)

    # ── Summary numbers ───────────────────────────────────────────────────
    total_visits = visits_qs.count()
    total_patients = Patient.objects.filter(clinic=clinic).count()
    new_patients = Patient.objects.filter(clinic=clinic, created_at__date__gte=since).count()
    # Divide by actual elapsed days (not the full range) so avg isn't deflated on day 1
    elapsed_days = (today - since).days + 1
    avg_daily = round(total_visits / elapsed_days, 1) if elapsed_days > 0 else 0

    # ── OPD fee revenue ────────────────────────────────────────────────────
    fee_qs = visits_qs.filter(fee_paid_at__isnull=False, consultation_fee__isnull=False)
    opd_revenue_total = fee_qs.aggregate(total=Sum('consultation_fee'))['total'] or 0
    opd_receipts_count = fee_qs.count()
    avg_fee = round(float(opd_revenue_total) / opd_receipts_count, 0) if opd_receipts_count else 0
    # Daily OPD revenue for chart (same date range as volume)
    daily_fee_qs = (
        fee_qs
        .annotate(day=TruncDate('visit_date'))
        .values('day')
        .annotate(total=Sum('consultation_fee'))
        .order_by('day')
    )
    daily_fee_map = {row['day']: float(row['total']) for row in daily_fee_qs}
    opd_revenue_data = [daily_fee_map.get(since + timedelta(days=i), 0) for i in range(days)]

    # ── Patient visit log ─────────────────────────────────────────────────
    visit_log = (
        visits_qs
        .select_related('patient', 'prescription')
        .order_by('-visit_date', 'token_number')
    )

    return render(request, 'reception/analytics.html', {
        'clinic': clinic,
        'days': days,
        'since': since,
        'today': today,
        'range_choices': [(7, '7 days'), (30, '30 days'), (90, '3 months'), (365, '1 year')],
        'summary': {
            'total_visits': total_visits,
            'total_patients': total_patients,
            'new_patients': new_patients,
            'avg_daily': avg_daily,
        },
        'opd_revenue': {
            'total': opd_revenue_total,
            'count': opd_receipts_count,
            'avg_fee': avg_fee,
        },
        'volume_labels': json.dumps(volume_labels),
        'volume_data': json.dumps(volume_data),
        'opd_revenue_data': json.dumps(opd_revenue_data),
        'top_complaints': top_complaints,
        'top_medicines': top_medicines,
        'visit_log': visit_log,
    })


def _get_clinic_data_context(clinic, question):
    """
    Fetch live aggregate data from this clinic relevant to the question.
    PRIVACY: never includes individual patient names, phones, diagnoses, or any PII.
    Only aggregate counts, medicine names (inventory items), and revenue totals.
    """
    q = question.lower()
    parts = []

    # ── Inventory context ────────────────────────────────────────────────────
    inv_keywords = {'inventory', 'stock', 'expir', 'medicine', 'pharmacy',
                    'low stock', 'out of stock', 'batch', 'reorder', 'tablet',
                    'syrup', 'ointment', 'cream', 'drug'}
    if any(kw in q for kw in inv_keywords):
        import datetime as _dt
        from pharmacy.models import PharmacyItem, PharmacyBatch
        today = timezone.localdate()
        soon90  = today + _dt.timedelta(days=90)
        soon30  = today + _dt.timedelta(days=30)

        items = list(
            PharmacyItem.objects.filter(clinic=clinic)
            .select_related('medicine').prefetch_related('batches')
        )
        total_items = len(items)
        out_of_stock = [i.display_name for i in items if not i.in_stock]
        low_stock    = [i.display_name for i in items if i.low_stock and i.in_stock]

        # Expiring batches (medicine name + expiry + qty, no patient link)
        exp_batches = (
            PharmacyBatch.objects
            .filter(item__clinic=clinic, quantity__gt=0,
                    expiry_date__isnull=False,
                    expiry_date__lte=soon90, expiry_date__gte=today)
            .select_related('item__medicine')
            .order_by('expiry_date')[:20]
        )

        lines = [f"Total medicines in inventory: {total_items}"]
        if out_of_stock:
            lines.append(f"Out of stock ({len(out_of_stock)}): {', '.join(out_of_stock[:15])}")
        if low_stock:
            lines.append(f"Low stock ({len(low_stock)}): {', '.join(low_stock[:15])}")
        if exp_batches:
            exp30  = [b for b in exp_batches if b.expiry_date <= soon30]
            exp90  = [b for b in exp_batches if b.expiry_date > soon30]
            if exp30:
                lines.append("Expiring within 30 days: " + "; ".join(
                    f"{b.item.display_name} (exp {b.expiry_date.strftime('%d %b %Y')}, qty {b.quantity})"
                    for b in exp30))
            if exp90:
                lines.append("Expiring in 30–90 days: " + "; ".join(
                    f"{b.item.display_name} (exp {b.expiry_date.strftime('%d %b %Y')}, qty {b.quantity})"
                    for b in exp90))
        else:
            lines.append("No medicines expiring in the next 90 days.")
        parts.append("INVENTORY STATUS:\n" + "\n".join(lines))

    # ── Patient analytics context ─────────────────────────────────────────────
    analytics_keywords = {'patient', 'visit', 'how many', 'analytics',
                          'week', 'today', 'yesterday', 'month', 'consultation',
                          'busy', 'footfall', 'count', 'saw', 'see', 'seen'}
    if any(kw in q for kw in analytics_keywords):
        import datetime as _dt
        from django.db.models import Count, Sum
        from django.db.models.functions import TruncDate
        today = timezone.localdate()
        base = Visit.objects.filter(clinic=clinic).exclude(status__in=['no_show', 'cancelled'])

        today_v    = base.filter(visit_date=today).count()
        week_v     = base.filter(visit_date__gte=today - _dt.timedelta(days=6)).count()
        month_v    = base.filter(visit_date__gte=today - _dt.timedelta(days=29)).count()
        total_pts  = Patient.objects.filter(clinic=clinic).count()
        new_week   = Patient.objects.filter(
            clinic=clinic, created_at__date__gte=today - _dt.timedelta(days=6)).count()

        # Daily breakdown last 7 days
        daily = (
            base.filter(visit_date__gte=today - _dt.timedelta(days=6))
            .annotate(day=TruncDate('visit_date'))
            .values('day').annotate(n=Count('id')).order_by('day')
        )
        daily_str = ", ".join(
            f"{r['day'].strftime('%a %d %b')}: {r['n']}" for r in daily
        ) or "no data"

        parts.append(
            f"PATIENT ANALYTICS:\n"
            f"Today's visits: {today_v}\n"
            f"This week (7 days): {week_v}\n"
            f"This month (30 days): {month_v}\n"
            f"Total registered patients: {total_pts}\n"
            f"New patients this week: {new_week}\n"
            f"Daily breakdown (last 7 days): {daily_str}"
        )

    # ── Billing / revenue context ─────────────────────────────────────────────
    billing_keywords = {'bill', 'revenue', 'collection', 'payment', 'income',
                        'earn', 'money', 'cash', 'upi', 'amount', 'total',
                        'rupee', 'rs ', '₹', 'sales', 'pharmacy revenue'}
    if any(kw in q for kw in billing_keywords):
        import datetime as _dt
        from django.db.models import Sum
        from pharmacy.models import PharmacyBill
        today = timezone.localdate()

        def rev(qs): return qs.aggregate(t=Sum('final_amount'))['t'] or 0

        bills = PharmacyBill.objects.filter(clinic=clinic)
        today_r = rev(bills.filter(created_at__date=today))
        week_r  = rev(bills.filter(created_at__date__gte=today - _dt.timedelta(days=6)))
        month_r = rev(bills.filter(created_at__date__gte=today - _dt.timedelta(days=29)))

        # Payment mode breakdown this month
        mode_qs = (
            bills.filter(created_at__date__gte=today - _dt.timedelta(days=29))
            .values('payment_mode')
            .annotate(total=Sum('final_amount'))
            .order_by('-total')
        )
        mode_str = ", ".join(
            f"{r['payment_mode'].upper()}: Rs {r['total']:.0f}" for r in mode_qs
        ) or "no billing data"

        parts.append(
            f"BILLING & REVENUE (pharmacy only — does not include consultation fees):\n"
            f"Today's collection: Rs {today_r:.0f}\n"
            f"This week (7 days): Rs {week_r:.0f}\n"
            f"This month (30 days): Rs {month_r:.0f}\n"
            f"Payment mode breakdown this month: {mode_str}"
        )

    return "\n\n".join(parts) if parts else None


@login_required
@require_POST
def help_api(request):
    """Streaming SSE — answers questions about ClinicAI using Claude Haiku.
    Injects live aggregate clinic data (no PII) when the question is about
    inventory, analytics, or billing."""
    import json as _json
    from core.help_content import HELP_SYSTEM_PROMPT

    try:
        data = _json.loads(request.body)
        question = data.get('question', '').strip()[:400]
    except Exception:
        from django.http import JsonResponse
        return JsonResponse({'error': 'Invalid request'}, status=400)

    if not question:
        from django.http import JsonResponse
        return JsonResponse({'error': 'Question is required.'}, status=400)

    # Session-based rate limit: 20 help queries per day
    from django.utils import timezone as _tz
    today_key = f"help_{_tz.now().date()}"
    count = request.session.get(today_key, 0)
    if count >= 20:
        from django.http import JsonResponse
        return JsonResponse({'error': 'You have reached the daily help limit. Try again tomorrow.'}, status=429)
    request.session[today_key] = count + 1

    # Live clinic data is only injected for admin/doctor roles (can_view_analytics).
    # Receptionists and pharmacists get help-only answers — no aggregate data access.
    staff = request.user.staff_profile
    clinic = staff.clinic
    can_see_data = getattr(staff, 'can_view_analytics', False)
    clinic_context = _get_clinic_data_context(clinic, question) if can_see_data else None

    system_prompt = HELP_SYSTEM_PROMPT
    if clinic_context:
        system_prompt = (
            HELP_SYSTEM_PROMPT.rstrip()
            + "\n\n---\n\nLIVE CLINIC DATA (use this to answer the doctor's question accurately):\n"
            + clinic_context
            + "\n\nIMPORTANT: This data is aggregate only — no individual patient names, "
              "phone numbers, or personal details are included. Use it to give specific, "
              "accurate answers. Amounts are in Indian Rupees (Rs)."
        )

    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

    def _stream():
        try:
            with client.messages.stream(
                model='claude-haiku-4-5-20251001',
                max_tokens=600,
                system=system_prompt,
                messages=[{'role': 'user', 'content': question}],
            ) as stream:
                for text in stream.text_stream:
                    yield f'data: {_json.dumps({"text": text})}\n\n'
        except Exception:
            yield f'data: {_json.dumps({"error": "Something went wrong. Please try again."})}\n\n'
        yield 'data: [DONE]\n\n'

    resp = StreamingHttpResponse(_stream(), content_type='text/event-stream; charset=utf-8')
    resp['Cache-Control'] = 'no-cache'
    resp['X-Accel-Buffering'] = 'no'
    return resp
