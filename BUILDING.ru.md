# Сборка OpenWrt для Cudy WR3600 V1/R77

[English](BUILDING.en.md)

Основная сборка использует **OpenWrt 25.12.6 и Linux 6.12.112**. Она
поддерживает устанавливаемую прошивку и диагностические образы для запуска
в RAM. Запускайте сборку из корня репозитория в Debian под WSL2 от имени
обычного пользователя Linux. Храните дерево OpenWrt в файловой системе
Linux. Скрипт загружает закреплённые версии OpenWrt и репозиториев пакетов
и собирает собственный набор инструментов.
[Версии исходников](kernel/independent/openwrt/versions-25.12.json) ·
[Подготовка системы сборки (на английском)](docs/PUBLIC_GITHUB_REPO.md#2-prepare-the-build-host)

## Устанавливаемая прошивка

Поместите три эталонных модуля Wi-Fi в `.work/wifi-reference/`. Шаги
извлечения и контрольные суммы приведены в руководстве по публичной сборке. Сборка 25.12 использует те же модули и получает индивидуальные
калибровки на роутере во время работы.

[Подготовка модулей Wi-Fi (на английском)](docs/PUBLIC_GITHUB_REPO.md#3-prepare-the-wi-fi-reference-modules)

Запустите сборку устанавливаемой прошивки из PowerShell. Команда использует
дистрибутив Debian и стандартный путь к дереву OpenWrt.

```powershell
wsl --distribution Debian --exec env CUDY_INSTALLED=1 RAM_PROFILE=wifi RAM_WIFI_DRIVER=1 JOBS=4 bash tools/build_openwrt_25_ram.sh
```

Стандартный путь к дереву OpenWrt — `/tmp/cudy-wr3600-port/openwrt-25.12.6`.
Артефакты записываются в `.work/openwrt-25.12.6-r77-installed/`.
Задайте `OWRT_WORK` для другого дерева или `OUT` для отдельной папки с результатами.

| Файл | Назначение |
| --- | --- |
| `wr3600-owrt-v9-bootfs.itb` и `wr3600-owrt-v9-rootfs.squashfs` | Согласованная пара образов слота 2 для первичной установки и Keep Factory |
| `cudy-wr3600-sysupgrade-wr3600-owrt-v9.tar` | Обновление слота 2 через мастер в режиме Recovery + OpenWrt |
| `manifest.json`, `SHA256SUMS`, `build-info/` | Цель сборки, контрольные суммы, конфигурация и сведения о проверке |

Проверьте результаты из WSL. В комплекте сохраняется результат офлайн-проверки.
Каждую новую сборку также нужно проверить на роутере.

```sh
(cd .work/openwrt-25.12.6-r77-installed && sha256sum -c SHA256SUMS)
```

Для установки с завода и Keep Factory используйте стандартные ограничения
размера. Если для будущей сборки понадобится расширенный слот, параметр
упаковщика `--recovery-layout` допускает 37 логических блоков стирания (LEB)
для bootfs и 129 для rootfs вместо исходных 28 и 112. Параметр меняет
ограничения при упаковке. Разметку флеш-памяти создаёт установщик.

После сборки устанавливаемой прошивки запустите упаковщик в WSL с новой
папкой для результата. Если вы меняли `OWRT_WORK`, укажите свой путь к
дереву OpenWrt первым аргументом.

```sh
mkdir -p .work/openwrt-25.12.6-r77-expanded
python3 tools/package_openwrt_25_installed.py \
    /tmp/cudy-wr3600-port/openwrt-25.12.6 \
    .work/openwrt-25.12.6-r77-expanded wr3600-owrt-v9 --recovery-layout
(cd .work/openwrt-25.12.6-r77-expanded && sha256sum -c SHA256SUMS)
```

На роутере с готовой разметкой Recovery + OpenWrt обновите прошивку
с помощью TAR через пункт **Update OpenWrt through recovery**.
[Установка и обновление](INSTALL.ru.md)

## Подготовка recovery

В `v9-public-candidate-r2` входят SDK-заготовка recovery и готовый
`rootfs1.squashfs`. При выборе **Install Recovery + OpenWrt** или переходе
из Keep Factory мастер в Windows автоматически подготовит пару для слота 1.
Он создаст случайный пароль для конкретного роутера, встроит его хеш
в локальную копию FIT и проверит пару перед записью. Для этого достаточно
виртуального окружения Python в Windows. WSL и инструменты сборки не нужны.

Файлы для каждого роутера хранятся в
`.work/slot1-recovery/<отпечаток-роутера>/`. В папке находятся
`password.txt`, пара для слота 1 и `wr3600-storage-recovery.itb` для
аварийной загрузки по TFTP. При повторном запуске для того же роутера
мастер использует уже созданный пароль. Храните эту папку локально.
[Аварийное восстановление через UART/TFTP (на английском)](tools/recovery/README.md#boot-storage-recovery-into-ram)

В релиз уже включена утилита `tar-arm` для переноса overlay. Если
готовите собственный релиз, соберите утилиту до упаковки, чтобы включить
её в комплект вместе с контрольной суммой.

```powershell
wsl --distribution Debian --exec bash tools/build/build-overlay-tar.sh
```

## Диагностика в RAM

Соберите проводной диагностический FIT-образ из PowerShell без параметра
`CUDY_INSTALLED`. В этом режиме NAND/UBI доступна только для чтения.

```powershell
wsl --distribution Debian --exec env JOBS=4 bash tools/build_openwrt_25_ram.sh
```

Стандартная папка вывода — `.work/openwrt-25.12.6-r77-wired/`. В ней
находятся `cudy-wr3600-openwrt-ram.itb` и `SHA256SUMS`. Для диагностики
Wi-Fi используйте профили RAM из руководства по порту. Образ загружается
через UART/TFTP. После перезагрузки снова доступна установленная прошивка.

[Профили RAM для OpenWrt 25.12 (на английском)](docs/WR3600_OPENWRT_25_RAM_PORT.md) ·
[Загрузка тестовой сборки в RAM (на английском)](tools/update/README.md#boot-a-test-build-in-ram)

## Старые сборки

OpenWrt 24.10.8 с Linux 6.6.144 относится к предыдущей ветке прошивки.
Для публичного комплекта используется описанная выше сборка 25.12.

Скрипт `tools/build_release.sh` относится к исходному релизу OpenWrt
24.10.2 с Linux 6.6.93. Для его воспроизведения нужны оригинальное
пропатченное ядро с `CONFIG_BCM96764_OUTER_COHERENCY`, подготовленные
компоненты производителя и файловая система OpenWrt. Запустите скрипт
с `--check`, чтобы проверить необходимые компоненты.
[Обсуждение исходников ядра (на английском)](https://github.com/nomorecoolnicknames/cudy-wr3600-openwrt/issues/2)
