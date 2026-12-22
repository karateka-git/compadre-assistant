# Production VPS

Перед работой проверьте фактическое состояние production. Последняя
проверенная выкладка приведена ниже. Диагностика, backup и восстановление
описаны в [OPERATIONS.md](OPERATIONS.md), допуск версии — в [RELEASES.md](RELEASES.md).

## Доступ

Production работает на Timeweb в `/opt/obs-chat-bot`. Адрес учётной записи
выкладки указан в переменной `PRODUCTION_VPS_HOST` окружения
`production-release`. Для эксплуатации используйте административный SSH-вход
владельца и заранее проверенный ключ хоста. Закрытые ключи, настройки
контейнеров и токены хранятся отдельно от Git.

Для выпуска из GitHub Actions используется отдельная учётная запись
`compadre-release` с выделенным ключом и заранее сверенным ключом VPS.
Ограниченный ключ вызывает root-owned `/usr/local/libexec/compadre-release-entry`.
Этот вход передаёт одну команду через stdin в
`/usr/local/libexec/compadre-release-ssh`. Sudo разрешает учётной записи
вызвать только этот dispatcher без аргументов. Dispatcher проверяет
формат команды парсером установленного snapshot и вызывает
`/usr/local/sbin/deploy-prod` в очищенном окружении. Для подписанного PATCH
применяется вход `--patch-attempt`. Перед изменением доступа сверяйте права файлов, правило sudo и
SHA snapshot. [Допустимая SSH-команда](OPERATIONS.md#проверить-ограниченный-ssh-вход-runner) ·
[Обновить controller snapshot](OPERATIONS.md#обновить-отдельно-установленный-controller-snapshot)

## Снимок Timeweb 22.12.2026 после выпуска v5.1.1

Timeweb зарегистрирован по фактически работающему v5.1.0. Регистрация
`8748782557/25495108533` подтверждена отдельно от установки. Контроллер
`826688573a8d3f2644b90926974dde23bd0533c2` прошёл
[полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/50981008272).
[Порядок регистрации](OPERATIONS.md#зарегистрировать-уже-работающий-выпуск-на-новом-vps)

Полный CI v5.1.1 (`8fa901a2543fcaf455bd191fde40e73d5f252060`) использовал
регистрацию Timeweb. Подписанный допуск проверен до запуска production.
[CI](https://github.com/karateka-git/compadre-assistant/actions/runs/50982150364) ·
[Подписант](https://github.com/karateka-git/compadre-assistant/actions/runs/50982985881)

Выкладка завершилась со статусом `success` и очисткой прежнего поколения.
Deployment `8748913429/25495654981` подтвердил миграцию
`0016_ai_ask_memory.sql`. Повторный осмотр подтвердил оба здоровых контейнера,
активный backup timer и успешную резервную копию. Доступ владельца проверен по
рабочей привязке Telegram и ответу обработчика `/admin`.
[Релиз](https://github.com/karateka-git/compadre-assistant/releases/tag/v5.1.1) ·
[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/50983123658)

## Снимок 03.12.2026 после выпуска v5.0.2

VPS принял `v5.0.2` (`a9319d1bb0a7cffe3275e407f3a11d19d10db60a`).
Независимая проверка `--verify-installed` подтвердила эту ревизию, контейнеры
VK и Telegram получили статус `healthy`. После обрыва подтверждения по SSH
штатный `resume` завершил Deployment `8247678416` со статусом `success`.
[Версия](https://github.com/karateka-git/compadre-assistant/releases/tag/v5.0.2) ·
[Журнал приёмки VPS](https://github.com/karateka-git/compadre-assistant/actions/runs/47046241211)

03.12.2026 пользователь подтвердил, что навигация установленной версии
работает как надо в VK и Telegram. Подробные результаты отдельных маршрутов
не предоставлены.

## Снимок 30.11.2026 после выпуска v4.8.1

VPS принял `v4.8.1` (`5cad51dcf177adf79b76475fe3dba26873559abc`). Deployment
`8158819219` завершился со статусом `success`. Независимая проверка
`--verify-installed` прошла, оба контейнера имели статус `healthy`.
Патч связал подтверждение нажатия в VK и доставку ответа в журнале.
[Версия](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.8.1) ·
[Журнал установки](https://github.com/karateka-git/compadre-assistant/actions/runs/46367270287/attempts/1) ·
[Изменение](https://github.com/karateka-git/compadre-assistant/pull/186)

## Снимок 29.11.2026 после выпуска v4.8.0

VPS принял `v4.8.0` (`37c8c3f11221449901e05cab3b76e34ed65f80f9`). Deployment
`8147538541` завершился со статусом `success`. Независимая проверка
`--verify-installed` прошла. Оба контейнера имели статус `healthy` и ноль
перезапусков. Основной сервис и таймер резервного копирования были активны.
[Версия](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.8.0) ·
[Журнал установки](https://github.com/karateka-git/compadre-assistant/actions/runs/46281053999/attempts/1) ·
[CI](https://github.com/karateka-git/compadre-assistant/actions/runs/46278887098)

До выпуска владелец проверил в мобильных Telegram и VK на кандидате
`80bf422` вход в «Расходы», пошаговый ввод, выбор категории и сохранение.
При проверке диаграммы в VK открылись суммы и меню, а PNG не загрузился.
После исправления `6a0ed29` владелец подтвердил видимость PNG в отдельной
проверочной карточке VK. Карточку удалили после проверки.
[Сценарии семейных расходов](user-messages/FAMILY.md#внести-семейный-расход)

## Снимок 25.11.2026 после выпуска v4.7.0

| Что проверили | Результат |
| --- | --- |
| Установка | VPS принял `v4.7.0` (`4340268706f069c0bf2ba2d0643d5625fa9f8990`). Deployment `8053815548` завершился со статусом `success`, очистка прежнего поколения SQLite — `completed`. [Версия](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.7.0) · [Журнал установки](https://github.com/karateka-git/compadre-assistant/actions/runs/45587925755/attempts/1) |
| Контроллер | Для миграции семейных категорий установлен контроллер `d0d6d9859c1bb64b9904909d45ca466681b222b1`. Проверка копии базы подтвердила сохранение прежних категорий и добавление недостающих стартовых. [Исправление](https://github.com/karateka-git/compadre-assistant/pull/179) · [Полный CI контроллера](https://github.com/karateka-git/compadre-assistant/actions/runs/45586670289/attempts/1) |
| Состояние после установки | Повторная проверка `--verify-installed` подтвердила SHA приложения и миграцию `0014_expense_item_category_revision.sql`. Оба контейнера имели статус `healthy` и ноль перезапусков. Проверены контрольная сумма финальной копии и выбор активной базы для планового резервного копирования. |

Владелец подтвердил в мобильных Telegram и VK разбор фото, ручной ввод,
исправление, повторное подтверждение расхода, смену периода, поиск товара,
листание и диаграмму. На присланных экранах VK видны разбор фото, выбор
поля для исправления и история покупок. В истории кнопки чеков находятся под
сообщением, а семейное меню остаётся внизу. На экране исправления длинные
подписи обрезаны, при смене меню встречается отдельное перечисление действий.
[Правила сообщений по каналам](USER_MESSAGES.md#показать-действие-и-сохранить-текстовый-путь)

## Обновление контроллера 21.11.2026, 13:54 UTC

Для автоматического замера простоя установлен отдельный snapshot `a923a6d41e08ee428c3023f1cc3aeeb45b5c415e`. Полный CI проверил его с принятой `v4.4.1` и политикой `5848d8cccc2657dd68631f56cb5523b6ae67daaa`. При переключении под `deploy.lock` проверены manifest из 85 файлов, права, изолированные импорты и SHA-256 архива `94b56062e70c56a471e8200b29374769562492bc8f652efb0a012e55a715832d`. GitHub `PRODUCTION_CONTROLLER_SHA` и установленный `controller.sha` подтверждают один SHA. После снятия блокировки повторный осмотр подтвердил установленный контроллер. [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/44910748492/attempts/1)

На VPS продолжала работать `v4.4.1` (`b9b78efab3f81f4ba40b835e4c988f4975ebd47c`). До и после переключения совпали ID, образы и число рестартов двух здоровых контейнеров, контрольные суммы состояния, закрытого журнала, SQLite selector, ключей проверки подписи и SSH-входов. Marker отсутствовал, основной сервис и таймер backup были активны. Прежний snapshot оставлен в `/usr/local/lib/compadre-assistant-deploy.before-a923a6d41e08`, прежний pin и входные файлы — в `/var/lib/compadre-assistant-deploy/summary-before-a923a6d41e08`. [Порядок обновления и возврата](OPERATIONS.md#обновить-отдельно-установленный-controller-snapshot)

Ручная обработка завершённой попытки `44907760823:1` выполнила два чтения GitHub API и подтвердила существующую строку. В таблице осталось 25 строк, Deployment `7963840757` по-прежнему имел статус `22798648504` (`success`). [Проверка сводки](https://github.com/karateka-git/compadre-assistant/actions/runs/44910710951/attempts/1)

## Снимок 21.11.2026 после 13:16 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск | Immutable Release `v4.4.1` (`453701231`), SHA `b9b78efab3f81f4ba40b835e4c988f4975ebd47c`. Полный release CI `44907237922/1` проверил совместимость с принятой `v4.4.0`. Допуск выпустил подписант `44907675261/1`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.4.1) · [CI](https://github.com/karateka-git/compadre-assistant/actions/runs/44907237922/attempts/1) · [Подписант](https://github.com/karateka-git/compadre-assistant/actions/runs/44907675261/attempts/1) |
| Контроллер | Snapshot из 82 файлов, GitHub и локальный policy pin закреплены на `5848d8cccc2657dd68631f56cb5523b6ae67daaa`, SHA-256 архива `e401f449587016afa4ecdff6e1278ca4fb9bb258df96df3514d02cf4e4a2f23f`. Прежний snapshot сохранён. Два SSH-входа установлены из проверенного архива, открытый ключ подписанта закреплён на VPS. [Полный CI контроллера](https://github.com/karateka-git/compadre-assistant/actions/runs/44906516069/attempts/1) |
| Установка | Попытка `44907760823:1` подтвердила статус `22798648504` (`success`) Deployment `7963840757`. Журнал закрыт, marker отсутствует. Независимый `--verify-installed` подтвердил runtime `22f4786b5339cc7b8f89d28ff68d5f0df6b9d777d588999b3565b9b235f87060`. Telegram и VK `healthy`, по нулю перезапусков. Живые ответы владельцем для этой версии отдельно не проверены. [Журнал установки и метрики](deployment/DEPLOY_MEASUREMENTS.md#проверить-живой-подписанный-patch-v441) |
| SQLite и backup | Selector и штатная функция backup выбрали `ee2d45844d624175990d0a016f135928`, последняя миграция `0007_family.sql`. Прежнее поколение и его sidecars очищены. Проверены SHA-256, схема, внешние ключи и режим 0400 финальной копии. Основной сервис и таймер backup активны. |

## Снимок 19.11.2026, 16:07 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | Установлена `v4.2.5`, SHA `7aa730cd24ad71997a4097e43c47e68261522d15`. Immutable Release `451572990`. Полный CI `44558320565/1` подтвердил совместимость с `v4.2.4`, Deployment `7851484607`, статусом `22412109090`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.5) · [Полный CI кандидата](https://github.com/karateka-git/compadre-assistant/actions/runs/44558320565/attempts/1) |
| Deployment | Попытка `44560296240:1` создала первый Deployment v2 `7918397506`, статус `22642834674` (`in_progress`) и статус `22643154420` (`success`) в 16:02:38 UTC. В 16:07 UTC проверка под lock подтвердила закрытый журнал с `create`, `in_progress` и `finish`. Локальная квитанция, выбор принятой базы и прямое чтение записи совпали по Release, SHA, точному CI, поколению и миграции. [Статусы Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7918397506/statuses) |
| Контроллер | Snapshot и локальный policy pin `7b4629b4254df085fb54cbff1a088c9f4ee405e1`. GitHub использует тот же SHA в `COMPATIBILITY_POLICY_SHA` и `PRODUCTION_CONTROLLER_SHA`. Writer установлен в `v2`. [PR main](https://github.com/karateka-git/compadre-assistant/pull/138) · [Полный CI snapshot](https://github.com/karateka-git/compadre-assistant/actions/runs/44557528623/attempts/1) · [Синхронизация полного CI в release/4.2](https://github.com/karateka-git/compadre-assistant/pull/139) |
| SQLite и backup | Активное поколение `fd7495e834234c52ba9e650ece1675fa`, последняя миграция `0007_family.sql`. Подтверждены SHA-256, целостность и внешние ключи финальной копии, режим `0400` и выбор активной базы для планового backup. Файл прежнего поколения и его SQLite sidecars отсутствуют после штатной очистки. Сервис backup завершился успешно, таймер активен, следующий запуск 20.11 в 03:15 UTC. |
| Каналы | Telegram и VK `healthy`, перезапусков 0. Основной сервис активен, `family` включена в обоих контейнерах. Квитанция работающего экземпляра совпала с сохранённым результатом выпуска. |
| Длительность | Workflow занял 7 мин 18 с, job `release` — 7 мин 12 с, шаг выпуска — 7 мин 06 с. В отчёте контроллера 169,435 с установки и 80,744 с простоя. [Границы интервалов и расход HTTP](deployment/DEPLOY_MEASUREMENTS.md#измерить-первый-production-выпуск-с-deployment-v2) · [Workflow](https://github.com/karateka-git/compadre-assistant/actions/runs/44560296240/attempts/1) |
| Проверка владельцем | 19.11.2026 владелец подтвердил, что после выпуска `v4.2.5` оба бота ответили как обычно в Telegram и VK. |

В том же окне под существующим `deploy.lock` проверили manifest из 75 файлов
и установили snapshot и локальный pin. SHA-256 архива —
`1927da3cbd84c4d30b79f18c06108be26a58005386062f163227bfac3f36e708`.
SHA-256 установленного root dispatcher —
`6be555b97a4f82c3d5edd3eb5af2eb9fa4e926d3535a2fccb1776b154c5f2f32`.
Два канала продолжали работу при обновлении контроллера.
[Контракт ограниченного входа](OPERATIONS.md#проверить-ограниченный-ssh-вход-runner)

### Сверка читателей перед первым Deployment v2

19.11.2026 проверка `44536661701/1` прочитала базу v1, базу через читатель
v2, точный текущий статус и запись того же SHA. Она выполнилась на SHA
`fc5e4773647b49077c8800eea28a371a45cd18a5` с реальным `GITHUB_TOKEN`,
правами `contents: read` и `deployments: read`. Та же проверка на VPS
с `github-read-token` подтвердила `v4.2.4`, SHA
`5edb92b7b0dbbaec0270889a8a34849eee77580c`, Release `448512857`,
Deployment `7851484607` и статус `22412109090`. В согласованное окно до
открытия `v4.2.5` сверили под `deploy.lock` выбор обоих читателей и прямое
чтение тех же ID с фактической установкой.
[Workflow проверки](https://github.com/karateka-git/compadre-assistant/actions/runs/44536661701/attempts/1) ·
[Release v4.2.4](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.4) ·
[Команда пробы](OPERATIONS.md#обновить-доверенную-политику-полного-ci)

На момент сверки прочитали все 16 Deployment от `v3.3.0` до `v4.2.4`
по точному ID, проверили текущий доверенный `success`, Release, тег, SHA и
ожидаемую миграцию. Сводка `v3.2.0` подтвердила исторический тег установки.
Аннотации и evidence четырёх линий сверили с исходными policy pin, байтами
workflow, digest архива и сохранённой базой по ID.

| Выпуск | Проверенная попытка полного CI | Artifact ID |
| --- | --- | --- |
| `v3.4.0` | [43194817952/1](https://github.com/karateka-git/compadre-assistant/actions/runs/43194817952/attempts/1) | `13933085460` |
| `v4.0.6` | [43714090269/1](https://github.com/karateka-git/compadre-assistant/actions/runs/43714090269/attempts/1) | `14161529455` |
| `v4.1.1` | [43873138601/1](https://github.com/karateka-git/compadre-assistant/actions/runs/43873138601/attempts/1) | `14229480018` |
| `v4.2.4` | [44069516542/1](https://github.com/karateka-git/compadre-assistant/actions/runs/44069516542/attempts/1) | `14320819796` |

Для `release/3.4` отдельно проверили отчёт SHA
`efe22a4f019e68a0436ee3d5e1825ab9248934e0` с принятой базой `v3.4.0`
и доказательством в артефакте `14015696076`.
[Полный CI 43378457266/1](https://github.com/karateka-git/compadre-assistant/actions/runs/43378457266/attempts/1)

## Исторический снимок 17.11.2026, после 11:09 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | Установлена `v4.2.4`, SHA `5edb92b7b0dbbaec0270889a8a34849eee77580c`. Immutable Release `448512857`. Deployment `7851484607` получил статус `22412109090` (`success`). Полный CI `44069516542`, попытка 1, подтвердил совместимость с `v4.2.3`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.4) · [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/44069516542/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. |
| SQLite и backup | Активное поколение `0abfa816100242429b9682e7e9231001`, последняя миграция `0007_family.sql`. Проверены финальная резервная копия, выбор активной базы для планового backup и отсутствие файлов прежнего поколения после штатной очистки. |
| Каналы | Контейнеры Telegram и VK `healthy`, перезапусков 0. Основной сервис и таймер backup активны, `family` включена в обоих контейнерах. |
| Длительность | Workflow начал установку в 11:06:39.776 UTC и подтвердил Deployment в 11:09:45.278 UTC. Отчёт контроллера зафиксировал 156,498 с установки и 73,133 с простоя. Расход токенов Codex за этот интервал `unknown`. |
| Пользовательская приёмка | 17.11.2026 владелец подтвердил, что на телефоне в VK обе подписи перелистывания в выборе товара видны, а переходы в обе стороны работают. 18.11.2026 владелец принял «Семью» на `v4.2.4` по результатам технических проверок и этой проверки на телефоне. |

Release опубликовали из рабочей копии точного SHA `release/4.2`. Workflow
установил эту версию и записал техническую приёмку.

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/44070943979) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7851484607/statuses)

## Исторический снимок 17.11.2026, после 08:49 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | Установлена `v4.2.3`, SHA `f9f7f6b6ee57f0ebf543c43eb82ddcf081a0292a`. Immutable Release `448355494`. Deployment `7848444081` получил статус `22391374823` (`success`). Полный CI `44048167785`, попытка 1, подтвердил совместимость с `v4.2.2`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.3) · [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/44048167785/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. |
| SQLite и backup | Активное поколение `d11aca973717472aa8e8cbf1ccdfd4fb`, последняя миграция `0007_family.sql`. Проверены финальная резервная копия, выбор активной базы для планового backup и отсутствие файлов прежнего поколения после штатной очистки. |
| Каналы | Контейнеры Telegram и VK `healthy`, перезапусков 0. Основной сервис и таймер backup активны, `family` включена в обоих контейнерах. |
| Длительность | Workflow начал установку в 08:46:00.629 UTC и подтвердил Deployment в 08:49:06.257 UTC. Отчёт контроллера зафиксировал 158,463 с установки и 75,454 с простоя. Расход токенов Codex за этот интервал `unknown`. |

Release опубликовали из рабочей копии точного SHA `release/4.2`. Workflow
установил эту версию и записал техническую приёмку.

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/44049484978) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7848444081/statuses)

## Исторический снимок 17.11.2026, после 07:46 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | Установлена `v4.2.2`, SHA `031474f20164b1617ab5ae5174249d68d718d1ad`. Immutable Release `448299838`. Deployment `7847267599` получил статус `22387430488` (`success`). Полный CI `44039427951`, попытка 1, подтвердил совместимость с `v4.2.1`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.2) · [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/44039427951/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. |
| SQLite и backup | Активное поколение `dfcfbfc1a35c4c2d89e48c2d97400411`, последняя миграция `0007_family.sql`. Проверены финальная резервная копия, выбор активной базы для планового backup и отсутствие файлов прежнего поколения после штатной очистки. |
| Каналы | Контейнеры Telegram и VK `healthy`, перезапусков 0. Основной сервис и таймер backup активны, `family` включена в обоих контейнерах. |
| Длительность | Контроллер начал установку в 07:43:34.289 UTC и закончил в 07:46:12.715 UTC. Отчёт контроллера зафиксировал 158,427 с установки и 74,759 с простоя. GitHub записал успешный статус в 07:46:37 UTC. Расход токенов Codex за этот интервал `unknown`. |

Release опубликовали штатным публикатором из чистой рабочей копии точного SHA
`release/4.2`. Затем workflow установил опубликованную версию и записал приёмку.

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/44040876729) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7847267599/statuses)

## Исторический снимок 16.11.2026, после 18:48 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | Установлена `v4.2.1`, SHA `4a6ab957f54c233f7972007492b4f90c0272a4cd`. Immutable Release `447444043`. Deployment `7833239413` получил статус `22341585758` (`success`). Полный CI `43930342487`, попытка 1, подтвердил совместимость с `v4.2.0`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.1) · [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/43930342487/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. |
| SQLite и backup | Активное поколение `0e512bbd671d4d6abcdb5ffcc8440fe9`, последняя миграция `0007_family.sql`. Проверены финальная резервная копия, выбор активной базы для планового backup и отсутствие файлов прежнего поколения после штатной очистки. |
| Каналы | Контейнеры Telegram и VK `healthy`, перезапусков 0. Основной сервис и таймер backup активны, `family` включена в обоих контейнерах. |
| Длительность | GitHub Actions начал установку в 18:45:19.100 UTC и подтвердил Deployment в 18:48:28.043 UTC. Выкладка заняла 188,943 с. Контроллер зафиксировал 152,838 с установки и 71,812 с простоя. Расход токенов Codex за этот интервал `unknown`. |

Первый запуск завершился до публикации из-за расхождения SHA. Workflow открыл
коммит из `main`, а публикатор потребовал вершину `release/4.2`. Release опубликовали
штатным публикатором из чистого checkout релизного SHA. Повторный запуск
workflow установил опубликованную версию и записал приёмку.

[Первый запуск](https://github.com/karateka-git/compadre-assistant/actions/runs/43931387409) ·
[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/43932077777) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7833239413/statuses)

## Исторический снимок 16.11.2026, после 14:33 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | Установлена `v4.2.0`, SHA `7e9313fa9151529bed5d91fe460b680770ecbb75`. Immutable Release `447145271`. Deployment `7826887651` получил статус `22321142368` (`success`). Полный CI `43879596801`, попытка 1, подтвердил совместимость с `v4.1.1`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.2.0) · [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/43879596801/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. |
| SQLite и backup | Активное поколение `3ff28c7d85c0423aadd2c0763cf2d369`, последняя миграция `0007_family.sql`. Проверены финальная резервная копия, выбор активной базы для планового backup и штатная очистка прежнего поколения. |
| Каналы | Telegram и VK работают. Оба контейнера `healthy` без перезапусков, основной сервис и таймер backup активны. В обоих контейнерах включена возможность `family`. |
| Длительность | GitHub Actions начал установку в 14:30:35.157 UTC и подтвердил Deployment в 14:33:50.562 UTC. Выкладка заняла 195,405 с. Контроллер зафиксировал 167,900 с установки и 79,407 с простоя. Расход токенов Codex за этот интервал `unknown`. |

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/43886394404) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7826887651/statuses)

## Исторический снимок 16.11.2026, после 13:39 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | `v4.1.1`, SHA `89ea292aba736d572f5d6f35011271f7e6daa945`. Immutable Release `447083891`. Deployment `7825559095` получил статус `22316990110` (`success`). Полный CI `43873138601`, попытка 1, подтвердил совместимость с `v4.1.0`. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.1.1) · [Полный CI](https://github.com/karateka-git/compadre-assistant/actions/runs/43873138601/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. GitHub variable `COMPATIBILITY_POLICY_SHA` закреплена на `e65ba164780d066eebfdfff0f335bbbf81cbf1e8`. |
| SQLite и backup | Активное поколение `92bb952f1e564b2a967429afc41c55a4`, последняя миграция `0006_ai_capability_id.sql`. Техническая приёмка и проверка backup подтвердили активное поколение. Финальная копия на месте, прежнее поколение очищено штатно. |
| Каналы | Telegram и VK работают, оба контейнера `healthy` без перезапусков. Основной сервис и таймер backup активны. Подтверждена техническая приёмка. |
| Длительность | GitHub Actions начал установку в 13:36:10.890 UTC и подтвердил Deployment в 13:39:29.443 UTC. Выкладка заняла 198,553 с. Отчёт контроллера зафиксировал 160,077 с установки и 79,235 с простоя. Расход токенов Codex за этот интервал `unknown`. |

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/43877284834) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7825559095/statuses)

## Исторический снимок 16.11.2026, после 06:45 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | `v4.1.0`, SHA `18e8dd0cec81857f1c80b8a8d8fba34c1a057afd`. Immutable Release `446688661`. Deployment `7817397631` принят со статусом `22291053468` в 06:45:53 UTC. Полный CI `43759989997`, попытка 1, подтвердил совместимость с принятой `v4.0.6`. Повторный полный CI `43819258984`, попытка 1, подтвердил `v4.1.0` как принятую базу. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.1.0) · [CI до выпуска](https://github.com/karateka-git/compadre-assistant/actions/runs/43759989997/attempts/1) · [CI после выпуска](https://github.com/karateka-git/compadre-assistant/actions/runs/43819258984/attempts/1) |
| Контроллер | Snapshot `6de377cf402483c32faa63b805f6420df434fe70`. GitHub variable `COMPATIBILITY_POLICY_SHA` и локальная policy закреплены на `e65ba164780d066eebfdfff0f335bbbf81cbf1e8`. |
| SQLite и backup | Активное поколение `2ffd93975cf041c9af127c1fc0880303`, последняя миграция `0006_ai_capability_id.sql`. Повторная техническая приёмка подтвердила целостность SQLite, финальный backup и завершённую очистку прежнего поколения. |
| Каналы | Telegram и VK начали polling. Оба контейнера `healthy`, перезапусков ноль. Основной сервис и таймер backup активны, backup service не выполняется. |
| Пользовательская приёмка | Владелец сообщил об общей работоспособности после проверки в Telegram и VK. |

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/43818497730) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7817397631/statuses)

## Исторический снимок 15.11.2026, после 12:40 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | `v4.0.6`, SHA `a8dee3251503f5a44adc818ff96a655ac5c4849e`. Immutable Release `446050596`. Deployment `7803565338` принят со статусом `22245726250` в 12:40 UTC. Совместимость с принятой `v4.0.5` подтверждена в полном CI `43714090269`, попытка 1. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.0.6) · [CI](https://github.com/karateka-git/compadre-assistant/actions/runs/43714090269/attempts/1) |
| SQLite и backup | Активное поколение `7f345884e8fe4a69a3fd2b955f5672f1`. Журнал по-прежнему заканчивается `0006_ai_capability_id.sql`. Финальный backup и штатная очистка прежнего поколения подтверждены. |
| Каналы | Оба бота начали polling, контейнеры `healthy` без перезапусков, основной сервис и таймер backup активны. |
| Администрирование | Доступ задан одному связанному профилю владельца. В обоих контейнерах стоимость и число запросов сверены с Timeweb. Владелец подтвердил ответы `/admin`, `/llm_costs DAY`, сводки `/llm_costs` и `/llm_costs YEAR` в личных чатах Telegram и VK. [Порядок включения](OPERATIONS.md#изменить-список-доверенных-профилей) |

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/43714816325) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7803565338/statuses)

## Исторический снимок 15.11.2026, после 11:49 UTC

| Область | Результат проверки |
| --- | --- |
| Выпуск и допуск | `v4.0.5`, SHA `d0c5f41d6bc7f85105b4dfc0b5cac1fedd79e6f0`. Immutable Release `446017020`. Deployment `7802972672` принят со статусом `22243738042` в 11:49 UTC. Полный CI `43709864382`, попытка 1, подтвердил совместимость принятой `v4.0.4` со схемой кандидата. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.0.5) · [CI](https://github.com/karateka-git/compadre-assistant/actions/runs/43709864382/attempts/1) |
| Контроллер | Установлен snapshot `6de377cf402483c32faa63b805f6420df434fe70`. Policy CI закреплена на `e65ba164780d066eebfdfff0f335bbbf81cbf1e8`. |
| SQLite и backup | Активное поколение `0de101c4e1434e8f987e64d2d8f8b8ef`. Применена `0006_ai_capability_id.sql`. Личный выбор перенесён на `ai`. Целостность, финальный backup и очистка прежнего поколения подтверждены. |
| Каналы и приёмка | Telegram и VK начали polling, оба контейнера `healthy` без перезапусков. Основной сервис и таймер backup активны. Владелец подтвердил команды личного доступа к режиму ИИ в обоих каналах. |
| Администрирование | Режим выключен. Проверена привязка двух личных чатов к одному профилю владельца. Настройки источника отчёта предстоит применить на VPS. [Порядок включения](OPERATIONS.md#изменить-список-доверенных-профилей) |

[Журнал установки](https://github.com/karateka-git/compadre-assistant/actions/runs/43710509526) ·
[Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7802972672/statuses)

## Исторический снимок 14.11.2026, после 12:25 UTC

| Область | Наблюдение 14.11.2026 |
| --- | --- |
| Установленный выпуск | `v4.0.1`, SHA `f2da286c02efed55c2174e30aee2a1ad2af05e40`. Immutable Release `445276602`, опубликован в 12:21:12 UTC. Свежий `verify-installed` подтвердил тот же выпуск. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.0.1) |
| База CI | Deployment `7787504840`, текущий статус `22192852889` (`success`). Допуск: полный CI `release/4.0` `43593475624`, попытка 1, на точном SHA. [Статус Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7787504840/statuses) · [CI выпуска](https://github.com/karateka-git/compadre-assistant/actions/runs/43593475624/attempts/1) |
| Контроллер и policy | Отдельный снимок контроллера, GitHub variable `COMPATIBILITY_POLICY_SHA` и локальный policy pin — `93bae08cb653ce47175aca4d5b13ac896942b7a6`. Закреплённый набор из 177 тестов подтвердил совместимость с `v4.0.0`. [CI контроллера](https://github.com/karateka-git/compadre-assistant/actions/runs/43593472650/attempts/1) |
| SQLite и backup | Активное поколение `727297ced399407589cff7fce8da5179`, миграция `0005_ask_usage.sql`. Штатная очистка прежнего поколения завершена. Штатный backup активной SQLite завершился успешно в 12:25:14 UTC. |
| Каналы и systemd | Оба контейнера `healthy`, перезапусков ноль, запуск polling подтверждён. Основной unit и таймер backup активны. |
| Пользовательская приёмка | Меню и отмену на `v4.0.1` ещё предстоит проверить в личных чатах. Admin выключен. |

[Журнал выкладки](https://github.com/karateka-git/compadre-assistant/actions/runs/43594411914/job/132445758508) ·
[Метрики выкладки](deployment/DEPLOY_MEASUREMENTS.md#разбивка-по-этапам) ·
[Порядок проверки VPS](OPERATIONS.md#подготовка-и-запуск-версии).

## Исторический снимок 14.11.2026, после 10:53 UTC

| Область | Наблюдение 14.11.2026 |
| --- | --- |
| Установленный выпуск | `v4.0.0`, SHA `119e36d2bdde0162b970c81cdc980d61dec0cc9c`. Immutable Release `445221675`, опубликован в 10:47:06 UTC. Свежий `verify-installed` подтвердил тот же выпуск. [Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v4.0.0) |
| База CI | Deployment `7786489171`, текущий статус `22189527386` (`success`), полный CI `main` `43586230283`, попытка 1. При создании релизной ветки контроллер `43586749622` подтвердил допуск по полному CI того же SHA в `main`. Задание полного CI в релизной ветке пропущено. [Deployment и его статус](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7786489171/statuses) · [CI main](https://github.com/karateka-git/compadre-assistant/actions/runs/43586230283/attempts/1) · [Контроллер релизной ветки](https://github.com/karateka-git/compadre-assistant/actions/runs/43586749622/job/132422802704) |
| SQLite и backup | Поколение `1ff4727c3f834b98a058065b107c7bb3`, последняя миграция `0005_ask_usage.sql`. Активная SQLite, selector и финальный snapshot сохранились. Контроллер записал очистку прежней SQLite и её сопутствующих файлов. Штатный backup выбранного поколения завершился успешно в 10:53:15 UTC. |
| Каналы и systemd | Основной unit и backup timer `active`. Оба контейнера `healthy`, перезапусков ноль, polling подтверждён. Docker restart policy `no`, запуском управляет systemd с selector. |
| Пользовательская приёмка | Владелец подтвердил Ask и OCR в личных чатах штатных Telegram и VK. Admin выключен. Штатные настройки Timeweb и список доверенных ещё не заданы. |

Штатный workflow подтвердил Deployment в 10:52:02.6534274 UTC.
Перед следующим эксплуатационным действием повторите проверку VPS.
[Порядок проверки](OPERATIONS.md#подготовка-и-запуск-версии) ·
[Метрики выкладки](deployment/DEPLOY_MEASUREMENTS.md#разбивка-по-этапам).

## Исторический снимок 13.11.2026

При разовом переходе на policy v2 контроллер VPS подтвердил evidence полного
CI на актуальной принятой базе `v3.4.0`. Обновили snapshot контроллера и
локальный policy pin. Checkout приложения сохранили, а state и selector
SQLite сверили побайтно. Установку приложения не повторяли.

| Область | Наблюдение 13.11.2026 |
| --- | --- |
| Установленный выпуск | `stage=success`, `last_good=v3.4.0`, SHA `22c01936c58d0cd7c99df334465f4562f9e3ca4e`. Checkout чистый, detached HEAD, marker отсутствует. [Immutable Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v3.4.0) |
| База CI | Deployment `7736620585` и его текущий доверенный статус `22029591001` (`success`) совпали с `last_good` и Release `442821807`. [Статусы Deployment](https://api.github.com/repos/karateka-git/compadre-assistant/deployments/7736620585/statuses) |
| Контроллер и policy | Snapshot `792ae2fd81ce20a7e61ce9d27dc30451c6d19e0e`. GitHub variable `COMPATIBILITY_POLICY_SHA` и локальный `compatibility-policy.sha` закреплены на `9845ca2a106494c660df943c8d803da6e421ca03`. Проверены байты 71 файла snapshot, изолированный импорт и systemd guards. |
| Полный CI | `main` на SHA `792ae2fd81ce20a7e61ce9d27dc30451c6d19e0e` и `release/3.4` на SHA `efe22a4f019e68a0436ee3d5e1825ab9248934e0` подтвердили базу `v3.4.0`. VPS проверил артефакт `14014894610` для точной попытки `main`. [CI main](https://github.com/karateka-git/compadre-assistant/actions/runs/43378302919/attempts/1) · [CI release/3.4](https://github.com/karateka-git/compadre-assistant/actions/runs/43378457266/attempts/1) |
| Каналы и backup | Оба контейнера Telegram и VK `healthy`, перезапусков 0. Основной unit и backup timer `active`, backup service `inactive` с результатом `success`. |

Перед следующим эксплуатационным действием повторите
[проверку состояния VPS](OPERATIONS.md#подготовка-и-запуск-версии).

## Исторический снимок — 06.11.2026, после 20:17:13 UTC

Штатный `deploy-prod v3.2.0` завершился `degraded` при возврате основного
systemd unit: Python загрузил `scripts` из release checkout вместо
установленного controller snapshot. После исправления unit отдельная root-only
команда forward recovery завершила тот же выпуск на выбранной новой SQLite.
[Итог проверки](RELEASE_REVIEW.md) отделяет отказ исходной команды от
успешного восстановления.

| Область | Последнее наблюдение |
| --- | --- |
| Durable state | `success`, `last_good=v3.2.0` на SHA `cabc0e24d28947123868db8a60f6b55095feb63e`; marker отсутствует. |
| SQLite | Selector указывает на новое поколение. Прежняя и новая БД имеют `integrity_check=ok`, FK 0, совпадающие fingerprint и logical digest до и после recovery; строковые данные не выводились. |
| Каналы | Те же candidate TG/VK ID `running` и `healthy`, restarts 0, restart policy `no`; polling signals обоих каналов подтверждены в ограниченном окне. Пользователь отдельно подтвердил ответы `/help` в Telegram и VK. Старые боты не запущены. |
| systemd и backup | Основной service и backup timer `active/enabled`; backup service `inactive`. Final snapshot backup цел, root/0400. |
| Контроллер | Установлен snapshot `aeeb73c557face466ce411b8c22a4aad04750861`; exact main/backup selector units с `python3 -P`. `require_infrastructure` прошёл. |

Дополнительное чтение VPS 07.11.2026 в 06:07:35 UTC подтвердило checkout
`cabc0e24d28947123868db8a60f6b55095feb63e`, active main service/timer
и оба тех же TG/VK ID `healthy` с restarts 0. Оно не повторяло проверку
SQLite, selector и durable state из снимка 06.11.2026.

Повторный read-only допуск к recovery выявил лимит анонимного GitHub API в
Release selector. Исправленный controller использует приватный read-only token;
оно прошло отдельный CI и Linux-проверку до единственного запуска recovery.
Результат восстановления проверен независимо; пользователь подтвердил
живые ответы `/help` в обоих каналах без записи содержимого ответов и ID чатов.

Ротация базы полного CI после этого выпуска была отменена: repository variable
`COMPATIBILITY_POLICY_SHA` возвращена к `09f15a5b3c01ec73d02379b918104e8cf697b4b2`,
хотя на VPS уже работала v3.2.0. Успешный [main-full 42344876362/1](https://github.com/karateka-git/compadre-assistant/actions/runs/42344876362)
проверил SHA `a44cd3c73afefc30b832051fc95fff0e5555142a` после возврата policy.
Для следующего deploy от установленной v3.2.0 требовался новый точный CI.
Действующий порядок описан в
[допуске полного CI](RELEASES.md#2-получить-полный-ci-для-точного-коммита) и
[инструкции выпуска](OPERATIONS.md#выпустить-обычную-версию-из-github-actions).
Reboot и потеря питания VPS не проверялись.

Перед дальнейшими действиями повторно прочитать фактический state, selector,
marker, контейнеры и timer на VPS: эта запись не является новым допуском.

## Исторический снимок — 02.11.2026, 11:28:58 UTC

| Область | Результат проверки |
| --- | --- |
| Версия и допуск | `v3.1.0`, SHA `dd71c2ba42a0744b5b654cedcf73009ce8879058`; [GitHub Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v3.1.0), immutable. Полный `main-full` точного SHA: [41436078724/1](https://github.com/karateka-git/compadre-assistant/actions/runs/41436078724/attempts/1), success. |
| Установка | Обычный `deploy-prod v3.1.0` завершился success в 11:28:22 UTC. Marker отсутствует, checkout чистый detached HEAD; `last_good` содержит v3.1.0 и точные SHA/image ID/CI. |
| Контроллер | Отдельный snapshot обновлён до `dd71c2ba42a0744b5b654cedcf73009ce8879058`: 38 файлов сверены по Git-байтам/SHA256 до и после замены. Прежний сохранён в `/usr/local/lib/compadre-assistant-deploy.saved-38bc841-20261102`. |
| Каналы и образы | Оба healthy, restarts 0, policy unless-stopped; image ID `sha256:334eeaef6bb4d067ca7fe92dc092ae34362f7f559b8e0f7409351b078402c1b8`, OCI revision совпадает с SHA. Polling signals обоих каналов подтверждены без traceback/conflict в проверенном окне; дублей нет. |
| Проверки запуска | Обе `verify_both` success: 27.780 с и 27.742 с. Затем независимая проверка pin/systemd/health/duplicates прошла. |
| Рабочая БД | Integrity ok, FK violations 0, журнал `0001`–`0004`; новых SQL не было. |
| Backup установки | `/var/lib/compadre-assistant-deploy/backups/v3.1.0-dd71c2ba42a0744b5b654cedcf73009ce8879058.db`, mode 0600, integrity ok/FK 0, схема `0001`–`0004`. Старые backup не удалялись. |
| Systemd | Service и backup timer active/enabled; backup service inactive, Result=success. |
| Метрики | Полная команда 129.977 с, простой по контроллеру 89.938 с, downtime_open=false; приватный файл `metrics-ec26b90e5eff4ef38b424578051ac3ee.json` в каталоге состояния. |
| Пользовательская приёмка | Живые ответы Telegram/VK после v3.1.0 ещё не подтверждены пользователем. Healthy и polling не заменяют эту проверку. |

Независимый осмотр начат 02.11.2026 в 11:28:58 UTC и завершён около 11:29 UTC.
На тот момент базовая версия стала установленной целью следующего обновления;
совместимость с будущей схемой и новый recovery ещё не были доказаны.

## Исторический снимок — 30.10.2026, 04:33:27 UTC

| Область | Результат проверки |
| --- | --- |
| Версия и допуск | `v3.0.1`, SHA `4d58c9c09259f8f9b1578a467b20c5e6055a6bc2`; [GitHub Release](https://github.com/karateka-git/compadre-assistant/releases/tag/v3.0.1). `release-full` завершился успешно для точного SHA, [run 41000609812](https://github.com/karateka-git/compadre-assistant/actions/runs/41000609812). |
| Установка и контроллер | `stage=success`, marker отсутствует, checkout — чистый detached HEAD `4d58c9c09259f8f9b1578a467b20c5e6055a6bc2`. Установленный controller snapshot `38bc8411e17d717e954e554f890d599eddd96b96` не менялся; 35 файлов совпали с candidate. |
| Каналы и образы | `tg_assistant` и `vk_assistant` — `healthy`, restart count 0, policy `unless-stopped`, image ID `sha256:5c2467f184e1dcb51dee7ade66932701cf89408d5e0e8ff39e22c5b7e31f75a3`; polling обоих каналов работает. |
| Инцидент и восстановление | `v3.0.0` перешёл в `degraded` из-за таймаута Docker healthcheck в 5 секунд. Выполнено ручное восстановление вперёд на `v3.0.1`; это recovery-процедура, а не обычный `deploy-prod`. Холодный Telegram healthcheck завершился с exit code 0 за 7.407 секунды, что подтверждает, что лимита 5 секунд недостаточно для этого сценария запуска. |
| Рабочая БД | `integrity_check=ok`, `foreign_key_check` пуст; применены `0001_initial_schema.sql`–`0004_private_chat_address_lookup.sql`. |
| Backup до миграции | `/var/lib/compadre-assistant-deploy/backups/v3.0.0-523ce4c595e7fe87771a10752944358a19c3bed8.db`; mode `0600`, `integrity_check=ok`, `foreign_key_check` пуст, схема содержит `0001`–`0002`. |
| Backup recovery | `/var/lib/compadre-assistant-deploy/backups/recovery-v301-20261030T043039155240Z.db`; mode `0600`, `integrity_check=ok`, `foreign_key_check` пуст, схема содержит `0001`–`0004`. Обе копии сохранены. |
| systemd | `obs-chat-bot.service` — `active/enabled`; `obs-chat-bot-backup.timer` — `active/enabled`. |
| Пользовательская приёмка | Отдельно от серверных наблюдений пользователь подтвердил `/help` и меню в личных диалогах Telegram и VK. Содержимое ответов и временные метки сообщений не записывались. |

Серверная часть снимка наблюдалась 30.10.2026 в 04:33:27 UTC после ручного
восстановления. Инцидент `v3.0.0` завершился продвижением вперёд на `v3.0.1`,
без возврата к старой схеме; backup до миграции и recovery backup сохранены.
Пользовательская приёмка выше приведена отдельно и не расширяет серверное
наблюдение. Технические команды и условия повторной проверки — в
[OPERATIONS.md](OPERATIONS.md); обычный допуск и `deploy-prod` описаны в
[RELEASES.md](RELEASES.md).

## Исторический снимок — 21.10.2026

На тот момент работал `v2.0.0` (`0d21ef0172ecf8024bd6c1583a8046fda798aec3`),
SQLite содержала миграции `0001`–`0002`, а backup перед `0002` сохранял схему
`0001` и проходил `integrity_check`. Controller snapshot был собран из SHA
`38bc8411e17d717e954e554f890d599eddd96b96`; полный CI релизной линии прошёл
[run 39601345018](https://github.com/karateka-git/compadre-assistant/actions/runs/39601345018).
Пользователь подтвердил личный выбор, связанные каналы, второй профиль,
долгий Ask и позднее сохранение режима после повторного включения Obsidian.
Тексты и временные метки ответов независимо не наблюдались; доступность
прежней статьи также не проверялась. Этот исторический результат не описывает
текущее состояние VPS.

## Базовые команды

```bash
cd /opt/obs-chat-bot
sudo systemctl status obs-chat-bot.service
sudo systemctl is-active obs-chat-bot-backup.timer
docker compose ps
docker compose ps -q | xargs -r docker inspect --format '{{.Name}} {{.State.Status}} restarts={{.RestartCount}}'
```

Для healthcheck текущей сборки:

```bash
cd /opt/obs-chat-bot
docker compose run --rm -T --no-deps tg_assistant python -m compadre_assistant --healthcheck --channels telegram,vk </dev/null
```

Обычное обновление выполнять на конкретный опубликованный SHA с планом
сохранения данных; `git pull` на текущем detached HEAD не использовать.
Проверить оба канала, polling, журналы, `RestartPolicy.Name=unless-stopped`,
SQLite integrity и backup timer; для реальных ответов требуется
пользовательская проверка. Полные logs и inspect не публиковать.

## Ограничения для работы с VPS

- Перед изменением проверить `git status`, systemd, Docker Compose и
  состояние контроллера. Согласовать эксплуатационное действие с пользователем
  и проверить результат после выполнения. Согласование ручного запуска
  обычного выпуска покрывает предусмотренную этим запуском техническую
  очистку прежнего поколения после подтверждения перехода на новую SQLite.
- Не выводить и не передавать `.env`, PEM, SSH private key, API tokens или
  содержимое production SQLite.
- Не удалять активную production SQLite и не применять к ней правила очистки
  development-БД. Единственное узкое исключение — зарегистрированное прежнее
  поколение после завершённой установки, свежей технической приёмки того
  же runtime и проверки backup. Штатный workflow записывает Deployment
  после завершения очистки и повторной сверки приёмки.
  [Процедура очистки](OPERATIONS.md#удалить-прежнее-поколение-sqlite-после-приёмки)
  Вручную удалять файлы, менять selector или удалять backup нельзя. Изменение
  схемы требует новой миграции с сохранением данных.
- Перед `git push` требуется явное согласие пользователя.
