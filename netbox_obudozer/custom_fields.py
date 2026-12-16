"""
Создание и привязка Custom Fields плагина netbox_obudozer.

Вынесено из sync.py: поля создаются в фазе подготовки синхронизации, но к
логике самого сравнения/применения изменений отношения не имеют.

Точка входа — ensure_custom_fields(). Все функции идемпотентны
(get_or_create + add), вызывать можно сколько угодно раз.

Исключение: поля nginx-импорта живут в nginx_import.py
(_ensure_nginx_custom_fields), т.к. создаются в своём процессе импорта.
"""
from django.contrib.contenttypes.models import ContentType
from extras.models import CustomField, CustomFieldChoiceSet


# Custom field "Порядок восстановления ВМ" (vm_restore_order).
# Значения берутся из CustomFieldChoiceSet:
#   '1' - экстренный, '2' - желательно, '3' - базовый, '4' - не включать.
# При синхронизации всем ВМ с ПУСТЫМ полем проставляется базовый ('3'),
# заполненное значение НЕ перезаписывается (см. sync.ensure_restore_order_default).
RESTORE_ORDER_FIELD = 'vm_restore_order'
RESTORE_ORDER_DEFAULT = '3'
GLPI_AGENT_FIELD = 'glpi_agent_installed'


# ──────────────────────────────────────────────────────────────────────────────
# VirtualMachine
# ──────────────────────────────────────────────────────────────────────────────

# Простые поля, заполняемые данными из vCenter при синхронизации
_VM_FIELDS_SPEC = [
    ('vcenter_id', {
        'label': 'vCenter ID',
        'type': 'text',
        'description': 'Уникальный идентификатор VM в vCenter',
        'required': False,
    }),
    ('last_synced', {
        'label': 'Last Synced',
        'type': 'datetime',
        'description': 'Время последней синхронизации с vCenter',
        'required': False,
    }),
    ('vcenter_cluster', {
        'label': 'vCenter Cluster',
        'type': 'text',
        'description': 'Имя кластера vCenter, в котором находится ВМ',
        'required': False,
    }),
    ('ip_address', {
        'label': 'IP Address',
        'type': 'text',
        'description': 'Primary IP address from vCenter (guest.ipAddress)',
        'required': False,
    }),
    ('tools_status', {
        'label': 'VMware Tools Status',
        'type': 'text',
        'description': 'VMware Tools status from guest.toolsStatus',
        'required': False,
    }),
    ('vmtools_description', {
        'label': 'VMware Tools Description',
        'type': 'text',
        'description': 'VMware Tools description from guestinfo.vmtools.description',
        'required': False,
    }),
    ('vmtools_version_number', {
        'label': 'VMware Tools Version Number',
        'type': 'text',
        'description': 'VMware Tools version number from guestinfo.vmtools.versionNumber',
        'required': False,
    }),
    ('os_pretty_name', {
        'label': 'OS Pretty Name',
        'type': 'text',
        'description': 'OS pretty name from guestInfo.detailed.data (e.g., "Ubuntu 22.04.3 LTS")',
        'required': False,
    }),
    ('os_family_name', {
        'label': 'OS Family Name',
        'type': 'text',
        'description': 'OS family name from guestInfo.detailed.data (e.g., "Linux")',
        'required': False,
    }),
    ('os_distro_name', {
        'label': 'OS Distro Name',
        'type': 'text',
        'description': 'OS distribution name from guestInfo.detailed.data (e.g., "ubuntu")',
        'required': False,
    }),
    ('os_distro_version', {
        'label': 'OS Distro Version',
        'type': 'text',
        'description': 'OS distribution version from guestInfo.detailed.data (e.g., "22.04")',
        'required': False,
    }),
    ('os_kernel_version', {
        'label': 'OS Kernel Version',
        'type': 'text',
        'description': 'OS kernel version from guestInfo.detailed.data (e.g., "5.15.0-91-generic")',
        'required': False,
    }),
    ('os_bitness', {
        'label': 'OS Bitness',
        'type': 'text',
        'description': 'OS bitness from guestInfo.detailed.data (e.g., "64")',
        'required': False,
    }),
    ('creation_date', {
        'label': 'Creation Date',
        'type': 'datetime',
        'description': 'VM creation date from config.createDate',
        'required': False,
    }),
    ('has_obu_services', {
        'label': 'Имеет OBU сервис',
        'type': 'boolean',
        'description': 'True если у виртуальной машины есть хотя бы одна привязанная услуга OBU',
        'required': False,
        'ui_visible': 'always',
        'ui_editable': 'no',
    }),
]


def _ensure_restore_order_field():
    """Поле «Приоритет восстановления ВМ» (select) вместе с набором вариантов."""
    choiceset, _ = CustomFieldChoiceSet.objects.get_or_create(
        name='Приоритет восстановления ВМ',
        defaults={
            'extra_choices': [
                ['1', '1 - экстренный'],
                ['2', '2 - важный'],
                ['3', '3 - базовый'],
                ['4', '4 - не включать'],
            ],
            'choice_colors': {
                '1': 'red',
                '2': 'orange',
                '3': 'green',
                '4': 'gray',
            },
        }
    )

    field, _ = CustomField.objects.get_or_create(
        name=RESTORE_ORDER_FIELD,
        defaults={
            'label': 'Приоритет восстановления ВМ',
            'type': 'select',
            'description': 'Приоритет восстановления виртуальной машины',
            'required': False,
            'choice_set': choiceset,
        }
    )
    return field


def _ensure_obu_services_field():
    """Multiobject-поле со списком услуг OBU, привязанных к ВМ (read-only)."""
    from .models import ObuServices

    field, created = CustomField.objects.get_or_create(
        name='obu_services',
        defaults={
            'label': 'OBU Services',
            'type': 'multiobject',
            'description': 'Услуги, к которым привязана виртуальная машина',
            'required': False,
            'ui_visible': 'always',
            'ui_editable': 'no',  # Read-only, управляется через ServiceVMAssignment
        }
    )

    # related_object_type задаётся отдельно, а не через defaults (см. CLAUDE.md)
    if created or not field.related_object_type:
        field.related_object_type = ContentType.objects.get_for_model(ObuServices)
        field.save()

    return field


def _bind_vm_fields(fields):
    from virtualization.models import VirtualMachine

    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    for field in fields:
        if not field.object_types.filter(pk=vm_ct.pk).exists():
            field.object_types.add(vm_ct)


def ensure_glpi_agent_field():
    field, _ = CustomField.objects.get_or_create(name=GLPI_AGENT_FIELD, defaults={
        'label': 'Агент GLPI установлен',
        'type': 'boolean',
        'description': 'ВМ найдена в инвентаризации GLPI по имени или IP-адресу',
        'required': False,
        'ui_visible': 'always',
        'ui_editable': 'no',
    })
    if field.type != 'boolean':
        raise ValueError(f'Поле {GLPI_AGENT_FIELD} должно иметь тип boolean')
    _bind_vm_fields([field])


def ensure_vm_custom_fields():
    """Создаёт и привязывает к VirtualMachine поля синхронизации с vCenter и услуг."""
    fields = [
        CustomField.objects.get_or_create(name=name, defaults=defaults)[0]
        for name, defaults in _VM_FIELDS_SPEC
    ]
    fields.append(_ensure_restore_order_field())
    fields.append(_ensure_obu_services_field())

    _bind_vm_fields(fields)


# ──────────────────────────────────────────────────────────────────────────────
# Cluster / ClusterGroup — ёмкость из vCenter (см. sync.sync_cluster_capacity)
# ──────────────────────────────────────────────────────────────────────────────

# Заполняются при синхронизации, вручную не редактируются. Память — двоичные МБ
# (как VirtualMachine.memory), хранилище — десятичные МБ (как VirtualDisk.size).
_CAPACITY_FIELD_DEFAULTS = {
    'required': False,
    'ui_visible': 'if-set',
    'ui_editable': 'no',
}

_CLUSTER_FIELDS_SPEC = [
    ('vc_is_cluster', {
        'label': 'vCenter: кластер',
        'type': 'boolean',
        'description': 'Кластер vSphere (ClusterComputeResource). Нет — отдельный ESXi-хост.',
    }),
    ('vc_hosts', {
        'label': 'vCenter: хостов',
        'type': 'integer',
        'description': 'Число хостов ESXi (summary.numHosts)',
    }),
    ('vc_hosts_active', {
        'label': 'vCenter: хостов в работе',
        'type': 'integer',
        'description': 'Хосты, доступные для ВМ — без maintenance и отключённых (summary.numEffectiveHosts)',
    }),
    ('vc_cpu_cores', {
        'label': 'vCenter: физических ядер',
        'type': 'integer',
        'description': 'Физические ядра CPU всех хостов (summary.numCpuCores)',
    }),
    ('vc_cpu_threads', {
        'label': 'vCenter: логических процессоров',
        'type': 'integer',
        'description': 'Логические процессоры всех хостов с учётом Hyper-Threading (summary.numCpuThreads)',
    }),
    ('vc_cpu_mhz', {
        'label': 'vCenter: CPU, МГц',
        'type': 'integer',
        'description': 'Суммарная частота CPU (summary.totalCpu)',
    }),
    ('vc_memory_mb', {
        'label': 'vCenter: память, МБ',
        'type': 'integer',
        'description': 'Физическая память всех хостов, двоичные МБ (summary.totalMemory)',
    }),
]

# Поля, общие для Cluster и ClusterGroup: у группы (= vCenter) хранилище
# посчитано по уникальным datastore, т.к. один datastore бывает у нескольких кластеров
_SHARED_CAPACITY_FIELDS_SPEC = [
    ('vc_storage_capacity_mb', {
        'label': 'vCenter: ёмкость datastore, МБ',
        'type': 'integer',
        'description': 'Суммарная ёмкость подключённых datastore, десятичные МБ',
    }),
    ('vc_storage_free_mb', {
        'label': 'vCenter: свободно на datastore, МБ',
        'type': 'integer',
        'description': 'Свободное место на подключённых datastore, десятичные МБ',
    }),
    ('vc_capacity_synced', {
        'label': 'vCenter: ёмкость обновлена',
        'type': 'datetime',
        'description': 'Время последнего получения ёмкости из vCenter',
    }),
]

# Имена всех полей ёмкости кластера — для очистки у кластеров, пропавших из vCenter
CLUSTER_CAPACITY_FIELDS = [name for name, _ in _CLUSTER_FIELDS_SPEC + _SHARED_CAPACITY_FIELDS_SPEC]


def ensure_cluster_custom_fields():
    """Создаёт поля ёмкости и привязывает их к Cluster (и общие — к ClusterGroup)."""
    from virtualization.models import Cluster, ClusterGroup

    cluster_ct = ContentType.objects.get_for_model(Cluster)
    group_ct = ContentType.objects.get_for_model(ClusterGroup)

    for spec, object_types in (
        (_CLUSTER_FIELDS_SPEC, [cluster_ct]),
        (_SHARED_CAPACITY_FIELDS_SPEC, [cluster_ct, group_ct]),
    ):
        for name, defaults in spec:
            field, _ = CustomField.objects.get_or_create(
                name=name,
                defaults={**_CAPACITY_FIELD_DEFAULTS, **defaults},
            )
            existing = set(field.object_types.all())
            for ct in object_types:
                if ct not in existing:
                    field.object_types.add(ct)


# ──────────────────────────────────────────────────────────────────────────────
# Contact
# ──────────────────────────────────────────────────────────────────────────────

def ensure_contact_custom_fields():
    """
    Создаёт и привязывает к tenancy.Contact поля плагина.

    rutoken_cert заполняется вручную и отдаётся наружу через
    /api/plugins/obudozer/rutoken-access/ (см. rutoken.py).
    """
    from tenancy.models import Contact
    from .rutoken import RUTOKEN_CERT_FIELD

    field, _ = CustomField.objects.get_or_create(
        name=RUTOKEN_CERT_FIELD,
        defaults={
            'label': 'Rutoken ID',
            'type': 'text',
            'description': 'Идентификатор Rutoken-сертификата контакта',
            'required': False,
        }
    )

    contact_ct = ContentType.objects.get_for_model(Contact)
    if contact_ct not in field.object_types.all():
        field.object_types.add(contact_ct)


# ──────────────────────────────────────────────────────────────────────────────
# Поля проблем (service_problems, vm_problems) — см. problems.py
# ──────────────────────────────────────────────────────────────────────────────

def _ensure_problems_choiceset(target):
    """
    ChoiceSet для поля проблем, собранный из проверок цели (target.choices —
    собственные проверки + унаследованные от дочерней цели).

    Варианты синхронизируются при каждом вызове: новые проверки добавляются,
    лейблы и цвета обновляются. Удалённые из реестра коды тоже убираются —
    после пересчёта ни у одного объекта их уже не будет.
    """
    choices = [[code, label] for code, label, _ in target.choices]
    colors = {code: color for code, _, color in target.choices}

    choiceset, created = CustomFieldChoiceSet.objects.get_or_create(
        name=target.choiceset,
        defaults={'extra_choices': choices, 'choice_colors': colors},
    )
    if not created and (choiceset.extra_choices != choices or choiceset.choice_colors != colors):
        choiceset.extra_choices = choices
        choiceset.choice_colors = colors
        choiceset.save()
    return choiceset


def ensure_problems_field(target):
    """Создаёт multiselect-поле проблем цели (problems.ProblemTarget) и привязывает к её модели."""
    # Варианты ChoiceSet актуализируются при каждом вызове, даже если поле уже есть
    choiceset = _ensure_problems_choiceset(target)

    field, _ = CustomField.objects.get_or_create(
        name=target.field,
        defaults={
            'label': target.label,
            'type': 'multiselect',
            'description': target.description,
            'required': False,
            'ui_visible': 'if-set',
            'ui_editable': 'no',  # Read-only, управляется пересчётом проблем
            'choice_set': choiceset,
        }
    )

    ct = ContentType.objects.get_for_model(target.model)
    if ct not in field.object_types.all():
        field.object_types.add(ct)


def ensure_problems_fields():
    """Создаёт поля проблем для всех целей из problems.PROBLEM_TARGETS."""
    from .problems import PROBLEM_TARGETS

    for target in PROBLEM_TARGETS:
        ensure_problems_field(target)


# ──────────────────────────────────────────────────────────────────────────────
# Точка входа
# ──────────────────────────────────────────────────────────────────────────────

def ensure_custom_fields(logger=None):
    """Создаёт все custom fields плагина. Вызывается в фазе подготовки синхронизации."""
    ensure_vm_custom_fields()
    ensure_cluster_custom_fields()
    ensure_contact_custom_fields()
    ensure_problems_fields()

    if logger:
        logger.info("  ✓ Custom Fields готовы")
