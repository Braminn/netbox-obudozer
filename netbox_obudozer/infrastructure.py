"""
Блок «Инфраструктура» дашборда: vCenter → кластеры → ресурсы, ВМ и проблемы.

Ёмкость (хосты, ядра, память, datastore) берётся из custom fields кластеров
и ClusterGroup, которые заполняет sync.sync_cluster_capacity. Выделенные
ресурсы — сумма по ВКЛЮЧЁННЫМ (status=active) ВМ кластера, как и везде в
плагине (см. resources.py). Проблемы — только у активных ВМ, как в блоке
«Проблемы» дашборда; problems_exclude_clusters здесь НЕ применяется — в этом
блоке должны быть видны все кластеры vCenter.

Все запросы — агрегатами по всем кластерам сразу, без N+1.
"""
from collections import defaultdict

from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from .resources import format_disk, format_memory

# Пороги заполнения (%) для цвета полосок
LEVEL_WARNING = 70
LEVEL_DANGER = 90

# Коэффициент overcommit vCPU к физическим ядрам, который считается 100%
# заполнения полоски CPU. Переопределяется PLUGINS_CONFIG['cpu_overcommit_limit'].
CPU_OVERCOMMIT_LIMIT_DEFAULT = 4

# Учитываемые статусы ВМ. failed (ВМ пропала из vCenter) — лишь память об
# удалённых ВМ, в блоке не показывается и в «всего» не входит.
LIVE_STATUSES = ('active', 'offline')
LIVE_STATUS_FILTER = ''.join(f'&status={s}' for s in LIVE_STATUSES)


def _level(percent):
    if percent >= LEVEL_DANGER:
        return 'danger'
    if percent >= LEVEL_WARNING:
        return 'warning'
    return 'success'


def _bar(used, total, fmt):
    """Полоска «использовано / всего» или None, если ёмкость неизвестна."""
    if not total:
        return None
    percent = used * 100 / total
    return {
        'percent': round(percent),
        'width': min(round(percent), 100),
        'level': _level(percent),
        'used': fmt(used),
        'total': fmt(total),
    }


def _cpu_bar(vcpus, cores, limit):
    """
    Полоска CPU: выделенные vCPU к физическим ядрам. 100% ширины = limit:1,
    поэтому цвет показывает близость к допустимому overcommit.
    """
    if not cores:
        return None
    ratio = vcpus / cores
    percent = ratio * 100 / limit
    return {
        'ratio': f'{ratio:.1f}',
        'percent': round(percent),
        'width': min(round(percent), 100),
        'level': _level(percent),
        'used': vcpus,
        'total': cores,
    }


def _int(value):
    return int(value or 0)


def _cpu_overcommit_limit():
    from django.conf import settings
    config = settings.PLUGINS_CONFIG.get('netbox_obudozer', {})
    return config.get('cpu_overcommit_limit') or CPU_OVERCOMMIT_LIMIT_DEFAULT


def _resource_bars(vcpus, memory, disk, cores, memory_total, storage_capacity):
    """Полоски выделенных ресурсов для карточки кластера или заголовка vCenter."""
    return {
        'cpu': _cpu_bar(vcpus, cores, _cpu_overcommit_limit()),
        'memory': _bar(memory, memory_total, format_memory),
        'disk': _bar(disk, storage_capacity, format_disk),
    }


def infrastructure_overview():
    """
    Данные блока «Инфраструктура» в порядке PLUGINS_CONFIG['vcenters'].

    Returns:
        dict: cpu_limit и vcenters — список {name, group, url, synced, totals,
              clusters: [...]}; описание полей карточки — см. _cluster_card.
    """
    from virtualization.models import Cluster, ClusterGroup, VirtualDisk, VirtualMachine
    from .problems import VM_TARGET
    from .vmware import get_vcenters

    vm_list_url = reverse('virtualization:virtualmachine_list')

    vcenter_names = [vc['name'] for vc in get_vcenters()]
    groups = {g.name: g for g in ClusterGroup.objects.filter(name__in=vcenter_names)}

    clusters_by_group = defaultdict(list)
    for cluster in Cluster.objects.filter(group__in=list(groups.values())).order_by('name'):
        clusters_by_group[cluster.group_id].append(cluster)
    cluster_ids = [c.pk for cs in clusters_by_group.values() for c in cs]

    # order_by() сбрасывает сортировку модели — иначе её поля попадут в GROUP BY
    vm_stats = {
        row['cluster_id']: row
        for row in (
            VirtualMachine.objects
            .filter(cluster_id__in=cluster_ids)
            .values('cluster_id')
            .annotate(
                # failed — память об удалённых из vCenter ВМ, в мониторинге не участвуют
                total=Count('id', filter=Q(status__in=LIVE_STATUSES)),
                active=Count('id', filter=Q(status='active')),
                offline=Count('id', filter=Q(status='offline')),
                vcpus=Sum('vcpus', filter=Q(status='active')),
                memory=Sum('memory', filter=Q(status='active')),
            )
            .order_by()
        )
    }

    disk_stats = {
        row['virtual_machine__cluster_id']: row['size']
        for row in (
            VirtualDisk.objects
            .filter(virtual_machine__cluster_id__in=cluster_ids, virtual_machine__status='active')
            .values('virtual_machine__cluster_id')
            .annotate(size=Sum('size'))
            .order_by()
        )
    }

    # Проблемы активных ВМ: {cluster_id: {code: count}} и число ВМ с проблемами
    problem_counts = defaultdict(lambda: defaultdict(int))
    problem_vms = defaultdict(int)
    for cluster_id, codes in (
        VirtualMachine.objects
        .filter(cluster_id__in=cluster_ids, status='active')
        .values_list('cluster_id', f'custom_field_data__{VM_TARGET.field}')
    ):
        if not codes:
            continue
        problem_vms[cluster_id] += 1
        for code in codes:
            problem_counts[cluster_id][code] += 1

    vcenters = []
    for name in vcenter_names:
        group = groups.get(name)
        cards = [
            _cluster_card(
                cluster, vm_stats.get(cluster.pk, {}), _int(disk_stats.get(cluster.pk)),
                problem_counts.get(cluster.pk, {}), problem_vms.get(cluster.pk, 0),
                VM_TARGET, vm_list_url,
            )
            for cluster in (clusters_by_group.get(group.pk, []) if group else [])
        ]
        vcenters.append(_vcenter_block(name, group, cards, vm_list_url))

    return {'cpu_limit': _cpu_overcommit_limit(), 'vcenters': vcenters}


def _cluster_card(cluster, stats, disk, problem_counts, problem_vm_count, target, vm_list_url):
    """Данные карточки одного кластера."""
    cf = cluster.custom_field_data or {}
    base_url = f'{vm_list_url}?cluster_id={cluster.pk}'

    vcpus = _int(stats.get('vcpus'))
    memory = _int(stats.get('memory'))

    return {
        'name': cluster.name,
        'url': cluster.get_absolute_url(),
        'has_capacity': cf.get('vc_capacity_synced') is not None,
        'synced': parse_datetime(cf['vc_capacity_synced']) if cf.get('vc_capacity_synced') else None,
        'hosts': _int(cf.get('vc_hosts')),
        'hosts_active': _int(cf.get('vc_hosts_active')),
        'cores': _int(cf.get('vc_cpu_cores')),
        'threads': _int(cf.get('vc_cpu_threads')),

        # Сырые значения — для суммы в заголовке vCenter
        'raw': {
            'vcpus': vcpus,
            'memory': memory,
            'disk': disk,
            'cores': _int(cf.get('vc_cpu_cores')),
            'memory_total': _int(cf.get('vc_memory_mb')),
        },

        'bars': _resource_bars(
            vcpus, memory, disk,
            _int(cf.get('vc_cpu_cores')), _int(cf.get('vc_memory_mb')),
            _int(cf.get('vc_storage_capacity_mb')),
        ),

        'vm': {
            'total': _int(stats.get('total')),
            'active': _int(stats.get('active')),
            'offline': _int(stats.get('offline')),
        },
        'vm_url': base_url,
        'vm_total_url': base_url + LIVE_STATUS_FILTER,

        'problem_vms': problem_vm_count,
        'problems_url': f'{base_url}&status=active&cf_{target.field}__empty=false',
        'problems': [
            {
                'label': label,
                'color': color,
                'count': problem_counts[code],
                'url': f'{base_url}&status=active&cf_{target.field}={code}',
            }
            for code, label, color in target.choices
            if problem_counts.get(code)
        ],
    }


def _vcenter_block(name, group, cards, vm_list_url):
    """Секция vCenter: итоги по всем его кластерам + карточки."""
    from .problems import VM_TARGET

    group_cf = (group.custom_field_data or {}) if group else {}
    storage_capacity = _int(group_cf.get('vc_storage_capacity_mb'))
    vm_url =f'{vm_list_url}?cluster_group_id={group.pk}' if group else None

    def total(key):
        return sum(card['raw'][key] for card in cards)

    return {
        'name': name,
        'group': group,
        'url': group.get_absolute_url() if group else None,
        'vm_url': vm_url,
        'vm_total_url': vm_url + LIVE_STATUS_FILTER if group else None,
        'problems_url': f'{vm_url}&status=active&cf_{VM_TARGET.field}__empty=false' if group else None,
        'synced': parse_datetime(group_cf['vc_capacity_synced']) if group_cf.get('vc_capacity_synced') else None,
        'clusters': cards,
        'totals': {
            'clusters': len(cards),
            'hosts': sum(card['hosts'] for card in cards),
            'hosts_active': sum(card['hosts_active'] for card in cards),
            'cores': total('cores'),
            'vm': {
                key: sum(card['vm'][key] for card in cards)
                for key in ('total', 'active', 'offline')
            },
            'problem_vms': sum(card['problem_vms'] for card in cards),
            # Хранилище — из ClusterGroup: посчитано по уникальным datastore
            'bars': {
                **_resource_bars(
                    total('vcpus'), total('memory'), total('disk'),
                    total('cores'), total('memory_total'), storage_capacity,
                ),
                # Фактическая занятость datastore — только по vCenter целиком:
                # у кластеров общий datastore дал бы одинаковую цифру в нескольких карточках
                'datastore': _bar(
                    storage_capacity - _int(group_cf.get('vc_storage_free_mb')),
                    storage_capacity, format_disk,
                ),
            },
        },
    }
