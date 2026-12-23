import json
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from customer.models import Project, RealCostProject
from customer.views.production_views import _concept_id, _invoice_pairs, _parse_money

from ..models import ProjectCostLineTag
from .utils_gets import _user_is_admin


def _spent_invoices(items):
    if not isinstance(items, dict):
        return
    for item_name, payload in items.items():
        if not isinstance(payload, dict):
            continue
        subitems = payload.get('subItems') if isinstance(payload.get('subItems'), dict) else {}
        if subitems:
            for concept, bucket in subitems.items():
                for description, data in _invoice_pairs(bucket):
                    spent = _parse_money(data.get('costValue') if isinstance(data, dict) else 0)
                    if spent:
                        yield item_name, str(concept), description, spent, data
            continue
        for description, data in _invoice_pairs(payload.get('subItems') or payload):
            spent = _parse_money(data.get('costValue') if isinstance(data, dict) else 0)
            if spent:
                yield item_name, '', description, spent, data


def _visible_costs(user):
    costs = RealCostProject.objects.select_related('project', 'project__customer')
    if not _user_is_admin(user):
        costs = costs.filter(project__accounting_manager=user)
    return costs


def _can_see_project(user, project):
    if _user_is_admin(user):
        return True
    return project.accounting_manager_id == user.pk


def _parse_filter_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        return None


def _line_key(project_id, item, concept, description):
    return (project_id, item or '', concept or '', description or '')


def _money(value):
    return f'{_parse_money(value):.2f}'


def build_project_cost_groups(user, query='', date_from=None, date_to=None, tag=''):
    costs = list(_visible_costs(user))
    project_ids = [cost.project_id for cost in costs]
    tags_by_line = {}
    tag_names = set()
    tag_rows = ProjectCostLineTag.objects.filter(project_id__in=project_ids).order_by('name')
    for row in tag_rows:
        key = _line_key(row.project_id, row.item, row.concept, row.description)
        tags_by_line.setdefault(key, []).append(row.name)
        tag_names.add(row.name)

    needle = (query or '').strip().casefold()
    tag_filter = (tag or '').strip().casefold()
    groups = []
    total = Decimal('0')

    for real_cost in costs:
        project = real_cost.project
        if date_from or date_to:
            if project.start_date is None:
                continue
            if date_from and project.start_date < date_from:
                continue
            if date_to and project.start_date > date_to:
                continue
        customer = project.customer
        customer_name = ''
        if customer is not None:
            customer_name = customer.get_full_name() if hasattr(customer, 'get_full_name') else str(customer)
        lines = []
        group_spent = Decimal('0')
        for item_name, concept, description, spent, data in _spent_invoices(real_cost.items):
            key = _line_key(project.id, item_name, concept, description or '')
            line_tags = tags_by_line.get(key, [])
            concept_code = _concept_id(concept)
            haystack = ' '.join([
                project.project_name or '',
                customer_name,
                item_name or '',
                concept or '',
                concept_code,
                description or '',
            ]).casefold()
            if needle and needle not in haystack:
                continue
            if tag_filter and tag_filter not in [name.casefold() for name in line_tags]:
                continue
            group_spent += spent
            lines.append({
                'item': item_name,
                'concept_id': concept_code,
                'concept': concept,
                'description': description or '',
                'spent': _money(spent),
                'evidence_url': (data.get('evidence_url') if isinstance(data, dict) else None) or '',
                'tags': line_tags,
            })
        if not lines:
            continue
        lines.sort(key=lambda line: (line['item'].lower(), line['concept'].lower(), line['description'].lower()))
        total += group_spent
        groups.append({
            'project_id': project.id,
            'project_name': project.project_name or '',
            'status': project.get_status_display(),
            'customer_name': customer_name,
            'start_date': project.start_date.strftime('%m/%d/%Y') if project.start_date else '',
            'start_sort': project.start_date or date.max,
            'spent': _money(group_spent),
            'lines': lines,
        })

    groups.sort(key=lambda group: (group['start_sort'] == date.max, group['start_sort'], group['project_name'].lower()))
    for group in groups:
        group.pop('start_sort', None)
    return groups, _money(total), sorted(tag_names, key=str.casefold)


def _read_tag_payload(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return None, JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    project = get_object_or_404(Project, pk=payload.get('project_id'))
    if not _can_see_project(request.user, project):
        return None, JsonResponse({'status': 'error', 'message': 'Not allowed'}, status=403)
    name = (payload.get('name') or '').strip()
    if not name:
        return None, JsonResponse({'status': 'error', 'message': 'Tag is required'}, status=400)
    return {
        'project': project,
        'item': (payload.get('item') or '')[:500],
        'concept': (payload.get('concept') or '')[:800],
        'description': (payload.get('description') or '')[:800],
        'name': name[:80],
    }, None


def _tags_for_line(project, item, concept, description):
    return list(
        ProjectCostLineTag.objects.filter(
            project=project,
            item=item,
            concept=concept,
            description=description,
        ).order_by('name').values_list('name', flat=True)
    )


@login_required
def project_costs(request):
    return render(request, 'core/accounting_project_costs.html', {
        'view': 'project_costs',
    })


@login_required
@require_GET
def project_costs_data(request):
    groups, total, tag_names = build_project_cost_groups(
        request.user,
        query=request.GET.get('q', ''),
        date_from=_parse_filter_date(request.GET.get('date_from')),
        date_to=_parse_filter_date(request.GET.get('date_to')),
        tag=request.GET.get('tag', ''),
    )
    return JsonResponse({
        'groups': groups,
        'total_spent': total,
        'tag_names': tag_names,
    })


@login_required
@require_POST
def project_cost_tag_add(request):
    payload, error = _read_tag_payload(request)
    if error:
        return error
    try:
        ProjectCostLineTag.objects.get_or_create(
            project=payload['project'],
            item=payload['item'],
            concept=payload['concept'],
            description=payload['description'],
            name=payload['name'],
            defaults={'created_by': request.user},
        )
    except IntegrityError:
        pass
    return JsonResponse({
        'status': 'ok',
        'tags': _tags_for_line(
            payload['project'], payload['item'], payload['concept'], payload['description']
        ),
    })


@login_required
@require_POST
def project_cost_tag_remove(request):
    payload, error = _read_tag_payload(request)
    if error:
        return error
    ProjectCostLineTag.objects.filter(
        project=payload['project'],
        item=payload['item'],
        concept=payload['concept'],
        description=payload['description'],
        name=payload['name'],
    ).delete()
    return JsonResponse({
        'status': 'ok',
        'tags': _tags_for_line(
            payload['project'], payload['item'], payload['concept'], payload['description']
        ),
    })


def _filtered_groups(request):
    return build_project_cost_groups(
        request.user,
        query=request.GET.get('q', ''),
        date_from=_parse_filter_date(request.GET.get('date_from')),
        date_to=_parse_filter_date(request.GET.get('date_to')),
        tag=request.GET.get('tag', ''),
    )


@login_required
@require_GET
def project_costs_xlsx(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
    from openpyxl.utils import get_column_letter

    groups, total, _tag_names = _filtered_groups(request)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Project costs'
    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='243044')
    group_fill = PatternFill('solid', fgColor='F4F6F8')
    total_fill = PatternFill('solid', fgColor='EEF6F1')
    thin = Border(
        left=Side(style='thin', color='E1E6EC'),
        right=Side(style='thin', color='E1E6EC'),
        top=Side(style='thin', color='E1E6EC'),
        bottom=Side(style='thin', color='E1E6EC'),
    )
    headers = ['Start date', 'Project', 'Customer', 'Item', 'ID', 'Concept', 'Invoice', 'Spent', 'Evidence', 'Tags']
    for col, title in enumerate(headers, start=1):
        cell = sheet.cell(1, col, title)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
        cell.border = thin

    row_index = 2
    for group in groups:
        group_values = [
            group['start_date'],
            group['project_name'] + ('\n' + group['status'] if group.get('status') else ''),
            group['customer_name'],
            '',
            '',
            '',
            f"{len(group['lines'])} invoices",
            float(group['spent']),
            '',
            '',
        ]
        for col, value in enumerate(group_values, start=1):
            cell = sheet.cell(row_index, col, value)
            cell.font = Font(bold=True)
            cell.fill = group_fill
            cell.border = thin
            cell.alignment = Alignment(wrap_text=True, vertical='center')
            if col == 8:
                cell.number_format = '"$"#,##0.00'
        row_index += 1
        for line in group['lines']:
            values = [
                '',
                group['project_name'],
                group['customer_name'],
                line['item'],
                line['concept_id'],
                line['concept'],
                line['description'],
                float(line['spent']),
                line['evidence_url'],
                ', '.join(line['tags']),
            ]
            for col, value in enumerate(values, start=1):
                cell = sheet.cell(row_index, col, value)
                cell.border = thin
                if col == 8:
                    cell.number_format = '"$"#,##0.00'
            row_index += 1

    total_values = ['', '', '', '', '', '', 'Total spent', float(total), '', '']
    for col, value in enumerate(total_values, start=1):
        cell = sheet.cell(row_index, col, value)
        cell.font = Font(bold=True)
        cell.fill = total_fill
        cell.border = thin
        if col == 8:
            cell.number_format = '"$"#,##0.00'

    for index, width in enumerate([14, 32, 24, 22, 10, 42, 28, 14, 28, 24], start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = f'A1:J{row_index}'

    buffer = BytesIO()
    workbook.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="project-costs.xlsx"'
    return response
