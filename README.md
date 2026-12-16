## Netbox-OBUDozer

### Синхронизация GLPI

В GLPI откройте **Настройка → OAuth Clients → Добавить**. Для клиента NetBox выберите **Password Grant** и область доступа **api**. Сохраните Client ID и Client Secret. Учётной записи GLPI нужен доступ на чтение компьютеров, агентов и их отчётов во всех нужных сущностях. [Авторизация в GLPI API v2](https://help.glpi-project.org/documentation/modules/configuration/general/api/restful-api-v2)

Замените параметры `glpi_user_token` и `glpi_app_token` в `PLUGINS_CONFIG['netbox_obudozer']` настройками OAuth 2.0. В примере используется `import os` и переменные окружения, доступные NetBox и RQ-воркеру.

```python
'glpi_url': 'https://glpi.example.org/api.php/v2.3',
'glpi_client_id': os.environ['GLPI_CLIENT_ID'],
'glpi_client_secret': os.environ['GLPI_CLIENT_SECRET'],
'glpi_username': os.environ['GLPI_USERNAME'],
'glpi_password': os.environ['GLPI_PASSWORD'],
'glpi_verify_ssl': True,
```

После изменения настроек перезапустите NetBox и RQ-воркер. При каждом запуске задача получает временный токен через `/api.php/token`. Можно указать и базовый URL GLPI, включая путь установки.

Имена берутся из `Assets/Computer`, адреса интерфейсов — из последнего отчёта каждого связанного агента (`Inventory/Agent/{id}/InventoryFile`). Для отчётов нужен отдельный запрос на агента. Если GLPI отвечает HTTP 404, задача использует адрес подключения агента (`remote_address`), который может принадлежать NAT или прокси. Для компьютеров без связанного агента доступна сверка по имени.

На странице синхронизации плагина нажмите **Синхронизировать GLPI**. После загрузки инвентаризации задача создаёт поле `glpi_agent_installed` у виртуальных машин. Если совпадает имя без учёта регистра или IP-адрес, поле получает значение «Да». При отсутствии совпадения поле получает «Нет».

Для сравнения по IP используется только поле ВМ **IP Address** (`ip_address`), которое заполняет синхронизация с vCenter. Если поле пустое или содержит некорректный адрес, ВМ сверяется только по имени. Loopback, link-local, multicast и неопределённые адреса исключаются из сравнения. Статус и итог последнего запуска отображаются на той же странице после обновления.
