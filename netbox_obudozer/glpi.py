"""Сверка виртуальных машин с инвентаризацией GLPI API v2.3."""
import re
from ipaddress import ip_interface
from xml.etree import ElementTree

import requests
from django.conf import settings
from django.db import transaction
from virtualization.models import VirtualMachine

from .custom_fields import GLPI_AGENT_FIELD, ensure_glpi_agent_field


PAGE_SIZE = 100
REQUIRED_SETTINGS = ('glpi_url', 'glpi_client_id', 'glpi_client_secret', 'glpi_username', 'glpi_password')


class GLPIError(RuntimeError):
    pass


def missing_glpi_settings():
    config = settings.PLUGINS_CONFIG.get('netbox_obudozer', {})
    return [key for key in REQUIRED_SETTINGS if not config.get(key)]


def _read_json(response):
    try:
        return response.json()
    except ValueError:
        raise GLPIError('GLPI вернул некорректный JSON') from None


class GLPIClient:
    def __init__(self, session, config):
        self.session = session
        self.session.verify = config.get('glpi_verify_ssl', True)
        url = config['glpi_url'].strip().rstrip('/')
        root, separator, version = url.partition('/api.php')
        if separator and version not in ('', '/v2', '/v2.3'):
            raise GLPIError('Укажите адрес GLPI или URL API с окончанием /api.php/v2.3')
        self.api_url = root + '/api.php'
        self.config = config
        self._authenticate()

    def _request(self, method, path, **kwargs):
        try:
            return self.session.request(
                method, self.api_url + path, timeout=(5, 60), allow_redirects=False, **kwargs
            )
        except requests.RequestException as exc:
            raise GLPIError(f'GLPI {path}: ошибка соединения ({type(exc).__name__})') from None

    def _authenticate(self):
        response = self._request('POST', '/token', data={
            'grant_type': 'password',
            'scope': 'api',
            'client_id': self.config['glpi_client_id'],
            'client_secret': self.config['glpi_client_secret'],
            'username': self.config['glpi_username'],
            'password': self.config['glpi_password'],
        })
        if response.status_code != 200:
            raise GLPIError(f'GLPI OAuth: HTTP {response.status_code}. Проверьте клиент, Password Grant, scope api и учётную запись')
        data = _read_json(response)
        token = data.get('access_token') if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise GLPIError('GLPI OAuth не вернул access_token')
        self.authorization = {'Authorization': f'Bearer {token}'}

    def _access_denied(self, resource, response):
        message = f'GLPI {resource}: HTTP 403'
        try:
            error = response.json()
        except ValueError:
            return f'{message}. Ответ не в формате JSON. Проверьте доступ к API через прокси.'

        if isinstance(error, dict):
            code = error.get('status') or error.get('error')
            if isinstance(code, str) and re.fullmatch(r'[A-Za-z_]{1,64}', code):
                message += f' ({code})'

        # Диагностика использует тот же токен. Ошибка /session не должна скрывать исходный отказ.
        try:
            session = self._request('GET', '/v2.3/session', headers=self.authorization)
            if session.status_code != 200:
                return f'{message}. Запрос /session вернул HTTP {session.status_code}. Проверьте scope api и доступ к API.'
            data = _read_json(session)
        except GLPIError:
            return f'{message}. Не удалось получить активный профиль GLPI.'

        profile = data.get('active_profile') if isinstance(data, dict) else None
        if not isinstance(profile, dict):
            return message
        message += f". Активный профиль GLPI — {profile.get('name', '?')}."
        right, label = ('computer', 'Компьютеры') if resource == 'Assets/Computer' else ('agent', 'Агенты')
        rights = profile.get('rights')
        value = rights.get(right) if isinstance(rights, dict) else None
        if isinstance(value, int) and not value & 1:
            return f'{message} Отсутствует право чтения «{label}». Проверьте профиль пользователя по умолчанию.'
        return f'{message} Проверьте доступ к «{label}» в активной организации и scope api.'

    def get(self, resource, params=None, allow_missing=False):
        path = f'/v2.3/{resource}'
        response = self._request('GET', path, headers=self.authorization, params=params)
        if response.status_code == 401:
            self._authenticate()
            response = self._request('GET', path, headers=self.authorization, params=params)
        if allow_missing and response.status_code == 404:
            return None
        if response.status_code == 403:
            raise GLPIError(self._access_denied(resource, response))
        if response.status_code not in (200, 206):
            raise GLPIError(f'GLPI {resource}: HTTP {response.status_code}')
        return response

    def items(self, resource):
        # Идём от новых ID к старым. Добавление и удаление записей не сдвигает
        # границу следующей страницы, а Content-Range относится к текущему фильтру.
        cursor = None
        while True:
            params = {'start': 0, 'limit': PAGE_SIZE, 'sort': 'id:desc'}
            if cursor is not None:
                params['filter'] = f'id=lt={cursor}'
            response = self.get(resource, params=params)
            rows = _read_json(response)
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise GLPIError(f'GLPI {resource}: неверный формат списка')

            # GLPI может вернуть 0--1/0 для пустого списка и конец диапазона,
            # равный total, если на последней странице не хватает одной записи.
            header = response.headers.get('Content-Range', '')
            match = re.fullmatch(r'(\d+)-(-?\d+)/(\d+)', header)
            if match:
                first, last, total = map(int, match.groups())
                if first != 0 or min(last, total - 1) != len(rows) - 1 or len(rows) > total:
                    raise GLPIError(f'GLPI {resource}: неполная страница')
                more = len(rows) < total
                if more and not rows:
                    raise GLPIError(f'GLPI {resource}: пустая промежуточная страница')
            elif header or response.status_code == 206:
                raise GLPIError(f'GLPI {resource}: некорректный Content-Range')
            else:
                more = len(rows) == PAGE_SIZE

            for row in rows:
                item_id = str(row.get('id', ''))
                if not item_id.isdecimal() or (cursor is not None and int(item_id) >= cursor):
                    raise GLPIError(f'GLPI {resource}: ID должны строго убывать. Проверьте сортировку и фильтр API')
                cursor = int(item_id)
                yield row
            if not more:
                return


def _report_ips(response):
    if response.content.lstrip().startswith(b'<'):
        try:
            root = ElementTree.fromstring(response.content)
        except ElementTree.ParseError:
            raise GLPIError('Некорректный XML отчёта GLPI') from None
        content = root.find('.//CONTENT')
        if content is None:
            raise GLPIError('Отсутствует CONTENT в отчёте GLPI')
        for network in content.findall('NETWORKS'):
            yield network.findtext('IPADDRESS')
            yield network.findtext('IPADDRESS6')
    else:
        report = _read_json(response)
        if not isinstance(report, dict) or not isinstance(report.get('content'), dict):
            raise GLPIError('Отсутствует content в отчёте GLPI')
        for network in report['content'].get('networks', []):
            yield network.get('ipaddress')
            yield network.get('ipaddress6')


def _normalize_name(value):
    return (value or '').strip().rstrip('.').casefold()


def _normalize_ip(value):
    try:
        address = ip_interface(str(value).strip()).ip
    except ValueError:
        return None
    if not (address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast):
        return address
    return None


def _inventory_keys(logger):
    missing = missing_glpi_settings()
    if missing:
        raise GLPIError(f'В PLUGINS_CONFIG укажите {", ".join(missing)}')

    names, addresses, computer_ids = set(), set(), set()
    missing_reports = 0
    with requests.Session() as session:
        client = GLPIClient(session, settings.PLUGINS_CONFIG['netbox_obudozer'])
        for computer in client.items('Assets/Computer'):
            if computer.get('is_deleted') or computer.get('is_template'):
                continue
            computer_ids.add(str(computer['id']))
            name = _normalize_name(computer['name'])
            if name:
                names.add(name)

        agents = [
            (agent['id'], agent.get('remote_address'))
            for agent in client.items('Inventory/Agent')
            if agent['itemtype'] == 'Computer' and str(agent['items_id']) in computer_ids
        ]
        logger.info(f'Получено компьютеров из GLPI — {len(computer_ids)}, связанных агентов — {len(agents)}')
        for index, (agent_id, remote_address) in enumerate(agents, 1):
            report = client.get(f'Inventory/Agent/{agent_id}/InventoryFile', allow_missing=True)
            if report is None:
                missing_reports += 1
                values = [remote_address]
            else:
                values = _report_ips(report)
            for value in values:
                address = _normalize_ip(value)
                if address is not None:
                    addresses.add(address)
            if index % 100 == 0 or index == len(agents):
                logger.info(f'Обработано агентов GLPI — {index} из {len(agents)}')

    if missing_reports:
        logger.warning(f'Нет отчёта у {missing_reports} агентов. Для них использован адрес подключения')
    return names, addresses


def _vm_matches(vm, names, addresses):
    if _normalize_name(vm.name) in names:
        return True

    ip_values = [(vm.custom_field_data or {}).get('ip_address')]
    ip_values.extend(ip.address for ip in (vm.primary_ip4, vm.primary_ip6) if ip is not None)
    for interface in vm.interfaces.all():
        ip_values.extend(ip.address for ip in interface.ip_addresses.all())
    return any(_normalize_ip(value) in addresses for value in ip_values)


def sync_glpi_agents(logger):
    names, addresses = _inventory_keys(logger)

    stats = {'matched': 0, 'unmatched': 0, 'updated': 0}
    with transaction.atomic():
        ensure_glpi_agent_field()
        vms = (
            VirtualMachine.objects.order_by('pk').select_for_update(of=('self',))
            .select_related('primary_ip4', 'primary_ip6').prefetch_related('interfaces__ip_addresses')
        )
        for vm in vms.iterator(chunk_size=500):
            matched = _vm_matches(vm, names, addresses)
            stats['matched' if matched else 'unmatched'] += 1
            vm.custom_field_data = vm.custom_field_data or {}
            if vm.custom_field_data.get(GLPI_AGENT_FIELD) is not matched:
                vm.custom_field_data[GLPI_AGENT_FIELD] = matched
                vm.save(update_fields=['custom_field_data', 'last_updated'])
                stats['updated'] += 1

    return stats
