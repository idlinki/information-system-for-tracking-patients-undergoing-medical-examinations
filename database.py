"""
База данных информационной системы «Учет пациентов, проходящих медицинские осмотры».
Программа создает таблицы, добавляет тестовые данные и выводит примеры запросов.
"""

import base64
import hashlib
import hmac
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
import os
import re
import sys
from contextlib import contextmanager
from datetime import date, datetime

import psycopg2

# ---------------------------------------------------------------------------
# 1. Настройки подключения
# ---------------------------------------------------------------------------
DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": os.getenv("DB_PORT", "5432"),
    "dbname": os.getenv("DB_NAME", "medical_db"),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", "0000"),
}

STATUS_PLANNED = "Назначен"
STATUS_DONE = "Завершен"
ROLE_ADMIN = "Администратор"
ROLE_USER = "Пользователь"

# Ключ хранится рядом с EXE (или рядом с database.py при обычном запуске).
# Не удаляйть и не заменяйть: без исходного ключа данные не расшифровать.
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent

KEY_FILE = APP_DIR / "medical_data.key"
_cipher = None

def get_cipher():
    """Загружает или создает ключ шифрования персональных данных."""
    global _cipher
    if _cipher is None:
        if KEY_FILE.exists():
            key = KEY_FILE.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            KEY_FILE.write_bytes(key + b"\n")
            try:
                os.chmod(KEY_FILE, 0o600)
            except OSError:
                pass
        try:
            _cipher = Fernet(key)
        except (ValueError, TypeError) as error:
            raise RuntimeError(f"Неверный ключ шифрования: {KEY_FILE}") from error
    return _cipher

def encrypt_value(value):
    if value is None:
        return None
    return get_cipher().encrypt(str(value).encode("utf-8"))

def decrypt_value(value):
    if value is None:
        return ""
    try:
        return get_cipher().decrypt(bytes(value)).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as error:
        raise RuntimeError("Не удалось расшифровать данные пациента. Проверьте файл medical_data.key.") from error

def private_hash(value):
    """Стабильный HMAC для проверки уникальности без хранения исходных данных."""
    get_cipher()  # Проверяем, что ключ существует и корректен.
    key = base64.urlsafe_b64decode(KEY_FILE.read_bytes().strip())
    derived = hashlib.sha256(key).digest()
    normalized = str(value).strip().casefold().encode("utf-8")
    return hmac.new(derived, normalized, hashlib.sha256).hexdigest()


@contextmanager
def get_cursor():
    """Открывает подключение и курсор.

    Все запросы внутри блока with выполняются одной транзакцией:
    без ошибок - commit, при любой ошибке - rollback.
    Курсор и подключение закрываются всегда.
    """
    connection = psycopg2.connect(**DB_CONFIG)
    try:
        with connection:                      # commit или rollback
            with connection.cursor() as cursor:  # закрывает курсор
                yield cursor
    finally:
        connection.close()


def fetch_all(sql, params=None):
    """Выполняет SELECT и возвращает список строк."""
    with get_cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def change_one(sql, params):
    """Выполняет UPDATE или DELETE одной записи. Если записи нет - ошибка."""
    with get_cursor() as cursor:
        cursor.execute(sql, params)
        if cursor.rowcount == 0:
            raise ValueError("Запись не найдена или действие для нее запрещено.")


# ---------------------------------------------------------------------------
# 2. Создание таблиц
# ---------------------------------------------------------------------------
TABLES_SQL = """
CREATE TABLE IF NOT EXISTS roles (
    id    SERIAL PRIMARY KEY,
    name  VARCHAR(30) NOT NULL UNIQUE CHECK (name IN ('Администратор', 'Пользователь'))
);

CREATE TABLE IF NOT EXISTS organizations (
    id    SERIAL PRIMARY KEY,
    name  VARCHAR(200) NOT NULL UNIQUE CHECK (TRIM(name) <> '')
);

CREATE TABLE IF NOT EXISTS specialties (
    id    SERIAL PRIMARY KEY,
    name  VARCHAR(100) NOT NULL UNIQUE CHECK (TRIM(name) <> '')
);

CREATE TABLE IF NOT EXISTS cabinets (
    id      SERIAL PRIMARY KEY,
    number  VARCHAR(10) NOT NULL UNIQUE CHECK (TRIM(number) <> '')
);

CREATE TABLE IF NOT EXISTS exam_types (
    id    SERIAL PRIMARY KEY,
    name  VARCHAR(50) NOT NULL UNIQUE
          CHECK (name IN ('Предварительный', 'Периодический', 'Профилактический'))
);

CREATE TABLE IF NOT EXISTS patients (
    id               SERIAL PRIMARY KEY,
    full_name        VARCHAR(150) NOT NULL CHECK (TRIM(full_name) <> ''),
    birth_date       DATE NOT NULL
                     CHECK (birth_date >= DATE '1900-01-01' AND birth_date <= CURRENT_DATE),
    passport_series  CHAR(4) NOT NULL CHECK (passport_series ~ '^[0-9]{4}$'),
    passport_number  CHAR(6) NOT NULL CHECK (passport_number ~ '^[0-9]{6}$'),
    snils            CHAR(14) NOT NULL UNIQUE
                     CHECK (snils ~ '^[0-9]{3}-[0-9]{3}-[0-9]{3} [0-9]{2}$'),
    phone            VARCHAR(12) NOT NULL CHECK (phone ~ '^\\+7[0-9]{10}$'),
    organization_id  INTEGER REFERENCES organizations(id) ON DELETE RESTRICT,
    UNIQUE (passport_series, passport_number)
);

CREATE TABLE IF NOT EXISTS doctors (
    id            SERIAL PRIMARY KEY,
    full_name     VARCHAR(150) NOT NULL CHECK (TRIM(full_name) <> ''),
    specialty_id  INTEGER NOT NULL REFERENCES specialties(id) ON DELETE RESTRICT,
    cabinet_id    INTEGER NOT NULL REFERENCES cabinets(id) ON DELETE RESTRICT,
    UNIQUE (full_name, specialty_id)
);

-- Связь многие-ко-многим: какие виды осмотров проводит врач
CREATE TABLE IF NOT EXISTS doctor_exam_types (
    doctor_id     INTEGER NOT NULL REFERENCES doctors(id) ON DELETE CASCADE,
    exam_type_id  INTEGER NOT NULL REFERENCES exam_types(id) ON DELETE RESTRICT,
    PRIMARY KEY (doctor_id, exam_type_id)
);

CREATE TABLE IF NOT EXISTS users (
    id             SERIAL PRIMARY KEY,
    full_name      VARCHAR(150) NOT NULL CHECK (TRIM(full_name) <> ''),
    login          VARCHAR(50) NOT NULL UNIQUE CHECK (login ~ '^[a-z0-9_]{3,50}$'),
    password_hash  VARCHAR(200) NOT NULL,
    position       VARCHAR(100) NOT NULL,
    role_id        INTEGER NOT NULL REFERENCES roles(id) ON DELETE RESTRICT,
    -- заполняется, если учетная запись принадлежит врачу
    doctor_id      INTEGER UNIQUE REFERENCES doctors(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS medical_exams (
    id             SERIAL PRIMARY KEY,
    patient_id     INTEGER NOT NULL REFERENCES patients(id) ON DELETE RESTRICT,
    exam_type_id   INTEGER NOT NULL REFERENCES exam_types(id) ON DELETE RESTRICT,
    exam_datetime  TIMESTAMP(0) NOT NULL,
    status         VARCHAR(10) NOT NULL DEFAULT 'Назначен'
                   CHECK (status IN ('Назначен', 'Завершен')),
    -- пусто = запись действует; дата = запись отменена (нужно для отчета)
    cancelled_at   TIMESTAMP(0),
    CHECK (cancelled_at IS NULL OR status = 'Назначен')
);

-- Назначенные врачи (направления) и результаты их обследований.
-- Пациент определяется через осмотр: exam_id -> medical_exams.patient_id
CREATE TABLE IF NOT EXISTS examination_results (
    id           SERIAL PRIMARY KEY,
    exam_id      INTEGER NOT NULL REFERENCES medical_exams(id) ON DELETE CASCADE,
    doctor_id    INTEGER NOT NULL REFERENCES doctors(id) ON DELETE RESTRICT,
    is_passed    BOOLEAN NOT NULL DEFAULT FALSE,
    passed_at    TIMESTAMP(0),
    result_text  TEXT,
    UNIQUE (exam_id, doctor_id),
    CHECK (is_passed = (passed_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS conclusions (
    id               SERIAL PRIMARY KEY,
    exam_id          INTEGER NOT NULL UNIQUE REFERENCES medical_exams(id) ON DELETE RESTRICT,
    conclusion_text  TEXT NOT NULL CHECK (TRIM(conclusion_text) <> ''),
    issued_date      DATE NOT NULL DEFAULT CURRENT_DATE
);

-- Защита от дублей: только одна незавершенная запись на один вид осмотра
CREATE UNIQUE INDEX IF NOT EXISTS uq_exam_planned
    ON medical_exams (patient_id, exam_type_id)
    WHERE status = 'Назначен' AND cancelled_at IS NULL;

-- и нельзя повторно назначить тот же вид осмотра на тот же день
CREATE UNIQUE INDEX IF NOT EXISTS uq_exam_day
    ON medical_exams (patient_id, exam_type_id, (exam_datetime::date))
    WHERE cancelled_at IS NULL;
"""


def create_tables():
    """Создает таблицы, если их еще нет, и заполняет обязательные справочники."""
    get_cipher()  # проверяем наличие ключа до работы с персональными данными
    with get_cursor() as cursor:
        cursor.execute(TABLES_SQL)
        # Миграция: переносит ранее сохраненные открытым текстом данные
        # в зашифрованные поля и очищает исходные столбцы.
        cursor.execute("""
            ALTER TABLE patients
                ADD COLUMN IF NOT EXISTS full_name_enc BYTEA,
                ADD COLUMN IF NOT EXISTS birth_date_enc BYTEA,
                ADD COLUMN IF NOT EXISTS passport_series_enc BYTEA,
                ADD COLUMN IF NOT EXISTS passport_number_enc BYTEA,
                ADD COLUMN IF NOT EXISTS snils_enc BYTEA,
                ADD COLUMN IF NOT EXISTS phone_enc BYTEA,
                ADD COLUMN IF NOT EXISTS snils_hash CHAR(64),
                ADD COLUMN IF NOT EXISTS passport_hash CHAR(64)
        """)
        for column in ("full_name", "birth_date", "passport_series", "passport_number", "snils", "phone"):
            cursor.execute(f"ALTER TABLE patients ALTER COLUMN {column} DROP NOT NULL")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_patients_snils_hash ON patients(snils_hash) WHERE snils_hash IS NOT NULL")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_patients_passport_hash ON patients(passport_hash) WHERE passport_hash IS NOT NULL")
        cursor.execute("""SELECT id, full_name, birth_date, passport_series, passport_number, snils, phone
                          FROM patients WHERE full_name_enc IS NULL AND full_name IS NOT NULL""")
        old_patients = cursor.fetchall()
        for row in old_patients:
            pid, name, birth, series, number, snils, phone = row
            snils_clean = format_snils(snils)
            cursor.execute("""UPDATE patients SET full_name_enc=%s, birth_date_enc=%s,
                              passport_series_enc=%s, passport_number_enc=%s, snils_enc=%s, phone_enc=%s,
                              snils_hash=%s, passport_hash=%s, full_name=NULL, birth_date=NULL,
                              passport_series=NULL, passport_number=NULL, snils=NULL, phone=NULL
                              WHERE id=%s""",
                           (encrypt_value(name), encrypt_value(birth.isoformat()),
                            encrypt_value(series.strip()), encrypt_value(number.strip()),
                            encrypt_value(snils_clean), encrypt_value(phone),
                            private_hash(snils_clean), private_hash(series.strip()+number.strip()), pid))
        for role in (ROLE_ADMIN, ROLE_USER):
            cursor.execute(
                "INSERT INTO roles (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
                (role,))
        for exam_type in ("Предварительный", "Периодический", "Профилактический"):
            cursor.execute(
                "INSERT INTO exam_types (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
                (exam_type,))


# ---------------------------------------------------------------------------
# 3. Проверка вводимых данных
# ---------------------------------------------------------------------------
def check_text(value, field_name):
    value = (value or "").strip()
    if not value:
        raise ValueError(f"Поле «{field_name}» не заполнено.")
    return value


def check_full_name(value):
    value = " ".join(check_text(value, "ФИО").split())  # убираем лишние пробелы
    if not re.fullmatch(r"[А-ЯЁа-яё\-]+( [А-ЯЁа-яё\-]+){1,3}", value):
        raise ValueError("ФИО: минимум фамилия и имя, только русские буквы и дефис.")
    return value


def parse_date(value):
    """Преобразует строку ДД.ММ.ГГГГ в дату."""
    try:
        return datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError:
        raise ValueError(f"Неверная дата «{value}», нужен формат ДД.ММ.ГГГГ.")


def parse_datetime(value):
    """Преобразует строку ДД.ММ.ГГГГ ЧЧ:ММ в дату и время."""
    try:
        return datetime.strptime(value, "%d.%m.%Y %H:%M")
    except ValueError:
        raise ValueError(f"Неверное значение «{value}», нужен формат ДД.ММ.ГГГГ ЧЧ:ММ.")


def format_snils(value):
    """Приводит СНИЛС к виду XXX-XXX-XXX XX."""
    if not re.fullmatch(r"[0-9\- ]+", value or ""):
        raise ValueError("СНИЛС может содержать только цифры, пробелы и дефисы.")
    d = re.sub(r"[^0-9]", "", value)
    if len(d) != 11:
        raise ValueError("СНИЛС должен содержать 11 цифр.")
    return f"{d[:3]}-{d[3:6]}-{d[6:9]} {d[9:]}"


def prepare_patient(full_name, birth_date, passport_series, passport_number,
                    snils, phone):
    """Проверяет все поля пациента и возвращает их в нужном виде."""
    full_name = check_full_name(full_name)
    birth = parse_date(birth_date)
    if not date(1900, 1, 1) <= birth <= date.today():
        raise ValueError("Некорректная дата рождения.")
    if not re.fullmatch(r"[0-9]{4}", passport_series):
        raise ValueError("Серия паспорта - 4 цифры.")
    if not re.fullmatch(r"[0-9]{6}", passport_number):
        raise ValueError("Номер паспорта - 6 цифр.")
    if not re.fullmatch(r"\+7[0-9]{10}", phone):
        raise ValueError("Телефон в формате +7XXXXXXXXXX.")
    return (full_name, birth, passport_series, passport_number,
            format_snils(snils), phone)


# ---------------------------------------------------------------------------
# 4. Пользователи и пароли
# ---------------------------------------------------------------------------
def hash_password(password, salt=None):
    """Возвращает строку «соль$хеш». Сам пароль в базе не хранится."""
    if salt is None:
        salt = os.urandom(16)  # своя случайная соль для каждого пользователя
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000)
    return salt.hex() + "$" + digest.hex()


def verify_password(password, stored_hash):
    salt_hex = stored_hash.split("$")[0]
    new_hash = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(new_hash, stored_hash)


def add_user(full_name, login, password, position, role, doctor_id=None):
    if len(password) < 8:
        raise ValueError("Пароль должен содержать не менее 8 символов.")
    if role not in (ROLE_ADMIN, ROLE_USER):
        raise ValueError("Неизвестная роль.")
    with get_cursor() as cursor:
        cursor.execute(
            """INSERT INTO users (full_name, login, password_hash, position, role_id, doctor_id)
               VALUES (%s, %s, %s, %s, (SELECT id FROM roles WHERE name = %s), %s)
               RETURNING id""",
            (check_full_name(full_name), login.strip().lower(), hash_password(password),
             check_text(position, "Должность"), role, doctor_id))
        return cursor.fetchone()[0]


def authenticate(login, password):
    """Проверяет логин и пароль. Возвращает (id, ФИО, роль, doctor_id) или None."""
    rows = fetch_all(
        """SELECT u.id, u.full_name, r.name, u.doctor_id, u.password_hash
           FROM users u JOIN roles r ON r.id = u.role_id
           WHERE u.login = %s""",
        (login.strip().lower(),))
    if rows and verify_password(password, rows[0][4]):
        return rows[0][:4]
    return None


def change_user_role(user_id, role):
    change_one(
        "UPDATE users SET role_id = (SELECT id FROM roles WHERE name = %s) WHERE id = %s",
        (role, user_id))


def delete_user(user_id):
    """Удаляет учетную запись. Последнего администратора удалить нельзя."""
    with get_cursor() as cursor:
        cursor.execute(
            """SELECT r.name, (SELECT COUNT(*) FROM users u2 JOIN roles r2 ON r2.id = u2.role_id
                               WHERE r2.name = %s)
               FROM users u JOIN roles r ON r.id = u.role_id WHERE u.id = %s""",
            (ROLE_ADMIN, user_id))
        row = cursor.fetchone()
        if row is None:
            raise ValueError("Пользователь не найден.")
        if row[0] == ROLE_ADMIN and row[1] <= 1:
            raise ValueError("Нельзя удалить последнего администратора.")
        cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))


def get_users():
    return fetch_all(
        """SELECT u.id, u.full_name, u.login, u.position, r.name
           FROM users u JOIN roles r ON r.id = u.role_id ORDER BY u.full_name""")


# ---------------------------------------------------------------------------
# 5. Пациенты
# ---------------------------------------------------------------------------
def get_or_create(cursor, table, column, value):
    """Возвращает id записи справочника, при отсутствии - создает ее.
    Имена таблиц задаются только в коде программы, а не пользователем.
    """
    queries = {
        ("organizations", "name"): (
            "INSERT INTO organizations (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
            "SELECT id FROM organizations WHERE name = %s"),
        ("specialties", "name"): (
            "INSERT INTO specialties (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
            "SELECT id FROM specialties WHERE name = %s"),
        ("cabinets", "number"): (
            "INSERT INTO cabinets (number) VALUES (%s) ON CONFLICT (number) DO NOTHING",
            "SELECT id FROM cabinets WHERE number = %s"),
    }
    insert_sql, select_sql = queries[(table, column)]
    cursor.execute(insert_sql, (value,))
    cursor.execute(select_sql, (value,))
    return cursor.fetchone()[0]


def add_patient(full_name, birth_date, passport_series, passport_number,
                snils, phone, organization=None):
    data = prepare_patient(full_name, birth_date, passport_series,
                           passport_number, snils, phone)
    name, birth, series, number, snils_value, phone_value = data
    with get_cursor() as cursor:
        org_id = None
        if organization and organization.strip():
            org_id = get_or_create(cursor, "organizations", "name", organization.strip())
        cursor.execute(
            """INSERT INTO patients (full_name_enc, birth_date_enc, passport_series_enc,
                   passport_number_enc, snils_enc, phone_enc, snils_hash, passport_hash, organization_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (encrypt_value(name), encrypt_value(birth.isoformat()), encrypt_value(series),
             encrypt_value(number), encrypt_value(snils_value), encrypt_value(phone_value),
             private_hash(snils_value), private_hash(series + number), org_id))
        return cursor.fetchone()[0]

def update_patient(patient_id, full_name, birth_date, passport_series,
                   passport_number, snils, phone, organization=None):
    data = prepare_patient(full_name, birth_date, passport_series,
                           passport_number, snils, phone)
    name, birth, series, number, snils_value, phone_value = data
    with get_cursor() as cursor:
        org_id = None
        if organization and organization.strip():
            org_id = get_or_create(cursor, "organizations", "name", organization.strip())
        cursor.execute(
            """UPDATE patients SET full_name_enc=%s, birth_date_enc=%s,
                   passport_series_enc=%s, passport_number_enc=%s, snils_enc=%s, phone_enc=%s,
                   snils_hash=%s, passport_hash=%s, organization_id=%s
               WHERE id=%s""",
            (encrypt_value(name), encrypt_value(birth.isoformat()), encrypt_value(series),
             encrypt_value(number), encrypt_value(snils_value), encrypt_value(phone_value),
             private_hash(snils_value), private_hash(series + number), org_id, patient_id))
        if cursor.rowcount == 0:
            raise ValueError("Пациент не найден.")

def get_patient_private(patient_id):
    """Возвращает расшифрованные персональные данные пациента для интерфейса."""
    rows = fetch_all("""SELECT full_name_enc, birth_date_enc, passport_series_enc,
                              passport_number_enc, snils_enc, phone_enc
                       FROM patients WHERE id=%s""", (patient_id,))
    if not rows:
        raise ValueError("Пациент не найден.")
    name, birth, series, number, snils, phone = rows[0]
    return (decrypt_value(name), decrypt_value(birth), decrypt_value(series),
            decrypt_value(number), decrypt_value(snils), decrypt_value(phone))

def get_patient_card(patient_id):
    """Данные карточки: ФИО, дата, паспорт, СНИЛС, телефон, организация."""
    values = get_patient_private(patient_id)
    organizations = fetch_all("SELECT o.name FROM patients p LEFT JOIN organizations o ON o.id=p.organization_id WHERE p.id=%s", (patient_id,))
    birth = datetime.strptime(values[1], "%Y-%m-%d").strftime("%d.%m.%Y")
    return (values[0], birth, values[2] + " " + values[3], values[4], values[5],
            organizations[0][0] or "")

def delete_patient(patient_id):
    """Пациента с историей осмотров удалить нельзя (защита от потери данных)."""
    if fetch_all("SELECT 1 FROM medical_exams WHERE patient_id = %s", (patient_id,)):
        raise ValueError("Нельзя удалить пациента: у него есть записи на осмотры.")
    change_one("DELETE FROM patients WHERE id = %s", (patient_id,))

def search_patients(query=""):
    """Поиск по расшифрованному ФИО или СНИЛС; в БД данные остаются зашифрованными."""
    query = (query or "").strip().casefold()
    digits = re.sub(r"[^0-9]", "", query)
    rows = fetch_all("""SELECT p.id, p.full_name_enc, p.birth_date_enc, p.snils_enc,
                              p.phone_enc, o.name
                       FROM patients p LEFT JOIN organizations o ON o.id=p.organization_id""")
    result = []
    for pid, name_enc, birth_enc, snils_enc, phone_enc, org in rows:
        name = decrypt_value(name_enc)
        snils = decrypt_value(snils_enc)
        if query and query not in name.casefold() and not (digits and digits in re.sub(r"[^0-9]", "", snils)):
            continue
        birth = datetime.strptime(decrypt_value(birth_enc), "%Y-%m-%d").strftime("%d.%m.%Y")
        result.append((pid, snils, name, birth, decrypt_value(phone_enc), org or ""))
    return sorted(result, key=lambda row: row[2].casefold())

# ---------------------------------------------------------------------------
# 6. Врачи
# ---------------------------------------------------------------------------
def add_doctor(full_name, specialty, cabinet, exam_types):
    if not exam_types:
        raise ValueError("Выберите хотя бы один вид осмотра.")
    with get_cursor() as cursor:
        specialty_id = get_or_create(cursor, "specialties", "name",
                                     check_text(specialty, "Специальность"))
        cabinet_id = get_or_create(cursor, "cabinets", "number",
                                   check_text(cabinet, "Кабинет"))
        cursor.execute(
            """INSERT INTO doctors (full_name, specialty_id, cabinet_id)
               VALUES (%s, %s, %s) RETURNING id""",
            (check_full_name(full_name), specialty_id, cabinet_id))
        doctor_id = cursor.fetchone()[0]
        for exam_type in exam_types:
            cursor.execute(
                """INSERT INTO doctor_exam_types (doctor_id, exam_type_id)
                   VALUES (%s, (SELECT id FROM exam_types WHERE name = %s))""",
                (doctor_id, exam_type))
        return doctor_id


def delete_doctor(doctor_id):
    """Врача, которому уже назначались пациенты, удалить не даст внешний ключ."""
    change_one("DELETE FROM doctors WHERE id = %s", (doctor_id,))


def get_doctors():
    return fetch_all(
        """SELECT d.id, c.number, s.name, d.full_name,
                  STRING_AGG(t.name, ', ' ORDER BY t.id)
           FROM doctors d
           JOIN specialties s ON s.id = d.specialty_id
           JOIN cabinets c ON c.id = d.cabinet_id
           LEFT JOIN doctor_exam_types dt ON dt.doctor_id = d.id
           LEFT JOIN exam_types t ON t.id = dt.exam_type_id
           GROUP BY d.id, c.number, s.name, d.full_name
           ORDER BY d.full_name""")

# ---------------------------------------------------------------------------
# 7. Медицинские осмотры
# ---------------------------------------------------------------------------
def lock_planned_exam(cursor, exam_id):
    """Проверяет, что осмотр можно изменять, и блокирует его до конца транзакции."""
    cursor.execute(
        """SELECT exam_type_id FROM medical_exams
           WHERE id = %s AND status = %s AND cancelled_at IS NULL
           FOR UPDATE""",
        (exam_id, STATUS_PLANNED))
    row = cursor.fetchone()
    if row is None:
        raise ValueError("Осмотр не найден, отменен или уже завершен.")
    return row[0]


def insert_referral(cursor, exam_id, exam_type_id, doctor_id):
    """Назначает врача, если он проводит данный вид осмотра."""
    cursor.execute(
        "SELECT 1 FROM doctor_exam_types WHERE doctor_id = %s AND exam_type_id = %s",
        (doctor_id, exam_type_id))
    if cursor.fetchone() is None:
        raise ValueError(f"Врач с id={doctor_id} не проводит этот вид осмотра.")
    cursor.execute(
        "INSERT INTO examination_results (exam_id, doctor_id) VALUES (%s, %s)",
        (exam_id, doctor_id))


def create_exam(patient_id, exam_type, exam_datetime, doctor_ids):
    """Записывает пациента на осмотр и назначает врачей (все или ничего)."""
    when = parse_datetime(exam_datetime)
    if not doctor_ids:
        raise ValueError("Не выбраны врачи.")
    with get_cursor() as cursor:
        cursor.execute("SELECT id FROM exam_types WHERE name = %s", (exam_type,))
        row = cursor.fetchone()
        if row is None:
            raise ValueError("Неизвестный вид осмотра.")
        type_id = row[0]
        cursor.execute(
            """INSERT INTO medical_exams (patient_id, exam_type_id, exam_datetime)
               VALUES (%s, %s, %s) RETURNING id""",
            (patient_id, type_id, when))
        exam_id = cursor.fetchone()[0]
        for doctor_id in doctor_ids:
            insert_referral(cursor, exam_id, type_id, doctor_id)
        return exam_id

def cancel_exam(exam_id):
    """Отменяет запись. Строка остается в базе, чтобы попасть в отчет «Отмены»."""
    with get_cursor() as cursor:
        lock_planned_exam(cursor, exam_id)
        cursor.execute("UPDATE medical_exams SET cancelled_at = NOW() WHERE id = %s",
                       (exam_id,))


def mark_exam_passed(user_id, exam_id, doctor_id, result_text):
    """Отметка о прохождении врача и сохранение результата.

    Пользователь (врач) может отмечать только свои направления,
    администратор - любые.
    """
    result_text = check_text(result_text, "Результат обследования")
    with get_cursor() as cursor:
        cursor.execute(
            """SELECT r.name, u.doctor_id FROM users u
               JOIN roles r ON r.id = u.role_id WHERE u.id = %s""",
            (user_id,))
        user = cursor.fetchone()
        if user is None or (user[0] != ROLE_ADMIN and user[1] != doctor_id):
            raise ValueError("Нет прав: можно отметить только осмотр у своей фамилии.")
        lock_planned_exam(cursor, exam_id)
        cursor.execute(
            """UPDATE examination_results
               SET is_passed = TRUE, passed_at = NOW(), result_text = %s
               WHERE exam_id = %s AND doctor_id = %s""",
            (result_text, exam_id, doctor_id))
        if cursor.rowcount == 0:
            raise ValueError("Этот врач не назначен на данный осмотр.")


def complete_exam(exam_id):
    """Меняет статус на «Завершен», только если пройдены все врачи."""
    with get_cursor() as cursor:
        lock_planned_exam(cursor, exam_id)
        cursor.execute(
            """SELECT COUNT(*), COUNT(*) FILTER (WHERE NOT is_passed)
               FROM examination_results WHERE exam_id = %s""",
            (exam_id,))
        total, not_passed = cursor.fetchone()
        if total == 0 or not_passed > 0:
            raise ValueError(f"Нельзя завершить осмотр: не пройдено врачей - {not_passed}.")
        cursor.execute("UPDATE medical_exams SET status = %s WHERE id = %s",
                       (STATUS_DONE, exam_id))


def add_conclusion(exam_id, text):
    """Сохраняет итоговое заключение по завершенному осмотру."""
    text = check_text(text, "Текст заключения")
    with get_cursor() as cursor:
        cursor.execute(
            """INSERT INTO conclusions (exam_id, conclusion_text)
               SELECT id, %s FROM medical_exams WHERE id = %s AND status = %s""",
            (text, exam_id, STATUS_DONE))
        if cursor.rowcount == 0:
            raise ValueError("Заключение оформляется только по завершенному осмотру.")


# ---------------------------------------------------------------------------
# 8. Запросы для экранов и отчетов
# ---------------------------------------------------------------------------


def get_patient_history(patient_id):
    return fetch_all(
        """SELECT e.id, t.name, TO_CHAR(e.exam_datetime, 'DD.MM.YYYY HH24:MI'),
                  CASE WHEN e.cancelled_at IS NULL THEN e.status ELSE 'Отменен' END,
                  c.conclusion_text, TO_CHAR(c.issued_date, 'DD.MM.YYYY')
           FROM medical_exams e
           JOIN exam_types t ON t.id = e.exam_type_id
           LEFT JOIN conclusions c ON c.exam_id = e.id
           WHERE e.patient_id = %s
           ORDER BY e.exam_datetime DESC""",
        (patient_id,))


def report_by_exam_type(start_date, end_date):
    """Сводный отчет: вид осмотра, назначено, завершено, отменено."""
    return fetch_all(
        """SELECT t.name,
              COUNT(e.id) FILTER (WHERE e.status = 'Назначен' AND e.cancelled_at IS NULL),
              COUNT(e.id) FILTER (WHERE e.status = 'Завершен'),
              COUNT(e.id) FILTER (WHERE e.cancelled_at IS NOT NULL)
           FROM exam_types t
           LEFT JOIN medical_exams e ON e.exam_type_id = t.id
                AND e.exam_datetime::date BETWEEN %s AND %s
           GROUP BY t.id, t.name
           ORDER BY t.id""",
        (parse_date(start_date), parse_date(end_date)))


def report_by_organization(start_date, end_date):
    """Отчет по организациям: всего осмотров, завершено, не завершено."""
    return fetch_all(
        """SELECT COALESCE(o.name, 'Без организации'), COUNT(*),
                  COUNT(*) FILTER (WHERE e.status = 'Завершен'),
                  COUNT(*) FILTER (WHERE e.status = 'Назначен')
           FROM medical_exams e
           JOIN patients p ON p.id = e.patient_id
           LEFT JOIN organizations o ON o.id = p.organization_id
           WHERE e.cancelled_at IS NULL AND e.exam_datetime::date BETWEEN %s AND %s
           GROUP BY o.name
           ORDER BY 1""",
        (parse_date(start_date), parse_date(end_date)))


def count_examinations(start_date, end_date):
    """Обследования у врачей за период: (пройдено, не пройдено)."""
    return fetch_all(
        """SELECT COUNT(*) FILTER (WHERE er.is_passed),
                  COUNT(*) FILTER (WHERE NOT er.is_passed)
           FROM examination_results er
           JOIN medical_exams e ON e.id = er.exam_id
           WHERE e.cancelled_at IS NULL AND e.exam_datetime::date BETWEEN %s AND %s""",
        (parse_date(start_date), parse_date(end_date)))[0]


# ---------------------------------------------------------------------------
# 9. Тестовые данные (вымышленные)
# ---------------------------------------------------------------------------
def fill_test_data():
    """Добавляет тестовые записи, только если база еще пустая.

    Если заполнение прервалось, удалите базу и создайте ее заново.
    """
    if fetch_all("SELECT 1 FROM users LIMIT 1"):
        print("Данные уже есть, тестовое заполнение пропущено.")
        return

    all_types = ["Предварительный", "Периодический", "Профилактический"]
    therapist = add_doctor("Смирнова Анна Петровна", "Терапевт", "101", all_types)
    surgeon = add_doctor("Кузнецов Игорь Олегович", "Хирург", "205", all_types[:2])
    eye_doctor = add_doctor("Орлова Мария Сергеевна", "Офтальмолог", "310", all_types)

    ivanov = add_patient("Иванов Иван Иванович", "15.03.1990", "3301", "123456",
                         "112-233-445 95", "+79001112233", "ООО «Ромашка»")
    petrova = add_patient("Петрова Ольга Николаевна", "02.11.1985", "3302", "654321",
                          "123-456-789 01", "+79004445566", "АО «Вектор»")
    sidorov = add_patient("Сидоров Павел Андреевич", "27.07.2000", "3303", "111222",
                          "987-654-321 00", "+79007778899")

    # Пароли только для учебной проверки
    admin_id = add_user("Васильев Петр Ильич", "admin", "Admin12345",
                        "Регистратор", ROLE_ADMIN)
    add_user("Смирнова Анна Петровна", "smirnova", "Doctor12345",
             "Врач-терапевт", ROLE_USER, therapist)

    # Завершенный осмотр с результатами и заключением
    exam1 = create_exam(ivanov, "Периодический", "01.12.2026 09:00",
                        [therapist, surgeon])
    mark_exam_passed(admin_id, exam1, therapist, "Жалоб нет, АД 120/80.")
    mark_exam_passed(admin_id, exam1, surgeon, "Патологий не выявлено.")
    complete_exam(exam1)
    add_conclusion(exam1, "Медицинских противопоказаний к работе не выявлено.")

    # Незавершенный осмотр
    exam2 = create_exam(petrova, "Предварительный", "10.12.2026 10:30",
                        [therapist, eye_doctor])
    mark_exam_passed(admin_id, exam2, therapist, "Здорова.")

    # Отмененная запись
    exam3 = create_exam(sidorov, "Профилактический", "11.12.2026 11:00", [eye_doctor])
    cancel_exam(exam3)
    print("Тестовые данные добавлены.")


# ---------------------------------------------------------------------------
# 10. Примеры работы
# ---------------------------------------------------------------------------
def print_rows(title, rows):
    print(f"\n--- {title} ---")
    for row in rows:
        print(" | ".join("-" if value is None else str(value) for value in row))
    if not rows:
        print("(нет данных)")


def show_examples():
    period = ("01.12.2026", "31.12.2026")
    print_rows("Поиск по ФИО «иван»", search_patients("иван"))
    print_rows("Поиск по СНИЛС «123-456»", search_patients("123-456"))
    print_rows("Врачи", get_doctors())
    print_rows("Сводный отчет (вид | назначено | завершено | отмены)",
               report_by_exam_type(*period))
    print_rows("По организациям (всего | завершено | не завершено)",
               report_by_organization(*period))
    passed, not_passed = count_examinations(*period)
    print(f"\nОбследований пройдено: {passed}, не пройдено: {not_passed}")
    print_rows("Пользователи", get_users())

    print("\n--- Проверка входа ---")
    print("Верный пароль:", authenticate("admin", "Admin12345"))
    print("Неверный пароль:", authenticate("admin", "wrong"))

    print("\n--- Проверка защиты от ошибок ---")
    try:
        add_patient("Иванов Иван Иванович", "15.03.1990", "3301", "123456",
                    "112-233-445 95", "+79001112233")
    except psycopg2.IntegrityError:
        print("Дубликат пациента отклонен базой данных.")
    try:
        format_snils("123")
    except ValueError as error:
        print("Ошибка ввода:", error)


def get_conclusion(exam_id):
    """Текст заключения по осмотру или None, если его еще нет."""
    rows = fetch_all("SELECT conclusion_text FROM conclusions WHERE exam_id = %s", (exam_id,))
    return rows[0][0] if rows else None


def get_exam_results(exam_id):
    """Результаты обследований врачей по осмотру: (ФИО врача, результат)."""
    return fetch_all(
        """SELECT d.full_name, er.result_text FROM examination_results er
           JOIN doctors d ON d.id = er.doctor_id WHERE er.exam_id = %s ORDER BY d.full_name""",
        (exam_id,))


def main():
    try:
        create_tables()
        print("Таблицы готовы.")
        fill_test_data()
        show_examples()
    except UnicodeDecodeError:
        # psycopg2 в русской Windows может так сообщать об ошибке подключения
        print("Не удалось подключиться. Проверьте пароль, имя базы и порт в DB_CONFIG.")
    except psycopg2.OperationalError as error:
        print("Ошибка подключения к PostgreSQL:", error)
    except psycopg2.Error as error:
        print("Ошибка выполнения запроса:", error)
    except ValueError as error:
        print("Ошибка в данных:", error)


if __name__ == "__main__":
    main()
