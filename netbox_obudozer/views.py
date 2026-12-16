"""
Views (представления) плагина netbox_obudozer

Содержит функцию синхронизации с vCenter и полный CRUD для услуг OBU.
"""
from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.http import JsonResponse
from django.db.models import Count, Q, Sum
from django.views.decorators.http import require_POST

from netbox.views.generic import (
    ObjectListView,
    ObjectView,
    ObjectEditView,
    ObjectDeleteView,
    BulkEditView,
    BulkDeleteView,
)
from utilities.views import register_model_view

from .sync import get_sync_overview
from .glpi import missing_glpi_settings
from .jobs import GLPISyncJob, VCenterSyncJob
from .models import ObuServices, NginxDomain, OperatingSystem
from .tables import ObuServicesTable, NginxDomainTable, OperatingSystemTable
from .forms import ObuServicesForm, ObuServicesBulkEditForm, NginxDomainForm, NginxDomainFilterForm, OperatingSystemForm, OperatingSystemFilterForm
from .filtersets import ObuServicesFilterSet, NginxDomainFilterSet, OperatingSystemFilterSet


@permission_required('netbox_obudozer.view_vcentersyncaccess')
def sync_vcenter_view(request):
    """
    View для запуска синхронизации со всеми настроенными vCenter.

    GET: Отображает статус синхронизации по каждому vCenter
    POST: Ставит задачу синхронизации в очередь и возвращает JSON с job_id

    Args:
        request: HTTP request объект

    Returns:
        HttpResponse или JsonResponse
    """
    if request.method == 'POST':
        try:
            # Ставим задачу в очередь
            job = VCenterSyncJob.enqueue()

            # Возвращаем JSON с ID задачи
            return JsonResponse({
                'success': True,
                'job_id': job.pk,
                'message': f'Задача синхронизации #{job.pk} поставлена в очередь'
            })

        except Exception as e:
            # Критическая ошибка постановки в очередь
            return JsonResponse({
                'success': False,
                'error': str(e)
            }, status=500)

    # GET запрос - показываем статус синхронизации по каждому vCenter
    return render(request, 'netbox_obudozer/sync_status.html', {
        'overview': get_sync_overview(),
        'glpi_missing': missing_glpi_settings(),
        'glpi_job': GLPISyncJob.get_jobs().order_by('-pk').first(),
    })


@permission_required('netbox_obudozer.view_vcentersyncaccess')
@require_POST
def sync_glpi_view(request):
    missing = missing_glpi_settings()
    if missing:
        messages.error(request, f'В PLUGINS_CONFIG укажите {", ".join(missing)}')
    else:
        job = GLPISyncJob.enqueue_once(user=request.user, job_timeout=3600)
        messages.info(request, f'Задача синхронизации GLPI #{job.pk}')

    return redirect('plugins:netbox_obudozer:sync_vcenter')


@permission_required('virtualization.view_virtualmachine')
def sync_services_cf_view(request):
    """
    View для синхронизации custom field obu_services и tenant.

    Обновляет custom field 'obu_services' и tenant для всех VM с привязанными сервисами.
    Используется для первичной инициализации после деплоя или ресинхронизации.

    POST: Выполняет синхронизацию и возвращает JSON с результатом

    Args:
        request: HTTP request объект

    Returns:
        JsonResponse с результатом синхронизации
    """
    if request.method == 'POST':
        try:
            from virtualization.models import VirtualMachine
            from .models import ServiceVMAssignment, ObuServices

            # Собираем ID всех VM, у которых есть assignments
            vms_with_services_ids = set(
                ServiceVMAssignment.objects.values_list('virtual_machine_id', flat=True).distinct()
            )

            updated_cf = 0
            updated_tenant = 0
            updated_flag = 0

            # Обновляем VM с сервисами
            vms_with = VirtualMachine.objects.filter(id__in=vms_with_services_ids)
            for vm in vms_with:
                service_ids = list(
                    vm.service_assignments.values_list('service_id', flat=True)
                    .order_by('service_id')
                )
                vm.custom_field_data['obu_services'] = service_ids
                vm.custom_field_data['has_obu_services'] = True
                updated_cf += 1
                updated_flag += 1

                first_service_with_tenant = (
                    vm.service_assignments
                    .filter(service__tenant__isnull=False)
                    .select_related('service__tenant')
                    .first()
                )
                if first_service_with_tenant:
                    vm.tenant = first_service_with_tenant.service.tenant
                    updated_tenant += 1
                else:
                    vm.tenant = None

                first_service_with_role = (
                    vm.service_assignments
                    .filter(service__vm_role__isnull=False)
                    .select_related('service__vm_role')
                    .first()
                )
                if first_service_with_role:
                    vm.role = first_service_with_role.service.vm_role
                else:
                    vm.role = None

                vm.save()

            # Сбрасываем has_obu_services у VM без сервисов
            vms_without = VirtualMachine.objects.exclude(id__in=vms_with_services_ids)
            for vm in vms_without:
                vm.custom_field_data['has_obu_services'] = False
                vm.save()
                updated_flag += 1

            return JsonResponse({
                'success': True,
                'updated_cf': updated_cf,
                'updated_tenant': updated_tenant,
                'updated_flag': updated_flag,
                'message': (
                    f'Обновлено: {updated_cf} VM с obu_services, '
                    f'{updated_tenant} VM с tenant, '
                    f'{updated_flag} VM с флагом has_obu_services'
                )
            })

        except Exception as e:
            return JsonResponse({
                'success': False,
                'error': str(e)
            }, status=500)

    # GET не поддерживается
    return JsonResponse({'error': 'Method not allowed'}, status=405)


@permission_required('netbox_obudozer.view_vcentersyncaccess')
def recalc_problems_view(request):
    """POST: пересчитывает проблемы всех ВМ и услуг (CF vm_problems, service_problems), возвращает JSON."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        from .problems import recalc_all_problems

        stats = recalc_all_problems()
        vm, service = stats['vm'], stats['service']
        return JsonResponse({
            'success': True,
            'message': (
                f"ВМ: с проблемами {vm['with_problems']} из {vm['total']}, изменено {vm['updated']}. "
                f"Услуги: с проблемами {service['with_problems']} из {service['total']}, "
                f"изменено {service['updated']}."
            ),
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@permission_required('netbox_obudozer.view_vcentersyncaccess')
def test_gitlab_connection_view(request):
    """
    Проверка подключения к GitLab. POST → результат через messages → redirect обратно.
    Поддерживает несколько репозиториев через gitlab_projects (список).
    """
    if request.method == 'POST':
        try:
            from django.conf import settings
            import requests as req

            config = settings.PLUGINS_CONFIG.get('netbox_obudozer', {})
            gitlab_url = config.get('gitlab_url', '').rstrip('/')
            gitlab_token = config.get('gitlab_token', '')
            gitlab_projects = config.get('gitlab_projects', [])
            verify_ssl = config.get('gitlab_verify_ssl', True)

            if not gitlab_url:
                messages.error(request, 'GitLab: gitlab_url не настроен в PLUGINS_CONFIG')
                return redirect('plugins:netbox_obudozer:sync_vcenter')
            if not gitlab_token:
                messages.error(request, 'GitLab: gitlab_token не настроен в PLUGINS_CONFIG')
                return redirect('plugins:netbox_obudozer:sync_vcenter')

            headers = {'PRIVATE-TOKEN': gitlab_token}
            kwargs = {'headers': headers, 'timeout': 10, 'verify': verify_ssl}

            # Проверяем сам токен
            token_resp = req.get(f'{gitlab_url}/api/v4/personal_access_tokens/self', **kwargs)
            if token_resp.status_code == 401:
                messages.error(request, 'GitLab: неверный токен (HTTP 401 Unauthorized)')
                return redirect('plugins:netbox_obudozer:sync_vcenter')
            if token_resp.status_code == 200:
                token_name = token_resp.json().get('name', '?')
                messages.success(request, f'GitLab: токен «{token_name}» действителен')
            else:
                messages.warning(request, f'GitLab: токен принят, но /personal_access_tokens/self вернул HTTP {token_resp.status_code}')

            if not gitlab_projects:
                messages.warning(request, 'GitLab: gitlab_projects не настроен в PLUGINS_CONFIG')
                return redirect('plugins:netbox_obudozer:sync_vcenter')

            # Проверяем каждый репозиторий
            for project_id in gitlab_projects:
                project_id_encoded = str(project_id).replace('/', '%2F')
                proj_resp = req.get(f'{gitlab_url}/api/v4/projects/{project_id_encoded}', **kwargs)

                if proj_resp.status_code != 200:
                    messages.error(request, f'GitLab [{project_id}]: недоступен (HTTP {proj_resp.status_code})')
                    continue

                p = proj_resp.json()
                last_activity = (p.get('last_activity_at', '') or '')[:10]
                messages.success(request, (
                    f'GitLab [{p["name_with_namespace"]}]: '
                    f'ветка: {p.get("default_branch", "?")} | '
                    f'последняя активность: {last_activity}'
                ))

        except Exception as e:
            messages.error(request, f'GitLab: {e}')

    return redirect('plugins:netbox_obudozer:sync_vcenter')


@permission_required('netbox_obudozer.view_vcentersyncaccess')
def gitlab_debug_view(request):
    """
    Отладочная страница: загружает .conf файлы из GitLab, парсит их и
    показывает результат по каждому файлу без сохранения в БД.
    """
    results_by_file = None
    project_reports = None
    domain_table = None
    stats = None
    error = None

    if request.method == 'POST':
        try:
            from collections import defaultdict
            from .gitlab_client import fetch_nginx_configs
            from .nginx_parser import parse_configs

            configs_raw, project_reports = fetch_nginx_configs()
            resolutions = parse_configs(configs_raw)

            from django.conf import settings as _settings
            waf_ips = set(_settings.PLUGINS_CONFIG.get('netbox_obudozer', {}).get('waf_ips', []))

            # Обогащаем каждый результат: строим targets_display для каждого backend
            processed = []
            for r in resolutions:
                targets_display = []
                for t in r.targets:
                    chain_parts = list(t.chain)
                    if t.ip:
                        ip_str = t.ip
                        if t.port:
                            ip_str += f':{t.port}'
                        chain_parts.append(ip_str)
                        status = 'chained' if len(t.chain) > 1 else 'direct'
                    elif t.is_loop:
                        status = 'loop'
                    elif t.upstream_name:
                        chain_parts.append(f'[upstream: {t.upstream_name}]')
                        status = 'upstream'
                    else:
                        chain_parts.append('[не разрешён]')
                        status = 'unresolved'
                    targets_display.append({
                        'chain_display': ' → '.join(chain_parts),
                        'status': status,
                    })

                is_waf = bool(waf_ips) and any(t.ip in waf_ips for t in r.targets if t.ip)

                processed.append({
                    'domain': r.domain,
                    'aliases': r.aliases,
                    'targets': targets_display,
                    'is_waf': is_waf,
                    'source_file': r.source_file,
                    'source_project': r.source_project,
                })

            # Группируем по проекту → список файлов → список доменов
            by_project = defaultdict(lambda: defaultdict(list))
            for item in processed:
                by_project[item['source_project']][item['source_file']].append(item)

            # Преобразуем в список для удобства итерации в шаблоне
            results_by_file = [
                {
                    'project': project,
                    'files': [
                        {'path': file_path, 'domains': domains}
                        for file_path, domains in sorted(files.items())
                    ],
                }
                for project, files in sorted(by_project.items())
            ]

            unique_domains = {r.domain for r in resolutions}
            stats = {
                'total_files': len(configs_raw),
                'total_domains': len(unique_domains),
                'resolved': sum(
                    1 for d in unique_domains
                    if any(t.ip for r in resolutions if r.domain == d for t in r.targets)
                ),
                'upstream': sum(
                    1 for d in unique_domains
                    if not any(t.ip for r in resolutions if r.domain == d for t in r.targets)
                    and any(t.upstream_name for r in resolutions if r.domain == d for t in r.targets)
                ),
                'unresolved': sum(
                    1 for d in unique_domains
                    if not any(
                        t.ip or t.upstream_name
                        for r in resolutions if r.domain == d
                        for t in r.targets
                    )
                ),
            }

            # Агрегация по доменному имени: один домен — все вхождения по файлам
            domain_rows = {}
            for item in processed:
                domain = item['domain']
                if domain not in domain_rows:
                    domain_rows[domain] = {'domain': domain, 'occurrences': [], 'is_waf': False}
                domain_rows[domain]['occurrences'].append({
                    'source_file': item['source_file'],
                    'source_project': item['source_project'],
                    'targets': item['targets'],
                })
                if item['is_waf']:
                    domain_rows[domain]['is_waf'] = True
            domain_table = sorted(domain_rows.values(), key=lambda x: x['domain'])

        except Exception as e:
            import traceback
            error = f'{e}\n\n{traceback.format_exc()}'

    return render(request, 'netbox_obudozer/gitlab_debug.html', {
        'results_by_file': results_by_file,
        'project_reports': project_reports,
        'domain_table': domain_table,
        'stats': stats,
        'error': error,
    })


@register_model_view(ObuServices, 'list', detail=False)
class ObuServicesListView(ObjectListView):
    """
    Представление для отображения списка услуг OBU.

    ObjectListView автоматически предоставляет:
    - Пагинацию
    - Сортировку
    - Базовый поиск (если определен filterset)
    - Экспорт данных
    - Кнопки действий (Create, Edit, Delete, BulkEdit, BulkDelete)
    """
    queryset = ObuServices.objects.annotate(
        vm_count=Count('vm_assignments')
    )
    table = ObuServicesTable
    filterset = ObuServicesFilterSet


@register_model_view(ObuServices)
class ObuServicesDetailView(ObjectView):
    """
    Представление для просмотра деталей услуги OBU.

    Отображает полную информацию о конкретной услуге,
    включая пользовательские поля и теги.
    """
    queryset = ObuServices.objects.all()

    def get_extra_context(self, request, instance):
        from virtualization.models import VirtualMachine
        from .models import ServiceVMAssignment
        from .problems import VM_TARGET
        from .resources import vm_resources

        vm_ids = ServiceVMAssignment.objects.filter(service=instance).values_list('virtual_machine_id', flat=True)
        context = vm_resources(VirtualMachine.objects.filter(id__in=vm_ids))

        # Строки таблицы ВМ с бейджами проблем каждой ВМ (из CF vm_problems)
        assignments = instance.vm_assignments.select_related('virtual_machine__cluster')
        context['vm_rows'] = [
            {
                'assignment': a,
                'vm': a.virtual_machine,
                'problems': VM_TARGET.badges(a.virtual_machine.custom_field_data.get(VM_TARGET.field)),
            }
            for a in assignments
        ]
        return context


@register_model_view(ObuServices, 'add', detail=False)
@register_model_view(ObuServices, 'edit')
class ObuServicesEditView(ObjectEditView):
    """
    Представление для создания и редактирования услуг OBU.

    Используется как для создания новых услуг (add), так и для редактирования
    существующих (edit). NetBox автоматически определяет режим по наличию pk.
    """
    queryset = ObuServices.objects.all()
    form = ObuServicesForm


@register_model_view(ObuServices, 'delete')
class ObuServicesDeleteView(ObjectDeleteView):
    """
    Представление для удаления услуги OBU.

    Запрашивает подтверждение перед удалением и отображает
    все связанные объекты, которые также будут удалены.
    """
    queryset = ObuServices.objects.all()


@register_model_view(ObuServices, 'bulk_edit', detail=False)
class ObuServicesBulkEditView(BulkEditView):
    """
    Представление для массового редактирования услуг OBU.

    Позволяет одновременно изменять выбранные услуги.
    """
    queryset = ObuServices.objects.all()
    table = ObuServicesTable
    form = ObuServicesBulkEditForm


@register_model_view(ObuServices, 'bulk_delete', detail=False)
class ObuServicesBulkDeleteView(BulkDeleteView):
    """
    Представление для массового удаления услуг OBU.

    Позволяет одновременно удалить несколько выбранных услуг.
    """
    queryset = ObuServices.objects.all()
    table = ObuServicesTable


# ──────────────────────────────────────────────────────────────────────────────
# NginxDomain views
# ──────────────────────────────────────────────────────────────────────────────

@register_model_view(NginxDomain, 'list', detail=False)
class NginxDomainListView(ObjectListView):
    queryset = NginxDomain.objects.all()
    table = NginxDomainTable
    filterset = NginxDomainFilterSet
    filterset_form = NginxDomainFilterForm


@register_model_view(NginxDomain)
class NginxDomainDetailView(ObjectView):
    queryset = NginxDomain.objects.all()


@register_model_view(NginxDomain, 'add', detail=False)
@register_model_view(NginxDomain, 'edit')
class NginxDomainEditView(ObjectEditView):
    queryset = NginxDomain.objects.all()
    form = NginxDomainForm


@register_model_view(NginxDomain, 'delete')
class NginxDomainDeleteView(ObjectDeleteView):
    queryset = NginxDomain.objects.all()


@register_model_view(NginxDomain, 'bulk_delete', detail=False)
class NginxDomainBulkDeleteView(BulkDeleteView):
    queryset = NginxDomain.objects.all()
    table = NginxDomainTable


def import_nginx_domains_view(request):
    """POST — запускает импорт доменов из GitLab и возвращает JSON со статистикой."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    try:
        from .nginx_import import import_nginx_domains
        result = import_nginx_domains()
        return JsonResponse({
            'success': True,
            'created': result['created'],
            'updated': result['updated'],
            'skipped': result['skipped'],
            'errors': result['errors'],
        })
    except Exception as e:
        import traceback
        return JsonResponse({'success': False, 'error': str(e), 'traceback': traceback.format_exc()}, status=500)


# ──────────────────────────────────────────────────────────────────────────────
# OperatingSystem views
# ──────────────────────────────────────────────────────────────────────────────

@register_model_view(OperatingSystem, 'list', detail=False)
class OperatingSystemListView(ObjectListView):
    queryset = OperatingSystem.objects.all()
    table = OperatingSystemTable
    filterset = OperatingSystemFilterSet
    filterset_form = OperatingSystemFilterForm


@register_model_view(OperatingSystem)
class OperatingSystemDetailView(ObjectView):
    queryset = OperatingSystem.objects.all()

    def get_extra_context(self, request, instance):
        from virtualization.models import VirtualMachine
        vms = VirtualMachine.objects.filter(custom_field_data__os_pretty_name=instance.name)
        return {'vms': vms}


@register_model_view(OperatingSystem, 'add', detail=False)
@register_model_view(OperatingSystem, 'edit')
class OperatingSystemEditView(ObjectEditView):
    queryset = OperatingSystem.objects.all()
    form = OperatingSystemForm


@register_model_view(OperatingSystem, 'delete')
class OperatingSystemDeleteView(ObjectDeleteView):
    queryset = OperatingSystem.objects.all()


@register_model_view(OperatingSystem, 'bulk_delete', detail=False)
class OperatingSystemBulkDeleteView(BulkDeleteView):
    queryset = OperatingSystem.objects.all()
    table = OperatingSystemTable


def get_eol_vm_rows():
    """
    ВМ, чья версия ОС (custom field os_pretty_name) зарегистрирована в реестре
    OperatingSystem с датой окончания поддержки в прошлом ('expired') либо
    в ближайшие eol_warning_days дней ('soon').

    Returns:
        list of dict {'vm': VirtualMachine, 'os': OperatingSystem},
        отсортированный: сначала просроченные, внутри — по дате EOL.
    """
    from virtualization.models import VirtualMachine

    tracked = [
        os for os in OperatingSystem.objects.exclude(eol_date__isnull=True)
        if os.eol_status in ('expired', 'soon')
    ]
    os_by_name = {os.name: os for os in tracked}

    rows = []
    if os_by_name:
        # OR из экзакт-матчей по ключу JSONField (надёжнее, чем __in по key-transform),
        # остаётся одним SQL-запросом
        q = Q()
        for name in os_by_name:
            q |= Q(custom_field_data__os_pretty_name=name)
        vms = VirtualMachine.objects.filter(q).order_by('name')
        for vm in vms:
            os_obj = os_by_name.get(vm.custom_field_data.get('os_pretty_name'))
            if os_obj:
                rows.append({'vm': vm, 'os': os_obj})

    rows.sort(key=lambda r: (0 if r['os'].eol_status == 'expired' else 1, r['os'].eol_date))
    return rows


def _vcenter_rows():
    """
    Статистика ВМ по vCenter. Один vCenter = одна ClusterGroup (см. CLAUDE.md),
    поэтому группируем по cluster__group.

    ВМ вне групп (заведённые вручную, без кластера) собираются в отдельную
    строку с group_id=None — они не относятся ни к одному vCenter.
    """
    from virtualization.models import VirtualMachine
    from .resources import format_memory

    grouped = (
        VirtualMachine.objects
        .values('cluster__group__id', 'cluster__group__name')
        .annotate(
            vm_count=Count('id'),
            active_count=Count('id', filter=Q(status='active')),
            failed_count=Count('id', filter=Q(status='failed')),
            vcpus=Sum('vcpus', filter=Q(status='active')),
            memory=Sum('memory', filter=Q(status='active')),
        )
        .order_by('cluster__group__name')
    )

    rows = []
    for item in grouped:
        rows.append({
            'group_id': item['cluster__group__id'],
            'name': item['cluster__group__name'] or 'Вне vCenter',
            'vm_count': item['vm_count'],
            'active_count': item['active_count'],
            'failed_count': item['failed_count'],
            'vcpus': int(item['vcpus'] or 0),
            'memory': format_memory(item['memory'] or 0),
        })

    # Строка «Вне vCenter» — всегда последней, независимо от сортировки по имени
    rows.sort(key=lambda r: (r['group_id'] is None, r['name']))
    return rows


def _os_rows(limit=15):
    """
    Распределение ВМ по версиям ОС (custom field os_pretty_name), топ-N по количеству.

    К каждой строке подтягивается запись реестра OperatingSystem, если она есть,
    чтобы показать статус поддержки.
    """
    from django.db.models.fields.json import KeyTextTransform
    from virtualization.models import VirtualMachine

    # Агрегат по версиям, а не по ВМ — строк немного, материализуем целиком
    counts = list(
        VirtualMachine.objects
        .annotate(os_name=KeyTextTransform('os_pretty_name', 'custom_field_data'))
        .values('os_name')
        .annotate(vm_count=Count('id'))
        .order_by('-vm_count')
    )

    registry = {os.name: os for os in OperatingSystem.objects.all()}

    rows = []
    for item in counts[:limit]:
        name = item['os_name']
        rows.append({
            'name': name or 'Не определена',
            'is_known': bool(name),
            'vm_count': item['vm_count'],
            'os': registry.get(name),
        })

    # ВМ без заполненного os_pretty_name отдельной версией ОС не считаем
    total_versions = sum(1 for item in counts if item['os_name'])
    return rows, total_versions


def _domain_rows():
    """
    Количество доменов в каждом из настроенных GitLab-репозиториев.

    Репозитории берутся из gitlab_projects (PLUGINS_CONFIG), домен относится
    к репозиторию, если в его CF nginx_configs есть строка вида '{project}/{file}'
    (см. _build_configs_text в nginx_import.py). Матчим по известному списку
    проектов, а не по префиксу до первого '/', т.к. путь проекта сам содержит слэш.

    Один домен может встречаться в нескольких репозиториях — тогда он попадает
    в счётчик каждого, поэтому сумма по строкам может превышать общее число доменов.
    """
    from .gitlab_client import get_plugin_config

    projects = get_plugin_config().get('gitlab_projects', [])
    counts = {project: 0 for project in projects}
    unassigned = 0

    for cf_data in NginxDomain.objects.values_list('custom_field_data', flat=True):
        lines = ((cf_data or {}).get('nginx_configs') or '').splitlines()
        matched = False
        for project in projects:
            if any(line.startswith(f'{project}/') for line in lines):
                counts[project] += 1
                matched = True
        if not matched:
            unassigned += 1

    return (
        [{'project': project, 'domain_count': count} for project, count in counts.items()],
        unassigned,
    )


@permission_required('netbox_obudozer.view_dashboardaccess')
def dashboard_view(request):
    """
    Сводный дашборд плагина: ВМ по vCenter и по ОС, домены по репозиториям,
    услуги с суммарными ресурсами и блок возможных проблем.
    """
    from django.urls import reverse
    from virtualization.models import VirtualMachine
    from .models import ServiceVMAssignment
    from .problems import SERVICE_TARGET, VM_TARGET, problem_summary
    from .resources import vm_resources

    # Блок «Проблемы»: по каждому варианту поля проблем — счётчик и ссылка на
    # стандартный список NetBox с фильтром по этому коду.
    # ВМ учитываются только активные (offline/failed не показываются) и не из
    # кластеров PLUGINS_CONFIG['problems_exclude_clusters'] — и в счётчиках,
    # и в ссылках (доп. фильтры status=active и cluster_id__n=...).
    from django.conf import settings
    from virtualization.models import Cluster

    exclude_names = settings.PLUGINS_CONFIG.get('netbox_obudozer', {}).get('problems_exclude_clusters', [])
    exclude_cluster_ids = list(Cluster.objects.filter(name__in=exclude_names).values_list('pk', flat=True))

    vm_problem_qs = VirtualMachine.objects.filter(status='active').exclude(cluster_id__in=exclude_cluster_ids)
    vm_extra_filter = '&status=active' + ''.join(f'&cluster_id__n={pk}' for pk in exclude_cluster_ids)

    vm_note = 'только активные'
    if exclude_names:
        vm_note += ', без кластеров: ' + ', '.join(exclude_names)

    problem_blocks = []
    for title, icon, target, list_url, queryset, extra_filter, note in (
        ('Услуги', 'mdi-briefcase-outline', SERVICE_TARGET,
         reverse('plugins:netbox_obudozer:obuservices_list'), None, '', ''),
        ('Виртуальные машины', 'mdi-monitor', VM_TARGET,
         reverse('virtualization:virtualmachine_list'), vm_problem_qs, vm_extra_filter, vm_note),
    ):
        summary = problem_summary(target, queryset)
        for row in summary['rows']:
            row['url'] = f'{list_url}?cf_{target.field}={row["code"]}{extra_filter}'
        problem_blocks.append({
            'title': title,
            'icon': icon,
            'note': note,
            'total': summary['total'],
            'total_url': f'{list_url}?cf_{target.field}__empty=false{extra_filter}',
            'rows': summary['rows'],
        })

    vm_total = VirtualMachine.objects.count()
    vm_active = VirtualMachine.objects.filter(status='active').count()

    # Считаем по ServiceVMAssignment, а не по custom field has_obu_services:
    # назначения — источник истины, CF может отстать до ресинхронизации
    vms_with_service_ids = list(
        ServiceVMAssignment.objects.values_list('virtual_machine_id', flat=True).distinct()
    )
    vm_without_service = VirtualMachine.objects.exclude(id__in=vms_with_service_ids).count()

    os_rows, os_versions_total = _os_rows()
    domain_rows, domains_unassigned = _domain_rows()

    eol_rows = get_eol_vm_rows()
    problem_domains = NginxDomain.objects.filter(
        Q(custom_field_data__nginx_status='unresolved')
        | Q(custom_field_data__nginx_status='loop')
    ).count()

    from .infrastructure import infrastructure_overview

    return render(request, 'netbox_obudozer/dashboard.html', {
        'infrastructure': infrastructure_overview(),
        'vm_total': vm_total,
        'vm_active': vm_active,
        'vm_without_service': vm_without_service,
        'service_total': ObuServices.objects.count(),
        'domain_total': NginxDomain.objects.count(),

        'vcenter_rows': _vcenter_rows(),
        'os_rows': os_rows,
        'os_versions_total': os_versions_total,
        'domain_rows': domain_rows,
        'domains_unassigned': domains_unassigned,

        'service_vm_count': len(vms_with_service_ids),
        'service_resources': vm_resources(
            VirtualMachine.objects.filter(id__in=vms_with_service_ids)
        ),

        'eol_expired_count': sum(1 for r in eol_rows if r['os'].eol_status == 'expired'),
        'eol_soon_count': sum(1 for r in eol_rows if r['os'].eol_status == 'soon'),
        'problem_domains': problem_domains,
        'problem_blocks': problem_blocks,
    })


@permission_required('netbox_obudozer.view_eolaccess')
def eol_dashboard_view(request):
    """Дашборд VM с устаревшей ОС."""
    rows = get_eol_vm_rows()

    return render(request, 'netbox_obudozer/eol_dashboard.html', {
        'rows': rows,
        'expired_count': sum(1 for r in rows if r['os'].eol_status == 'expired'),
        'soon_count': sum(1 for r in rows if r['os'].eol_status == 'soon'),
    })
