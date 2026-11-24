import re
import html
from decimal import Decimal
from io import BytesIO

from django.http import HttpResponse
from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from ..models import Customer, Project, User, TaskProject, RealCostProject, Notification, ProductionChangeLog
from ..form import CustomerForm 
from django.core.paginator import Paginator
from django.utils import timezone
from django.http import JsonResponse
from django.core.exceptions import ValidationError
import json
from .projects_views import extract_data_budget, log_project_history, user_is_admin
from datetime import datetime
from django.contrib.auth.models import Group
from ..utils import create_manager_assignment_notification
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from ..models import ProductionFundingRequest, ChangeOrderDetail, BudgetEstimate
from django.contrib.auth import get_user_model
import copy
User = get_user_model()

def _change_order_groups(change_order):
    """Quoted lines that belong to the change order, split by materials and installation."""
    related = change_order.id_related_budget
    original_items = set()
    if related is not None:
        original_items.update(v for v in related.materials.values_list('item_value', flat=True) if v)
        original_items.update(v for v in related.labors.values_list('item_value', flat=True) if v)
        original_items.update(v for v in related.contractors.values_list('item_value', flat=True) if v)
        original_items.update(v for v in related.misc_data.values_list('item_value', flat=True) if v)

    grouped = {}

    def add(item, kind, description, amount):
        if not item or item in original_items:
            return
        try:
            amount = Decimal(amount or 0)
        except Exception:
            return
        if amount == 0:
            return
        grouped.setdefault(item, []).append({
            'kind': kind,
            'description': (description or kind).strip(),
            'amount': f"${amount:,.2f}",
        })

    for material in change_order.materials.all():
        add(material.item_value, 'Materials', material.material_description, material.cost)
    for labor in change_order.labors.all():
        description = labor.labor_description or ''
        kind = 'Installation' if 'install' in description.lower() else 'Labor'
        add(labor.item_value, kind, description, labor.labor_cost)
    for contractor in change_order.contractors.all():
        add(contractor.item_value, 'Contractors', contractor.contractor_description, contractor.contractor_cost)
    for misc in change_order.misc_data.all():
        add(misc.item_value, 'Other', misc.misc_description, misc.misc_value)

    try:
        detail = change_order.change_order_detail
    except Exception:
        detail = None
    number = detail.change_order_no if detail else change_order.id
    status = detail.get_status_display() if detail else ''
    return [
        {'item': item, 'number': number, 'status': status, 'lines': lines}
        for item, lines in grouped.items()
    ]


def _production_budget_rows(data_preview, change_orders):
    """Budget rows for production. New change-order items are listed line by line."""
    groups_by_item = {}
    ordered_groups = []
    for change_order in change_orders:
        for group in _change_order_groups(change_order):
            groups_by_item.setdefault(group['item'], group)
            ordered_groups.append(group)

    rows = []
    used = set()
    skipping_children = False
    for row in data_preview or []:
        if isinstance(row, list) and len(row) >= 2:
            name = row[0]
            group = groups_by_item.get(name)
            if group:
                # Keep the original quote order. Change-order lines are appended at the end.
                skipping_children = True
            else:
                skipping_children = False
                rows.append({'kind': 'total', 'name': name, 'amount': row[1]})
        elif isinstance(row, list) and row and not skipping_children:
            rows.append({'kind': 'detail', 'name': row[0], 'amount': ''})

    for group in ordered_groups:
        if group['item'] in used:
            continue
        used.add(group['item'])
        rows.append({
            'kind': 'header',
            'name': f"C.O. #{group['number']} ({group['status']}) {group['item']}",
            'amount': '',
        })
        for line in group['lines']:
            rows.append({
                'kind': 'line',
                'name': f"{line['kind']}: {line['description']}",
                'amount': line['amount'],
            })
    return rows


_MONEY_NUMBER = re.compile(r'-?\d+(?:\.\d+)?')
_CONCEPT_ID = re.compile(r'^\s*(ID)\s*(\d+)', re.IGNORECASE)


def _parse_money(value):
    if value is None or value == '':
        return Decimal('0')
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = str(value).replace('$', '').replace(',', '')
    match = _MONEY_NUMBER.search(text)
    if not match:
        return Decimal('0')
    return Decimal(match.group(0))


def _concept_id(name):
    match = _CONCEPT_ID.match(name or '')
    if not match:
        return ''
    return f'{match.group(1).upper()}{match.group(2)}'


def _concept_estimate(name):
    """Last parenthetical amount on a budget line, e.g. '(3020)'."""
    chunks = re.findall(r'\(([^)]*)\)', name or '')
    for chunk in reversed(chunks):
        match = _MONEY_NUMBER.search(chunk.replace(',', ''))
        if match:
            return Decimal(match.group(0))
    return None


def _invoice_pairs(bucket):
    if not isinstance(bucket, dict):
        return
    if 'costValue' in bucket:
        yield '', bucket
        return
    for description, data in bucket.items():
        if isinstance(data, dict) and 'costValue' in data:
            yield description, data
        elif isinstance(data, dict):
            for nested_name, nested in _invoice_pairs(data):
                label = f'{description} / {nested_name}' if nested_name else str(description)
                yield label, nested


def _invoices_for(real_items, parent_name, concept_name):
    parent = real_items.get(parent_name) if isinstance(real_items, dict) else None
    if isinstance(parent, dict):
        concept_bucket = (parent.get('subItems') or {}).get(concept_name)
        pairs = list(_invoice_pairs(concept_bucket))
        if pairs:
            return pairs
    own = real_items.get(concept_name) if isinstance(real_items, dict) else None
    if isinstance(own, dict):
        pairs = list(_invoice_pairs(own.get('subItems') or {}))
        if pairs:
            return pairs
    return []


def build_production_cost_sheet(project):
    """Rows shared by the cost-sheet viewer, the XLSX download, and the PDF."""
    proposal = project.get_approved_proposal()
    change_orders = BudgetEstimate.objects.filter(
        project_id=project.id,
        isChangeOrder=True,
        change_order_detail__status='approved',
    ).select_related('change_order_detail', 'id_related_budget').prefetch_related(
        'materials',
        'labors',
        'contractors',
        'misc_data',
        'id_related_budget__materials',
        'id_related_budget__labors',
        'id_related_budget__contractors',
        'id_related_budget__misc_data',
    ).order_by('-date_created')
    active_change_order = change_orders.first() if change_orders.exists() else None
    budget = active_change_order if active_change_order else (proposal.budget if proposal else None)
    data_preview = budget.dataPreview if budget and budget.dataPreview else []
    budget_rows = _production_budget_rows(data_preview, change_orders)

    real_cost = RealCostProject.objects.filter(project=project).first()
    real_items = real_cost.items if real_cost and isinstance(real_cost.items, dict) else {}

    sections = []
    current = None
    used_real_keys = set()
    used_concepts = {}

    def flush_extra_concepts(section):
        if section is None:
            return
        parent = real_items.get(section['item']) if isinstance(real_items, dict) else None
        if not isinstance(parent, dict):
            return
        seen = used_concepts.setdefault(section['item'], set())
        for concept_name, bucket in (parent.get('subItems') or {}).items():
            if concept_name in seen:
                continue
            seen.add(concept_name)
            pairs = list(_invoice_pairs(bucket))
            if not pairs:
                continue
            for description, data in pairs:
                spent = _parse_money(data.get('costValue') if isinstance(data, dict) else 0)
                section['spent'] += spent
                section['lines'].append({
                    'concept': concept_name,
                    'description': description,
                    'estimated': None,
                    'spent': spent,
                    'difference': None,
                    'evidence_url': data.get('evidence_url') if isinstance(data, dict) else None,
                })

    def start_section(name, estimated):
        nonlocal current
        flush_extra_concepts(current)
        current = {
            'item': name,
            'estimated': estimated,
            'spent': Decimal('0'),
            'lines': [],
        }
        sections.append(current)
        used_real_keys.add(name)

    for row in budget_rows:
        kind = row.get('kind')
        if kind in ('total', 'header'):
            estimated = _parse_money(row.get('amount')) if kind == 'total' else Decimal('0')
            start_section(row.get('name') or '', estimated)
        elif kind == 'line':
            if current is None:
                start_section('Change order', Decimal('0'))
            concept_name = row.get('name') or ''
            concept_estimated = _parse_money(row.get('amount'))
            current['estimated'] += concept_estimated
            used_concepts.setdefault(current['item'], set()).add(concept_name)
            _append_concept_lines(current, real_items, current['item'], concept_name, concept_estimated, used_real_keys)
        elif kind == 'detail' and current is not None:
            concept_name = row.get('name') or ''
            used_concepts.setdefault(current['item'], set()).add(concept_name)
            _append_concept_lines(
                current,
                real_items,
                current['item'],
                concept_name,
                _concept_estimate(concept_name),
                used_real_keys,
            )

    flush_extra_concepts(current)

    for key, payload in real_items.items():
        if key in used_real_keys or not isinstance(payload, dict):
            continue
        start_section(key, Decimal('0'))
        invoices = list(_invoice_pairs(payload.get('subItems') or {}))
        if not invoices and payload.get('total'):
            invoices = [('', {'costValue': payload.get('total'), 'evidence_url': payload.get('evidence_url')})]
        for description, data in invoices:
            spent = _parse_money(data.get('costValue') if isinstance(data, dict) else 0)
            current['spent'] += spent
            current['lines'].append({
                'concept': '',
                'description': description,
                'estimated': None,
                'spent': spent,
                'difference': None,
                'evidence_url': (data or {}).get('evidence_url') if isinstance(data, dict) else None,
            })

    total_estimated = Decimal('0')
    total_spent = Decimal('0')
    for section in sections:
        section['difference'] = section['estimated'] - section['spent']
        total_estimated += section['estimated']
        total_spent += section['spent']
        previous_concept = None
        for line in section['lines']:
            concept = line.get('concept') or ''
            line['concept_id'] = _concept_id(concept)
            line['show_concept'] = bool(concept) and concept != previous_concept
            previous_concept = concept

    spent_rows = []
    for section in sections:
        for line in section['lines']:
            if not line['spent']:
                continue
            concept = line.get('concept') or ''
            spent_rows.append({
                'item': section['item'],
                'concept_id': line.get('concept_id') or '',
                'concept': concept,
                'description': line.get('description') or '',
                'spent': line['spent'],
                'evidence_url': line.get('evidence_url'),
            })

    customer = getattr(project, 'customer', None)
    customer_name = ''
    if customer is not None:
        customer_name = customer.get_full_name() if hasattr(customer, 'get_full_name') else str(customer)

    return {
        'project': project,
        'customer_name': customer_name,
        'generated_on': timezone.localdate(),
        'sections': sections,
        'total_estimated': total_estimated,
        'total_spent': total_spent,
        'total_difference': total_estimated - total_spent,
        'spent_rows': spent_rows,
    }


def _append_concept_lines(section, real_items, parent_name, concept_name, concept_estimated, used_real_keys):
    invoices = _invoices_for(real_items, parent_name, concept_name)
    if concept_name in real_items:
        used_real_keys.add(concept_name)
    if not invoices:
        section['lines'].append({
            'concept': concept_name,
            'description': '',
            'estimated': concept_estimated,
            'spent': Decimal('0'),
            'difference': None if concept_estimated is None else concept_estimated,
            'evidence_url': None,
        })
        return
    for index, (description, data) in enumerate(invoices):
        spent = _parse_money(data.get('costValue') if isinstance(data, dict) else 0)
        section['spent'] += spent
        show_estimate = concept_estimated if index == 0 else None
        section['lines'].append({
            'concept': concept_name,
            'description': description,
            'estimated': show_estimate,
            'spent': spent,
            'difference': None,
            'evidence_url': data.get('evidence_url') if isinstance(data, dict) else None,
        })


def user_may_close_production(user, project):
    """Project manager, accounting, admin/staff, or production can close a job."""
    if user_is_admin(user):
        return True
    manager_ids = {
        getattr(project.project_manager, 'pk', None),
        getattr(project.accounting_manager, 'pk', None),
    }
    if user.pk in manager_ids:
        return True
    return user.groups.filter(name='PRODUCTION').exists()


def user_may_unlock_post_close_costs(user, project):
    """Only super admin or the project's accounting manager can unlock post-close costs."""
    if user.is_superuser:
        return True
    return bool(project.accounting_manager_id and project.accounting_manager_id == user.pk)


def user_may_edit_real_costs(user, project):
    """
    Real costs editable while production is open (PM/admin),
    or after close only if accounting unlocked allow_post_close_real_costs.
    """
    if project.production_closed:
        if not project.allow_post_close_real_costs:
            return False
        if user_is_admin(user):
            return True
        if project.accounting_manager_id and project.accounting_manager_id == user.pk:
            return True
        if project.project_manager_id and project.project_manager_id == user.pk:
            return True
        return user.groups.filter(name='PRODUCTION').exists()

    return user_is_admin(user) or (
        project.project_manager_id and project.project_manager_id == user.pk
    )


def _reject_if_real_costs_locked(user, project):
    if user_may_edit_real_costs(user, project):
        return None
    if project.production_closed and not project.allow_post_close_real_costs:
        return JsonResponse({
            'status': 'error',
            'message': 'Production is closed. Ask Accounting to enable adding expenses.',
        }, status=403)
    return JsonResponse({
        'status': 'error',
        'message': 'You are not authorized to edit real costs for this project.',
    }, status=403)

@login_required
def production(request):
    from django.db.models import Sum, Q
    from decimal import Decimal
    from urllib.parse import urlencode

    project_id = (request.GET.get('id') or '').strip()
    project_name = (request.GET.get('project_name') or '').strip()
    customer_query = (request.GET.get('customer') or '').strip()
    seller = (request.GET.get('seller') or '').strip()

    Project_list = Project.objects.filter(status="in_production").select_related(
        'customer', 'sales_advisor', 'accounting_manager', 'project_manager'
    ).prefetch_related('invoices').order_by('-id')

    if project_id:
        if project_id.isdigit():
            Project_list = Project_list.filter(id=int(project_id))
        else:
            Project_list = Project_list.none()
    if project_name:
        Project_list = Project_list.filter(project_name__icontains=project_name)
    if customer_query:
        Project_list = Project_list.filter(
            Q(customer__first_name__icontains=customer_query)
            | Q(customer__last_name__icontains=customer_query)
            | Q(customer__company_name__icontains=customer_query)
        )
    if seller:
        Project_list = Project_list.filter(
            Q(sales_advisor__username=seller)
            | Q(project_manager__username=seller)
            | Q(accounting_manager__username=seller)
        )

    Project_list = Project_list.annotate(
        total_invoiced=Sum('invoices__total_invoice', default=Decimal('0')),
        total_paid=Sum('invoices__total_paid', default=Decimal('0'))
    )

    filter_params = {}
    if project_id:
        filter_params['id'] = project_id
    if project_name:
        filter_params['project_name'] = project_name
    if customer_query:
        filter_params['customer'] = customer_query
    if seller:
        filter_params['seller'] = seller
    filter_query = urlencode(filter_params)

    paginator = Paginator(Project_list, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'projects': page_obj,
        'total_projects': paginator.count,
        'view': 'production',
        'filter_query': filter_query,
        'search_id': project_id,
        'search_name': project_name,
        'search_customer': customer_query,
        'search_seller': seller,
        'current_user': request.user,
        'customers': Customer.objects.only('id', 'company_name', 'first_name', 'last_name', 'customer_type'),
        'sellers': User.objects.only('id', 'username', 'first_name', 'last_name'),
    }
    return render(request, 'productionIndex.html', context)

@login_required
def production_project(request, project_id):
    if type(project_id) == str:
        project_id = int(project_id)
    project = get_object_or_404(
        Project.objects.select_related('sales_advisor', 'accounting_manager', 'project_manager'),
        pk=project_id,
    )
    from .projects_views import (
        get_production_users_dict,
        get_active_sellers_queryset,
        manager_needs_reassign,
        user_is_admin,
    )

    # Projects no longer require a manual cost-request assign step in production.
    if not project.accounting_cost_request:
        funding_type = None
        if project.production_funding_request_id:
            funding_type = getattr(project.production_funding_request, 'cost_request_type', None)
        project.accounting_cost_request = (
            funding_type
            if funding_type in ('GLOBAL COST REQUEST', 'ITEM COST REQUEST')
            else 'GLOBAL COST REQUEST'
        )
        project.save(update_fields=['accounting_cost_request'])

    if (
        manager_needs_reassign(project.accounting_manager)
        or manager_needs_reassign(project.sales_advisor)
        or manager_needs_reassign(project.project_manager)
        or project.start_date is None
        or project.end_date is None
    ):
        is_admin = user_is_admin(request.user)
        project_manager_not_available = project.status in [
            'new', 'contacted', 'quote_sent', 'in_negotiation', 'not_approved', 'cancelled',
            'approved', 'planning_and_documentation', 'in_accounting',
        ]
        accounting_manager_not_available = project.status in [
            'new', 'contacted', 'quote_sent', 'in_negotiation', 'not_approved', 'cancelled',
        ]

        return render(request, 'detail_production_project.html', {
            'project': project,
            'productionUsers': get_production_users_dict(),
            'is_admin': is_admin,
            'sellers': get_active_sellers_queryset() if is_admin else None,
            'accounting_manager_not_available': accounting_manager_not_available,
            'project_manager_not_available': project_manager_not_available,
            'accounting_manager_needs_reassign': manager_needs_reassign(project.accounting_manager),
            'project_manager_needs_reassign': manager_needs_reassign(project.project_manager),
            'sales_advisor_needs_reassign': manager_needs_reassign(project.sales_advisor),
            'ganttData': '[]',
            'user_allowed_to_close_production': (
                (request.user == project.project_manager or user_is_admin(request.user))
                and not project.production_closed
            ),
            'can_close_production': user_may_close_production(request.user, project) and not project.production_closed,
            'can_edit_real_costs': user_may_edit_real_costs(request.user, project),
            'can_unlock_post_close_costs': user_may_unlock_post_close_costs(request.user, project),
        })
    

    taskGantt = TaskProject.objects.filter(project=project)
    RealCost = RealCostProject.objects.filter(project=project)

    RealCostByItems = '{}'
    if RealCost.exists():
        RealCostItems = RealCost.get()
        if RealCostItems and RealCostItems.items:
            RealCostByItems = json.dumps(RealCostItems.items)

    proposal = project.get_approved_proposal()
    change_order_qs = BudgetEstimate.objects.filter(
        project_id=project_id,
        isChangeOrder=True,
    ).select_related('change_order_detail', 'id_related_budget').prefetch_related(
        'change_order_detail__items',
        'materials',
        'labors',
        'contractors',
        'misc_data',
        'id_related_budget__materials',
        'id_related_budget__labors',
        'id_related_budget__contractors',
        'id_related_budget__misc_data',
    ).order_by('-date_created')
    changeOrders = change_order_qs.filter(change_order_detail__status='approved')

    # Production shows the latest approved change-order full budget when one exists.
    # Real costs stay on the project (keyed by item name), so prior spend is kept.
    active_change_order = changeOrders.first() if changeOrders.exists() else None
    budget = active_change_order if active_change_order else (proposal.budget if proposal else None)
    use_change_order_budget = bool(active_change_order)

    costData = {}
    progress = 0
    user_allowed_to_close_production = False
    user_can_assign_cost_request = False
    estimated_budget_total = 0
    data_preview = budget.dataPreview if budget and budget.dataPreview else []
    if data_preview:
        for elemet in data_preview:
            if isinstance(elemet, list) and len(elemet) >= 2:
                try:
                    estimated_budget_total += float(elemet[1])
                except Exception:
                    pass
    if (request.user == project.project_manager or user_is_admin(request.user)) and not project.production_closed:
        user_allowed_to_close_production = True
    can_close_production = user_may_close_production(request.user, project) and not project.production_closed
    can_edit_real_costs = user_may_edit_real_costs(request.user, project)
    can_unlock_post_close_costs = user_may_unlock_post_close_costs(request.user, project)
    if user_is_admin(request.user) or (project.accounting_manager and request.user == project.accounting_manager):
        user_can_assign_cost_request = True
    last_index = None
    for elemet in data_preview:
        if len(elemet) >= 2:
            costData[elemet[0]] = {'total': elemet[1], 'content': []}
            last_index = data_preview.index(elemet)
        elif last_index is not None:
            costData[data_preview[last_index][0]]['content'].append(elemet[0])

    preview_keys = {
        row[0] for row in data_preview
        if isinstance(row, list) and len(row) >= 2
    }
    orphaned_real_cost_keys = []
    if RealCost.exists():
        real_items = RealCost.get().items or {}
        if isinstance(real_items, dict):
            orphaned_real_cost_keys = [
                key for key in real_items.keys()
                if key not in preview_keys
            ]

    if taskGantt.exists():
        print(taskGantt.first().gantt_data)
        gantt_data = taskGantt.first().gantt_data
        # Si gantt_data es un diccionario con 'data' y 'links', usar solo 'data' para el progreso
        if isinstance(gantt_data, dict) and 'data' in gantt_data:
            progress = calculate_project_progress(gantt_data['data'])
        else:
            progress = calculate_project_progress(gantt_data)
    else:
        gantt_data = []
    print(budget.id if budget else None)
    print(data_preview)
    return render(request, 'detail_production_project.html', {
        'project': project,
        'today': timezone.now().date(),
        'ganttData': json.dumps(gantt_data),
        'budget': budget,
        'costData': json.dumps(costData),
        'date': timezone.now().date(),
        'data': json.dumps(extract_data_budget(budget)) if budget else '[]',
        'progress': round(progress * 100),
        'taskGantt': taskGantt,
        'realCostItems': RealCostByItems,
        'user_allowed_to_close_production': user_allowed_to_close_production,
        'can_close_production': can_close_production,
        'can_edit_real_costs': can_edit_real_costs,
        'can_unlock_post_close_costs': can_unlock_post_close_costs,
        'user_can_assign_cost_request': user_can_assign_cost_request,
        'changeOrders': changeOrders,
        'totalChangeOrders': changeOrders.count(),
        'production_budget_rows': _production_budget_rows(data_preview, changeOrders),
        'use_change_order_budget': use_change_order_budget,
        'active_change_order': active_change_order,
        'orphaned_real_cost_keys': orphaned_real_cost_keys,
    })


def _money(value):
    return f"${_parse_money(value):,.2f}"


def _sheet_filename(project, extension):
    safe_name = re.sub(r'[^A-Za-z0-9]+', '-', project.project_name or 'project').strip('-')
    return f'production-costs-{project.id}-{safe_name}.{extension}'[:120]


@login_required
def production_cost_sheet(request, project_id):
    project = get_object_or_404(Project, pk=project_id)
    return render(request, 'production_cost_sheet.html', build_production_cost_sheet(project))


@login_required
def production_cost_sheet_xlsx(request, project_id):
    project = get_object_or_404(Project, pk=project_id)
    sheet = build_production_cost_sheet(project)
    content = _cost_sheet_xlsx(sheet)
    response = HttpResponse(
        content,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{_sheet_filename(project, "xlsx")}"'
    return response


@login_required
def production_cost_sheet_pdf(request, project_id):
    project = get_object_or_404(Project, pk=project_id)
    sheet = build_production_cost_sheet(project)
    response = HttpResponse(_cost_sheet_pdf(sheet), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{_sheet_filename(project, "pdf")}"'
    return response


def _cost_sheet_xlsx(sheet):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    ws = workbook.active
    ws.title = 'Real costs'
    project = sheet['project']
    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='1F4E79')
    section_fill = PatternFill('solid', fgColor='FFF3CD')
    total_fill = PatternFill('solid', fgColor='D1E7DD')
    thin = Border(
        left=Side(style='thin', color='D0D0D0'),
        right=Side(style='thin', color='D0D0D0'),
        top=Side(style='thin', color='D0D0D0'),
        bottom=Side(style='thin', color='D0D0D0'),
    )
    money_format = '"$"#,##0.00'

    ws['A1'] = 'Production real costs'
    ws['A1'].font = Font(bold=True, size=16)
    ws['A2'] = project.project_name
    ws['A3'] = sheet['customer_name']
    ws['A4'] = f"Status: {project.get_status_display() if hasattr(project, 'get_status_display') else project.status}"
    ws['A5'] = f"Date: {sheet['generated_on'].strftime('%m/%d/%Y')}"

    headers = ['Item', 'Concept', 'Invoice', 'Estimated', 'Spent', 'Difference', 'Evidence']
    header_row = 7
    for col, title in enumerate(headers, start=1):
        cell = ws.cell(header_row, col, title)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
        cell.border = thin

    row_index = header_row + 1
    for section in sheet['sections']:
        for index, line in enumerate(section['lines']):
            values = [
                section['item'] if index == 0 else '',
                line['concept'] if line.get('show_concept') else '',
                line['description'],
                float(line['estimated']) if line['estimated'] is not None else None,
                float(line['spent']),
                float(line['difference']) if line['difference'] is not None else None,
                line['evidence_url'] or '',
            ]
            for col, value in enumerate(values, start=1):
                cell = ws.cell(row_index, col, value)
                cell.border = thin
                if col in (4, 5, 6) and value is not None:
                    cell.number_format = money_format
            row_index += 1
        subtotal = [
            '',
            '',
            'Total',
            float(section['estimated']),
            float(section['spent']),
            float(section['difference']),
            '',
        ]
        for col, value in enumerate(subtotal, start=1):
            cell = ws.cell(row_index, col, value)
            cell.font = Font(bold=True)
            cell.fill = section_fill
            cell.border = thin
            if col in (4, 5, 6):
                cell.number_format = money_format
        row_index += 1

    totals = [
        '',
        '',
        'Project total',
        float(sheet['total_estimated']),
        float(sheet['total_spent']),
        float(sheet['total_difference']),
        '',
    ]
    for col, value in enumerate(totals, start=1):
        cell = ws.cell(row_index, col, value)
        cell.font = Font(bold=True)
        cell.fill = total_fill
        cell.border = thin
        if col in (4, 5, 6):
            cell.number_format = money_format

    widths = [28, 42, 32, 16, 16, 16, 28]
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.auto_filter.ref = f'A{header_row}:G{row_index}'
    ws.freeze_panes = 'A8'
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.paperSize = ws.PAPERSIZE_TABLOID
    ws.page_margins.left = 0.4
    ws.page_margins.right = 0.4
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.5
    ws.oddHeader.left.text = f"Real costs — {project.project_name}"
    ws.oddFooter.center.text = "Page &P of &N"
    ws.print_title_rows = '7:7'
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 110

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _cost_sheet_pdf(sheet):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        leftMargin=24,
        rightMargin=24,
        topMargin=28,
        bottomMargin=28,
    )
    styles = getSampleStyleSheet()
    small = styles['Normal'].clone('CostSheetCell')
    small.fontSize = 8
    small.leading = 10
    project = sheet['project']
    story = [
        Paragraph('Production real costs', styles['Title']),
        Paragraph(project.project_name or '', styles['Heading2']),
        Paragraph(
            f"{sheet['customer_name']} · {project.status} · {sheet['generated_on'].strftime('%m/%d/%Y')}",
            styles['Normal'],
        ),
        Spacer(1, 10),
    ]
    header = ['Item', 'Concept', 'Invoice', 'Estimated', 'Spent', 'Difference', 'Evidence']
    data = [header]
    for section in sheet['sections']:
        for index, line in enumerate(section['lines']):
            data.append([
                Paragraph(html.escape(section['item'] or ''), small) if index == 0 else '',
                Paragraph(html.escape(line['concept'] or ''), small) if line.get('show_concept') else '',
                Paragraph(html.escape(line['description'] or ''), small),
                '' if line['estimated'] is None else _money(line['estimated']),
                _money(line['spent']),
                '' if line['difference'] is None else _money(line['difference']),
                Paragraph(html.escape(line['evidence_url'] or ''), small),
            ])
        data.append([
            '',
            '',
            'Total',
            _money(section['estimated']),
            _money(section['spent']),
            _money(section['difference']),
            '',
        ])
    data.append([
        '',
        '',
        'Project total',
        _money(sheet['total_estimated']),
        _money(sheet['total_spent']),
        _money(sheet['total_difference']),
        '',
    ])
    table = Table(data, repeatRows=1, colWidths=[90, 140, 110, 70, 70, 70, 90])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1F4E79')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.25, colors.HexColor('#D0D0D0')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#D1E7DD')),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
    ]))
    story.append(table)
    document.build(story)
    return buffer.getvalue()


@login_required
def setDateInProduction(request, project_id, start_date, end_date):
    try:
        project = get_object_or_404(Project, pk=project_id)
        project.start_date = start_date
        project.end_date = end_date
        project.save()
        return JsonResponse({'status': 'success', 'message': 'Project dates updated successfully'}, status=200)

    except ValidationError as e:
        return JsonResponse({'status': 'error', 'message': f'Validation error: {str(e)}'}, status=400)

    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Error: {str(e)}'}, status=500)
    
@login_required     
def save_gantt_data(request, project_id):
    try:
        project = get_object_or_404(Project, pk=project_id)
        if request.method == 'POST':
            gantt_data = request.body
            gantt_data = json.loads(gantt_data)
            task_project, created = TaskProject.objects.get_or_create(project=project)
            # Guardar tanto las tareas como los links
            gantt_data_to_save = {
                'data': gantt_data['gantt_data']['data'],
                'links': gantt_data['gantt_data']['links'] if 'links' in gantt_data['gantt_data'] else []
            }
            task_project.gantt_data = gantt_data_to_save
            task_project.save()
            return JsonResponse({'status': 'success', 'message': 'Project dates updated successfully'}, status=200)

    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON data'}, status=400)
    
    except KeyError as e:
        return JsonResponse({'status': 'error', 'message': f'Missing key: {str(e)}'}, status=400)
    
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'An error occurred: {str(e)}'}, status=500)

dictItems = {}

@login_required
def save_real_cost_by_items(request, project_id):
    def sum_all_cost_values(obj):
        total = 0
        if isinstance(obj, dict):
            for v in obj.values():
                if isinstance(v, dict):
                    if 'costValue' in v:
                        try:
                            total += float(v['costValue'])
                        except (ValueError, TypeError):
                            pass
                    else:
                        total += sum_all_cost_values(v)
                elif isinstance(v, (int, float)):
                    total += v
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                total += sum_all_cost_values(item)
        return total

    try:
        project = get_object_or_404(Project, pk=project_id)
        if request.method == 'POST':
            locked = _reject_if_real_costs_locked(request.user, project)
            if locked:
                return locked
            costData = request.body
            costData = json.loads(costData)
            realCostData, created = RealCostProject.objects.get_or_create(project=project)
            
            if len(realCostData.items) > 0:
                dictItems = realCostData.items
            else:
                dictItems = {}

            # Copia profunda del estado anterior
            data_before = copy.deepcopy(dictItems)

            concept = costData['concept']
            description = costData['description']
            costValue = costData['costValue']
            item = costData['item']
            url_evidence = costData.get('evidence_url', None)
            if item not in dictItems or not isinstance(dictItems.get(item), dict):
                dictItems[item] = {'subItems': {}, 'total': 0}
            if 'subItems' not in dictItems[item] or not isinstance(dictItems[item]['subItems'], dict):
                dictItems[item]['subItems'] = {}
            if concept not in dictItems[item]['subItems'] or not isinstance(dictItems[item]['subItems'].get(concept), dict):
                dictItems[item]['subItems'][concept] = {}

            bucket = dictItems[item]['subItems'][concept]
            # A new invoice is always added. Reusing the same description must not erase the previous one.
            stored_description = description
            if stored_description in bucket:
                suffix = 2
                while f"{description} ({suffix})" in bucket:
                    suffix += 1
                stored_description = f"{description} ({suffix})"
            bucket[stored_description] = {'costValue': float(costValue)}
            if url_evidence:
                bucket[stored_description]['evidence_url'] = url_evidence
            else:
                bucket[stored_description]['evidence_url'] = None

            dictItems[item]['total'] = sum_all_cost_values(dictItems[item]['subItems'])
            realCostData.items = copy.deepcopy(dictItems)
            realCostData.save()

            # Sumar correctamente todos los costos reales de los items principales
            project.actual_cost = sum(float(item_data.get('total', 0)) for item_data in dictItems.values() if isinstance(item_data, dict))
            project.save()

            # Guardar en el historial
            ProductionChangeLog.objects.create(
                project=project,
                user=request.user,
                action="update_real_cost",
                description=f"Actualización de costos reales para el item {item}",
                data_before=data_before,
                data_after=dictItems
            )
        
            return JsonResponse({'status': 'success', 'message': 'Project dates updated successfully'}, status=200)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON data'}, status=400)

@login_required
@require_POST
def update_real_cost_item(request, project_id):
    """Update an existing real cost sub-item (concept/description/value/evidence)."""
    try:
        project = get_object_or_404(Project, pk=project_id)
        locked = _reject_if_real_costs_locked(request.user, project)
        if locked:
            return locked
        payload = json.loads(request.body)

        item_key = payload.get('item')
        original_concept = payload.get('original_concept')
        original_description = payload.get('original_description')
        new_concept = payload.get('concept', original_concept)
        new_description = payload.get('description', original_description)
        new_cost_value = payload.get('costValue')
        new_evidence_url = payload.get('evidence_url') if 'evidence_url' in payload else None

        if not all([item_key, original_concept, original_description]):
            return JsonResponse({'status': 'error', 'message': 'Missing required fields'}, status=400)

        real_cost, _ = RealCostProject.objects.get_or_create(project=project)
        data = real_cost.items or {}
        if item_key not in data or 'subItems' not in data[item_key]:
            return JsonResponse({'status': 'error', 'message': 'Item not found'}, status=404)

        sub_items = data[item_key]['subItems']
        if original_concept not in sub_items or original_description not in sub_items[original_concept]:
            return JsonResponse({'status': 'error', 'message': 'Sub-item not found'}, status=404)

        data_before = copy.deepcopy(data)

        # Extract existing record
        record = sub_items[original_concept][original_description]

        # If concept/description changed, move the record
        target_concept = new_concept
        target_description = new_description
        if original_concept != target_concept or original_description != target_description:
            # Ensure target concept container exists
            if target_concept not in sub_items:
                sub_items[target_concept] = {}
            sub_items[target_concept][target_description] = record
            # Remove old entry
            del sub_items[original_concept][original_description]
            if len(sub_items[original_concept]) == 0:
                del sub_items[original_concept]
        else:
            # Keep reference to same record
            pass

        # Update fields
        if new_cost_value is not None:
            try:
                record['costValue'] = float(new_cost_value)
            except (TypeError, ValueError):
                return JsonResponse({'status': 'error', 'message': 'Invalid cost value'}, status=400)
        if new_evidence_url is not None:
            record['evidence_url'] = new_evidence_url

        # Recalculate totals
        def sum_all_cost_values(obj):
            total = 0
            if isinstance(obj, dict):
                for v in obj.values():
                    if isinstance(v, dict):
                        if 'costValue' in v:
                            try:
                                total += float(v['costValue'])
                            except (ValueError, TypeError):
                                pass
                        else:
                            total += sum_all_cost_values(v)
                    elif isinstance(v, (int, float)):
                        total += v
            return total

        data[item_key]['total'] = sum_all_cost_values(data[item_key]['subItems'])
        real_cost.items = data
        real_cost.save()

        project.actual_cost = sum(float(item_data.get('total', 0)) for item_data in data.values() if isinstance(item_data, dict))
        project.save()

        ProductionChangeLog.objects.create(
            project=project,
            user=request.user,
            action="edit_real_cost",
            description=f"Edición de costo real en item {item_key}",
            data_before=data_before,
            data_after=data,
        )

        return JsonResponse({'status': 'success'})
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON data'}, status=400)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)

@login_required
@require_POST
def delete_real_cost_item(request, project_id):
    """Delete an existing real cost sub-item by item/concept/description."""
    try:
        project = get_object_or_404(Project, pk=project_id)
        locked = _reject_if_real_costs_locked(request.user, project)
        if locked:
            return locked
        payload = json.loads(request.body)
        item_key = payload.get('item')
        concept = payload.get('concept')
        description = payload.get('description')

        if not all([item_key, concept, description]):
            return JsonResponse({'status': 'error', 'message': 'Missing required fields'}, status=400)

        real_cost, _ = RealCostProject.objects.get_or_create(project=project)
        data = real_cost.items or {}
        if item_key not in data or 'subItems' not in data[item_key]:
            return JsonResponse({'status': 'error', 'message': 'Item not found'}, status=404)

        sub_items = data[item_key]['subItems']
        if concept not in sub_items or description not in sub_items[concept]:
            return JsonResponse({'status': 'error', 'message': 'Sub-item not found'}, status=404)

        data_before = copy.deepcopy(data)

        # Delete the entry
        del sub_items[concept][description]
        if len(sub_items[concept]) == 0:
            del sub_items[concept]
        if len(sub_items) == 0:
            # remove whole item if empty
            del data[item_key]
        else:
            # Recalculate total for the item
            def sum_all_cost_values(obj):
                total = 0
                if isinstance(obj, dict):
                    for v in obj.values():
                        if isinstance(v, dict):
                            if 'costValue' in v:
                                try:
                                    total += float(v['costValue'])
                                except (ValueError, TypeError):
                                    pass
                            else:
                                total += sum_all_cost_values(v)
                        elif isinstance(v, (int, float)):
                            total += v
                return total
            if item_key in data:
                data[item_key]['total'] = sum_all_cost_values(sub_items)

        real_cost.items = data
        real_cost.save()

        project.actual_cost = sum(float(item_data.get('total', 0)) for item_data in data.values() if isinstance(item_data, dict))
        project.save()

        ProductionChangeLog.objects.create(
            project=project,
            user=request.user,
            action="delete_real_cost",
            description=f"Eliminación de costo real en item {item_key}",
            data_before=data_before,
            data_after=data,
        )

        return JsonResponse({'status': 'success'})
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON data'}, status=400)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)

def calculate_project_progress(tasks):
    total_progress = 0
    total_duration = 0

    for task in tasks:
        progress = task.get('progress', 0) or 0
        duration = task.get('duration', 0) or 0

        # Si duration es 0 o no existe, intenta calcularlo a partir de las fechas
        if (not duration or duration == 0) and task.get('start_date') and task.get('end_date'):
            try:
                start = task['start_date']
                end = task['end_date']
                if isinstance(start, str):
                    try:
                        start = datetime.fromisoformat(start)
                    except ValueError:
                        start = datetime.strptime(start[:10], '%Y-%m-%d')
                if isinstance(end, str):
                    try:
                        end = datetime.fromisoformat(end)
                    except ValueError:
                        end = datetime.strptime(end[:10], '%Y-%m-%d')
                duration = (end - start).days or 1  # Al menos 1 día
            except Exception as e:
                duration = 0

        try:
            progress = float(progress)
        except (TypeError, ValueError):
            progress = 0
        try:
            duration = float(duration)
        except (TypeError, ValueError):
            duration = 0

        if duration > 0:
            weighted_progress = progress * duration
            total_progress += weighted_progress
            total_duration += duration

    if total_duration == 0:
        return 0

    return total_progress / total_duration

@login_required
def update_project_production(request, project_id):
    if request.method == 'POST':
        try:
            project = get_object_or_404(Project, pk=project_id)
            # Get form data
            start_date = request.POST.get('start_date')
            end_date = request.POST.get('end_date')
            accounting_manager_id = request.POST.get('accounting_manager_id')
            project_manager_id = request.POST.get('project_manager_id')
            sales_advisor_id = request.POST.get('sales_advisor_id')

            from .projects_views import manager_needs_reassign

            # Validate required fields
            errors = []
            
            if not start_date:
                errors.append('Start date is required')
            if not end_date:
                errors.append('End date is required')
            
            # Only validate managers if they are not already assigned (or need reassignment)
            if manager_needs_reassign(project.sales_advisor) and not sales_advisor_id:
                errors.append('Sales manager is required')
            if manager_needs_reassign(project.accounting_manager) and not accounting_manager_id:
                errors.append('Accounting manager is required')
            if manager_needs_reassign(project.project_manager) and not project_manager_id:
                errors.append('Project manager is required')
            
            if errors:
                return JsonResponse({
                    'status': 'error',
                    'message': '; '.join(errors)
                }, status=400)
            
            # Validate date logic
            if start_date and end_date:
                start_date_obj = datetime.strptime(start_date, '%Y-%m-%d').date()
                end_date_obj = datetime.strptime(end_date, '%Y-%m-%d').date()
                
                if end_date_obj <= start_date_obj:
                    return JsonResponse({
                        'status': 'error',
                        'message': 'End date must be after start date'
                    }, status=400)
            
            # Update project fields
            if start_date:
                project.start_date = start_date
            if end_date:
                project.end_date = end_date
            if sales_advisor_id:
                sales_advisor = get_object_or_404(User, id=sales_advisor_id, is_active=True)
                project.sales_advisor = sales_advisor
            if accounting_manager_id:
                accounting_manager = get_object_or_404(User, id=accounting_manager_id, is_active=True)
                project.accounting_manager = accounting_manager
                create_manager_assignment_notification(project, accounting_manager, 'accounting', request.user)
            if project_manager_id:
                project_manager = get_object_or_404(User, id=project_manager_id, is_active=True)
                project.project_manager = project_manager
                create_manager_assignment_notification(project, project_manager, 'production', request.user)
            # Save the project
            project.save()

            # Log the update
            log_project_history(request, project, 'UPDATE', 'Project production settings updated')
            
            return JsonResponse({
                'status': 'success',
                'message': 'Project updated successfully'
            })
            
        except User.DoesNotExist:
            return JsonResponse({
                'status': 'error',
                'message': 'Invalid manager ID provided'
            }, status=400)
        except Exception as e:
            return JsonResponse({
                'status': 'error',
                'message': f'Error updating project: {str(e)}'
            }, status=500)
    else:
        return JsonResponse({
            'status': 'error',
            'message': 'Invalid request method'
        }, status=405)

@csrf_exempt
@require_POST
@login_required
def request_cost_by_pm(request, project_id):
    project = Project.objects.get(id=project_id)
    if request.user == project.project_manager:
        if not project.production_funding_request:
            # Obtener el tipo de cost request del request
            data = json.loads(request.body)
            cost_request_type = data.get('cost_request_type')
            
            funding_request = ProductionFundingRequest.objects.create(
                project=project, 
                requested_by=request.user,
                cost_request_type=cost_request_type
            )
            project.production_funding_request = funding_request
            project.save()
            # Notifica al accounting_manager
            Notification.objects.create(
                recipient=project.accounting_manager,
                sender=request.user,
                notification_type='project_update',
                project=project,
                message=f"{request.user.first_name} {request.user.last_name} request a cost request ({cost_request_type}) for the project {project.project_name}."
            )
            return JsonResponse({'status': 'ok'})
        else:
            return JsonResponse({'status': 'already_requested'})
    return JsonResponse({'status': 'forbidden'}, status=403)

@require_POST
@login_required
def assign_cost_by_accounting(request, project_id):
    project = get_object_or_404(Project, pk=project_id)
    is_accounting_manager = project.accounting_manager and request.user == project.accounting_manager
    if not (is_accounting_manager or user_is_admin(request.user)):
        return JsonResponse({'status': 'forbidden', 'message': 'You are not authorized to perform this action.'}, status=403)

    tipo = request.POST.get('tipo')
    if tipo not in ('GLOBAL COST REQUEST', 'ITEM COST REQUEST'):
        return JsonResponse({'status': 'error', 'message': 'Invalid cost request type.'}, status=400)

    project.accounting_cost_request = tipo
    project.evidence_required = False
    project.save(update_fields=['accounting_cost_request', 'evidence_required'])
    if project.accounting_manager:
        Notification.objects.create(
            recipient=project.project_manager,
            sender=request.user,
            notification_type='project_update',
            project=project,
            message=f"{request.user.first_name} {request.user.last_name} assigned the type of cost request: {tipo} for the project {project.project_name}."
        )
    log_project_history(request, project, 'UPDATE', f'Cost request type assigned: {tipo}')
    return JsonResponse({'status': 'ok'})

@login_required
@require_POST
def close_production(request, project_id):
    """
    Close production for a project and change status to pending_payment
    """
    try:
        project = get_object_or_404(Project, pk=project_id)
        
        if not user_may_close_production(request.user, project):
            return JsonResponse({
                'status': 'error',
                'message': 'You are not authorized to close production for this project.'
            }, status=403)
        
        # Check if production is already closed
        if project.production_closed:
            return JsonResponse({
                'status': 'error',
                'message': 'Production is already closed for this project.'
            }, status=400)
        
        # Update project status and production closed fields
        project.status = Project.STATUS_PENDING_PAYMENT
        project.production_closed = True
        project.production_closed_date = timezone.now()
        project.allow_post_close_real_costs = False
        project.save()
        
        # Log the production closure
        log_project_history(request, project, 'CLOSE_PRODUCTION', 
                           f'Production closed by {request.user.get_full_name() or request.user.username}')
        
        return JsonResponse({
            'status': 'success',
            'message': 'Production closed successfully. Project status changed to Pending Payment.',
            'closed_date': project.production_closed_date.strftime('%Y-%m-%d %H:%M')
        })
        
    except Exception as e:
        return JsonResponse({
            'status': 'error',
            'message': f'Error closing production: {str(e)}'
        }, status=500)


@login_required
@require_POST
def toggle_post_close_real_costs(request, project_id):
    """Accounting-only unlock to add real costs after production is closed."""
    project = get_object_or_404(Project, pk=project_id)
    if not user_may_unlock_post_close_costs(request.user, project):
        return JsonResponse({
            'status': 'error',
            'message': 'Only a super admin or the accounting manager can enable expenses after close.',
        }, status=403)
    if not project.production_closed:
        return JsonResponse({
            'status': 'error',
            'message': 'Production is still open. Close production first.',
        }, status=400)

    enabled = request.POST.get('enabled')
    if enabled is None and request.body:
        try:
            payload = json.loads(request.body)
            enabled = payload.get('enabled')
        except Exception:
            enabled = None

    if isinstance(enabled, str):
        enabled = enabled.lower() in ('1', 'true', 'yes', 'on')
    elif enabled is None:
        enabled = not bool(project.allow_post_close_real_costs)
    else:
        enabled = bool(enabled)

    project.allow_post_close_real_costs = enabled
    project.save(update_fields=['allow_post_close_real_costs'])
    log_project_history(
        request,
        project,
        'UPDATE',
        f'Post-close real costs {"enabled" if enabled else "disabled"} by {request.user.get_full_name() or request.user.username}',
    )
    return JsonResponse({
        'status': 'ok',
        'enabled': enabled,
        'message': 'Adding expenses is now enabled.' if enabled else 'Adding expenses is now locked.',
    })



