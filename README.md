# Equaxis

**Equaxis 1.0.0** — настольное приложение для инженерных расчётов. На одном
листе можно создавать формулы, пояснения, графики и изображения, вычислять
точно или численно, решать уравнения, работать с матрицами и физическими
единицами. Листы можно печатать и сохранять в PDF. Графики экспортируются
в PNG и SVG, формулы копируются в LaTeX для Markdown. Встроенная справка
и 16 комплектных примеров доступны без интернета.

## Установка

Файлы Windows x64 доступны в разделе [Releases](https://github.com/Sitick/Equaxis/releases).
Поддерживаются Windows 10 версии 1809 или новее и Windows 11 x64.
Установщик включает Python и зависимости и работает без интернета.
Установщик без цифровой подписи. При обновлении закройте Equaxis и
запустите установщик новой версии. Для автономного ZIP распакуйте архив
и запустите в PowerShell `Deploy.ps1`, указав новый или пустой каталог.

```powershell
powershell.exe -NoProfile -File .\Deploy.ps1 -Destination "$env:LOCALAPPDATA\Equaxis-Standalone"
```

Если политика Windows требует явного разрешения для проверенного
сценария, параметр `-ExecutionPolicy Bypass` перед `-File` задаёт его
на время одного процесса PowerShell. Проверьте артефакт по файлу `.sha256`.

## Совместимость документов

Equaxis 1.0.0 читает и сохраняет [EQX 22](docs/FILE_FORMAT.md). Начиная с
1.0, каждый стабильный выпуск обязан открывать корректные документы
предыдущих стабильных выпусков. Для схем 1–21 скачайте отдельный
конвертер. Он создаёт копии и сохраняет исходные документы.
[Инструкция конвертера](tools/eqx22/README.md)

Поддерживаемые форматы вставки изображений в лист — PNG и JPEG.
На Linux Equaxis запускается из исходников. Предрелизные проверки в
Debian WSL включали ядро и GUI в режиме offscreen. Работа нативного
буфера обмена на WSLg/X11 зависит от среды.

## Документация и примеры

- [Справка](src/equaxis/resources/help/start.md) · [Документы](src/equaxis/resources/help/documents.md)
- [Примеры](examples/README.md) · [История изменений](CHANGELOG.md)
- [Лицензии сторонних компонентов](THIRD_PARTY_NOTICES.md)

## Запуск из исходников

Нужен Python 3.11 или новее. Создайте виртуальное окружение и установите
проект с графическими зависимостями.

```bash
python -m venv .venv
python -m pip install ".[gui]"
equaxis
```

В приведённых командах `pip` и `equaxis` запускаются из активированного
окружения. В Windows активируйте `.venv\Scripts\Activate.ps1`, в Linux
используйте `source .venv/bin/activate`.

## Сборка Windows x64

Запустите [Build-Windows.cmd](Build-Windows.cmd) или выполните из корня
репозитория следующие команды PowerShell.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\packaging\windows\Build.ps1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\packaging\windows\Build-Setup.ps1
```

Версия берётся из `pyproject.toml`. Входные компоненты и их SHA-256
заданы в [components.json](packaging/windows/components.json). При первом
запуске требуются интернет и системные `curl.exe` и `tar.exe`. При
заполненном кэше `build/windows-input` и наличии Inno Setup в `build`
сборка работает без сети. Артефакты и контрольные суммы записываются
в `dist`. Параметры `-Cache` и `-Output` переопределяют эти пути.

## Лицензия

Equaxis распространяется по [GPL-3.0-only](LICENSE). Действует
[дополнительное разрешение](LICENSE-EXCEPTION.txt) для Windows-установщика
с Microsoft Visual C++ Runtime. Соответствующие исходники версии 1.0.0
доступны в комплекте выпуска.
