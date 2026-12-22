# Сторонние компоненты Equaxis для Windows x64

Код Equaxis, собственная справка, логотип и комплектные примеры
распространяются по GPL-3.0-only с [дополнительным разрешением](LICENSE-EXCEPTION.txt)
для Windows-установщика с Microsoft Visual C++ Runtime. Приведённые ниже компоненты сохраняют
свои лицензии и уведомления. В установленном приложении тексты находятся
в каталоге `licenses`. Раздел «Справка → Лицензии» указывает его расположение.

| Компонент | Состав и условия |
| --- | --- |
| Qt Base, Qt SVG и Qt Translations 6.12.0 | Qt Core, Gui, Widgets, Network, PrintSupport, OpenGL, OpenGLWidgets и Svg, плагины Windows, минимальной и внеэкранной платформ, стиль Windows, ICO, JPEG, Schannel и русская локализация qtbase. Qt Network и Schannel обеспечивают HTTPS для обновлений. OpenGL-модули требуются при импорте pyqtgraph. Qt SVG используется для векторного экспорта графиков. Применяются условия открытых лицензий Qt, включая LGPLv3/GPLv3, и условия встроенных сторонних компонентов. [Qt Licensing](https://doc.qt.io/qt-6.12/licensing.html) · [Qt SVG](https://doc.qt.io/qt-6/qtsvg-index.html) · [Состав и лицензии Qt](https://doc.qt.io/qt-6.12/licenses-used-in-qt.html) |
| PySide6 Essentials и Shiboken6 6.12.0 | Python-модули Qt, их библиотеки и Shiboken. Поставка использует условия LGPLv3/GPLv3 для соответствующих компонентов. Файлы лицензий из колёс сохранены. [Qt for Python](https://doc.qt.io/qtforpython-6/licenses.html) |
| libjpeg-turbo | Используется плагином qjpeg из Qt Base. Уведомления и лицензии IJG и BSD включены в `licenses/LibJPEG-turbo-NOTICES.txt`. This software is based in part on the work of the Independent JPEG Group. [Qt Base 6.12](https://doc.qt.io/qt-6.12/qtgui-attribution-libjpeg.html) |
| CPython 3.13.18, Python Build Standalone 20261124 | PSF License v2, исторические лицензии CPython, MPL 2.0 для рецептов Python Build Standalone и лицензии включённых библиотек, в том числе OpenSSL, libffi, SQLite, Tcl/Tk и zlib. [CPython](https://docs.python.org/3.13/license.html) · [Python Build Standalone](https://github.com/astral-sh/python-build-standalone/releases/tag/20261124) |
| NumPy 2.4.6 | BSD-3-Clause, 0BSD, MIT, Zlib, CC0 и лицензии вложенных компонентов. Колесо Windows включает SciPy OpenBLAS 0.3.31.188.0, LAPACK и библиотеку GCC Runtime с GCC Runtime Library Exception. Перечень, условия и тексты приведены в лицензиях колеса. [NumPy](https://pypi.org/project/numpy/2.4.6/) · [SciPy OpenBLAS](https://pypi.org/project/scipy-openblas64/0.3.31.188.0/) |
| Colorama 0.4.6, mpmath 1.3.0, SymPy 1.14.0 | Лицензии BSD. В поставке сохранены уведомления вложенных компонентов SymPy. |
| Lark 1.3.1, pyqtgraph 0.14.0, ruamel.yaml 0.19.1 | MIT. Карты цветов CET в pyqtgraph поставляются со своим уведомлением CC BY. |
| pip 26.3, включая distlib | MIT, PSF и лицензии других вложенных компонентов. Лицензионные материалы извлечены из колеса `ensurepip`. |
| Microsoft Visual C++ Runtime | DLL Microsoft входят в исходные артефакты Windows. Для их совместного распространения с Equaxis необходимо соблюдать условия Microsoft для распространяемого кода. [Условия распространения Visual C++](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files?view=msvc-170) |
| Inno Setup 6.4.3 | Установщик использует загрузчик и русскую локализацию Inno Setup. Оригинальные условия и уведомления сохранены в `licenses/Inno-Setup-LICENSE.txt`. [Inno Setup 6.4.3](https://github.com/jrsoftware/issrc/tree/is-6_4_3) |
| setuptools 80.9.0 | MIT. Это инструмент сборки колеса Equaxis. Автономный комплект содержит pip и лицензию его вложенного `pkg_resources`. |

## Комплект Qt

Сборка проверяет оригинальное колесо PySide6 Essentials по SHA-256 и
создаёт сокращённое колесо с тегом сборки `1equaxis`. Его
[список файлов](packaging/windows/components.json) сохраняет выбранные модули Qt Base, Qt SVG и одну
локализацию. Qt Virtual Keyboard, Qt Quick/QML, мультимедийные и прочие
плагины вне списка, инструменты Designer, QML, Linguist и программная
реализация OpenGL из исходного колеса исключены. Содержимое оставленных
библиотек и исходные лицензии PySide6 сохраняются. Сборка пересчитывает
метаданные колеса и хеши комплекта. Shiboken6 и остальные сторонние
колёса используются в виде, полученном от поставщиков.

Qt загружается из отдельных DLL и плагинов в `.venv/Lib/site-packages/PySide6`.
Для замены завершите Equaxis и замените нужные файлы в отдельной копии
установки на ABI-совместимую сборку x64. Проверка целостности выполняется при
развёртывании. При запуске хеши DLL не ограничивают использование модификаций.
Для повторной установки с собственным Qt используйте исходники и сценарии
сборки, обновив версию, перечень файлов и SHA-256 входных артефактов.

## Соответствующие исходники

При распространении бинарных файлов через Releases по разделу 6(d) GPLv3
соответствующие исходники той же версии должны быть равноценно доступны
получателям. Комплект включает снимок исходного дерева, сценарии сборки
и развёртывания, требуемые исходники сторонних компонентов и перечень их
версий, URL и SHA-256. Архив `Equaxis-1.0.0-corresponding-source.zip`
относится к обоим артефактам Windows x64 версии 1.0.0 и к отдельному
конвертеру EQX. Происхождение компонентов и границы их проверки описаны
в `SOURCE-INDEX.md` и `UPSTREAM-SOURCES.json` внутри архива.

Windows-установщик и автономный ZIP используют тот же набор компонентов.
Дополнительное разрешение Equaxis сформулировано для Windows-установщика.
Условия распространения Microsoft Visual C++ Runtime определяет Microsoft.
[Условия Visual C++](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files)
