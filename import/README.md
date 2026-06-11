# METEOR import CLI

Скрипт `meteor_import.py` импортирует CSV-выгрузки в проект METEOR/OpenProject `Поддержка` (`project_id=325`).

Поддерживаются 5 категорий:

- `Проблема`
- `Зарядная станция`
- `Робот-погрузчик`
- `Принтер`
- `Периферийное устройство`

Скрипт автоматически:

- определяет тип CSV по заголовкам,
- выбирает целевой тип задачи в METEOR,
- нормализует lookup-значения,
- валидирует payload через `/projects/325/work_packages/form`,
- умеет создавать задачи только после явного подтверждения.

## Требования

- Python 3.10+
- переменная окружения `AVG_API_KEY`

## Базовый запуск

Автообнаружение CSV из стандартной папки загрузок cloud agent:

```bash
python3 import/meteor_import.py
```

Это **dry-run с валидацией**:

- задачи не создаются,
- формируется отчет в `import/output/<timestamp>-dry-run/`.

## Пробный импорт по 1 строке на категорию

Проверка payload и серверной валидации только для первых строк каждой категории:

```bash
python3 import/meteor_import.py --sample-per-category 1
```

## Пробное создание по 1 строке на категорию

Создаст не более 1 задачи на каждый тип CSV:

```bash
python3 import/meteor_import.py \
  --sample-per-category 1 \
  --create \
  --confirm-create
```

## Импорт только оставшихся строк

Если часть строк уже была загружена в тестовых прогонах, можно пропустить первые записи по категориям:

```bash
python3 import/meteor_import.py \
  --skip-category problems=5 \
  --skip-category charging=4 \
  --skip-category robots=5 \
  --skip-category printers=5 \
  --skip-category peripherals=5
```

Это удобно для запуска "оставшихся данных" после sample-импорта.

Если нужно отправлять уведомления:

```bash
python3 import/meteor_import.py \
  --sample-per-category 1 \
  --create \
  --confirm-create \
  --notify
```

## Запуск на конкретной папке

```bash
python3 import/meteor_import.py --input-dir /path/to/csv
```

## Запуск на конкретных файлах

```bash
python3 import/meteor_import.py \
  --csv /path/to/file1.csv \
  --csv /path/to/file2.csv
```

## Что пишет в отчет

В каждом запуске создается папка:

```text
import/output/<timestamp>-dry-run/
import/output/<timestamp>-create/
```

Внутри:

- `summary.json` — агрегированная статистика
- `records.jsonl` — построчный результат с payload, warning/error и id созданной задачи

## Поведение по умолчанию

- `Проблема`:
  - `Название + Номер` -> `subject` в формате `Название [Номер]`
  - `Описание` -> `customField187` / `customField222`
  - `Продукт` -> `_links.customField186`
  - `Приоритет` -> `_links.priority`
  - `Статус` -> `_links.status`
  - `Агент->Полное название` -> `_links.assignee`, если пользователь доступен в проекте

- `Конфигурационная единица`:
  - `Организация->Название + Название` -> `subject` в формате `[Организация] Название`
  - из базовой части темы автоматически удаляется подстрока `_VSHK`, если она есть
  - `Организация->Название` -> `_links.customField180`
  - тип КЕ задается по категории файла -> `_links.customField186`
  - модель -> `_links.customField209`
  - бренд -> `_links.customField210`
  - серийный номер -> `customField207`
  - IP -> `customField223`
  - расположение -> `customField208`
  - даты -> `customField211/212/213/214`
  - статус -> `_links.status`

Все остальные поля, не участвующие в согласованном mapping, скрипт пропускает.
