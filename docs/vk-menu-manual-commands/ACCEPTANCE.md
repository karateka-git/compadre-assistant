# Проверить ручные команды и меню на совмещённых изменениях

Протокол связывает локальные проверки с ревизией кода и результатами по [матрице экранов](MATRIX.md). Проверка мобильных клиентов требует установленной версии и выполняется отдельным шагом [плана](PLAN.md).

## Повторить локальную проверку

30.11.2026 полный набор выполнялся на Windows в worktree задачи на SHA `d40800d22bf749cc10b70b53964eae5858743bf6`. База сравнения ветки — `2231c6ca66c4112580d782fba0499360133e290f`. Использован Python 3.12.10 из проектного окружения основной папки.

Из корня worktree выберите интерпретатор по [правилам проекта](../../AGENTS.md). На этом хосте вложенные тестовые процессы Git получали неполный набор аргументов конфигурации из окружения запуска. Для воспроизведения откройте отдельную сессию PowerShell для тестов и очистите в ней только эти переменные. В следующем примере путь соответствует окружению этого прогона.

```powershell
$projectPython = 'C:/Users/compadre/Documents/obsChatBot/.venv/Scripts/python.exe'
Get-ChildItem Env: | Where-Object { $_.Name -match '^GIT_CONFIG_(COUNT|(KEY|VALUE)_\d+)$' } |
    ForEach-Object { Remove-Item -LiteralPath "Env:$($_.Name)" }
& $projectPython -X utf8 -m unittest discover -s tests -v
& $projectPython -m compileall -q compadre_assistant scripts tests
& $projectPython -X utf8 -m scripts.check_pr_fast --base-sha 2231c6ca66c4112580d782fba0499360133e290f
& $projectPython -X utf8 -m scripts.check_markdown_links
```

| Проверка на указанном SHA | Наблюдение |
| --- | --- |
| Полная discovery | 1822 теста за 490,289 с, 0 ошибок и падений, 4 платформенных пропуска. |
| Платформенные пропуски | Проверки системного журнала с Linux root и `flock`, чтения чужих FD через `/proc`, межпроцессной блокировки `flock` и разбора конфигурации через `systemd-analyze` с Docker CLI. Причины сообщил сам тестовый набор на Windows. |
| Компиляция модулей | `compileall` завершился с кодом 0. |
| Tracked-файлы и миграции | `check_pr_fast` завершился с кодом 0 относительно указанной базы. |
| Markdown | 37 отслеживаемых документов, 0 ошибок ссылок. |
