"""Приложение учета медосмотров. Запуск: python app.py (рядом должен лежать database.py)."""
import csv
import sys
from datetime import date, datetime
from html import escape

import psycopg2
from PyQt6.QtCore import QLibraryInfo, Qt, QTranslator
from PyQt6.QtGui import QPdfWriter, QTextDocument
from PyQt6.QtWidgets import *

import database as db

STYLE = """
QWidget { background: white; color: black; font-size: 13px; }
QPushButton { border: 2px solid #222; padding: 7px 14px; font-weight: bold; }
QPushButton:hover { background: #e8e8e8; }
QLineEdit, QComboBox, QListWidget { border: 1px solid #222; padding: 6px; }
QTableWidget { border: 3px solid #222; gridline-color: #555; }
QHeaderView { border: none; }
QHeaderView::section { background: #ececec; border: none; padding: 6px; font-weight: bold; }
QHeaderView::section:horizontal { border-right: 1px solid #555; border-bottom: 3px solid #222; }
QHeaderView::section:horizontal:last, QHeaderView::section:horizontal:only-one { border-right: none; }
QHeaderView::section:vertical { border-right: 3px solid #222; border-bottom: 1px solid #555; }
QTableCornerButton::section { background: #ececec; border: none; border-right: 3px solid #222; border-bottom: 3px solid #222; }
QTableWidget::item:selected { background: #cfcfcf; color: black; }
QFrame#box { border: 2px solid #222; }
QLabel#title { font-size: 18px; font-weight: bold; }
"""
PAGE_SIZE = 10


def title_label(text):
    label = QLabel(text)
    label.setObjectName("title")
    return label


def paginate(table, step=0):
    pages = max(1, -(-table.rowCount() // PAGE_SIZE))
    table.page = min(max(table.page + step, 0), pages - 1)
    for r in range(table.rowCount()):
        table.setRowHidden(r, r // PAGE_SIZE != table.page)
    table.info.setText(f"Страница {table.page + 1} из {pages}")


TYPES = ["Предварительный", "Периодический", "Профилактический"]


# Понятные причины для ограничений базы данных
REASONS = {
    "users_login_check": "Логин: от 3 до 50 символов, только латинские буквы, цифры и знак _.",
    "users_login_key": "Пользователь с таким логином уже есть.",
    "users_doctor_id_key": "У этого врача уже есть учетная запись.",
    "uq_exam_planned": "Пациент уже записан на этот вид медосмотра.",
    "uq_exam_day": "На этот день у пациента уже есть такой медосмотр.",
    "uq_patients_snils_hash": "Пациент с таким СНИЛС уже есть.",
    "uq_patients_passport_hash": "Пациент с таким паспортом уже есть.",
    "doctors_full_name_specialty_id_key": "Такой врач уже есть.",
    "medical_exams_patient_id_fkey": "Нельзя удалить пациента: у него есть медосмотры.",
    "examination_results_doctor_id_fkey": "Нельзя удалить врача: он указан в медосмотрах.",
}


def error_reason(error):
    """Возвращает только причину ошибки, без технических подробностей."""
    if isinstance(error, psycopg2.OperationalError):
        return "Нет связи с базой данных."
    if isinstance(error, psycopg2.Error):
        if error.diag.constraint_name in REASONS:
            return REASONS[error.diag.constraint_name]
        if isinstance(error, psycopg2.DataError):
            return "Слишком длинное или неверное значение в одном из полей."
        return "Данные заполнены не полностью или неверно."
    if isinstance(error, PermissionError):
        return "Не удалось сохранить файл. Закройте его, если он открыт."
    return str(error)


def show_error(kind, error, trace=None):
    """Показывает любую ошибку в окне, программа не закрывается."""
    QMessageBox.warning(None, "Ошибка", error_reason(error))


def button(layout, text, action):
    b = QPushButton(text)
    b.clicked.connect(lambda _: action())
    layout.addWidget(b)


def form(title, fields, save):
    """Окно ввода. Текст - поле, список - выбор, словарь {название: id} - галочки."""
    dialog = QDialog()
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(450)
    layout = QFormLayout(dialog)
    widgets = []
    layout.addRow(title_label(title.upper()))
    for label, value in fields:
        if isinstance(value, str):
            w = QLineEdit(value)
            if label == "Пароль":
                w.setEchoMode(QLineEdit.EchoMode.Password)
        elif isinstance(value, list):
            w = QComboBox()
            w.addItems(value)
        else:
            w = QListWidget()
            for name, key in value.items():
                item = QListWidgetItem(name, w)
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setCheckState(Qt.CheckState.Unchecked)
        layout.addRow(label, w)
        widgets.append(w)

    def read(w):
        if isinstance(w, QLineEdit):
            return w.text()
        if isinstance(w, QComboBox):
            return w.currentText()
        return [w.item(i).data(Qt.ItemDataRole.UserRole) for i in range(w.count())
                if w.item(i).checkState() == Qt.CheckState.Checked]

    def accept():
        save(*[read(w) for w in widgets])  # при ошибке окно останется открытым
        dialog.accept()

    button(layout, "Войти" if title == "Авторизация" else "Сохранить", accept)
    return dialog.exec()


def make_table(headers):
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    return t


def fill(table, rows):
    table.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            item = QTableWidgetItem("" if value is None else str(value))
            if c == 0:
                # Храним исходный индекс, чтобы выбор работал и на следующих страницах.
                item.setData(Qt.ItemDataRole.UserRole, r)
            table.setItem(r, c, item)
    paginate(table)


def selected(table, rows):
    r = table.currentRow()
    if not 0 <= r < table.rowCount() or table.item(r, 0) is None:
        raise ValueError("Сначала выберите строку в таблице.")
    index = table.item(r, 0).data(Qt.ItemDataRole.UserRole)
    if index is None or not 0 <= index < len(rows):
        raise ValueError("Не удалось определить выбранную запись.")
    return rows[index]


def confirm(text):
    return QMessageBox.question(None, "Подтверждение", text) == QMessageBox.StandardButton.Yes


def save_pdf(title, html):
    path, _ = QFileDialog.getSaveFileName(None, title, title + ".pdf", "PDF (*.pdf)")
    if path:
        doc = QTextDocument()
        doc.setHtml(f"<h2>{escape(title)}</h2>{html}")
        doc.print(QPdfWriter(path))


def apply_template(text, template):
    """Расставляет цифры по шаблону строго по порядку, без пропусков."""
    prefix = template[:template.index("0")].strip()  # "+7" у телефона
    if prefix and (text.startswith(prefix) or prefix.startswith(text)):
        text = text[len(prefix):]
    digits = [ch for ch in text if ch.isdigit()]
    result = ""
    for ch in template:
        if not digits:
            break
        result += digits.pop(0) if ch == "0" else ch
    return result


class TemplateEdit(QLineEdit):
    def __init__(self, template):
        super().__init__()
        self.template = template
        self.textEdited.connect(lambda text: self.setText(apply_template(text, template)))


def full_datetime(text):
    """«ДД.ММ ЧЧ:ММ» -> с годом: текущий, а для прошедшей даты следующий."""
    for year in (date.today().year, date.today().year + 1):
        try:
            when = datetime.strptime(f"{year} {text}", "%Y %d.%m %H:%M")
        except ValueError:
            continue
        if when >= datetime.now().replace(second=0, microsecond=0):
            return when.strftime("%d.%m.%Y %H:%M")
    raise ValueError("Введите дату и время полностью: ДД.ММ ЧЧ:ММ.")


def normalize_phone(text):
    """9001234567, 89001234567, +7 (900) 123-45-67 -> +79001234567."""
    digits = "".join(filter(str.isdigit, text))
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    return "+7" + digits


class MainWindow(QWidget):
    def __init__(self, user):
        super().__init__()
        self.user_id, name, role, self.doctor_id = user
        self.admin = role == db.ROLE_ADMIN
        self.setWindowTitle("Информационная система учета медосмотров")
        root = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(title_label("Учет медосмотров"))
        top.addStretch()
        top.addWidget(QLabel("Информационная система учета медосмотров"))
        top.addStretch()
        top.addWidget(QLabel(f"{name} — {role}"))
        button(top, "Выход", self.close)
        bar = QFrame()
        bar.setObjectName("box")
        bar.setLayout(top)
        root.addWidget(bar)
        body = QHBoxLayout()
        self.menu = QVBoxLayout()
        self.menu.addWidget(title_label("Разделы"))
        self.pages = QStackedWidget()
        side = QFrame()
        side.setObjectName("box")
        side.setFixedWidth(210)
        side.setLayout(self.menu)
        body.addWidget(side)
        body.addWidget(self.pages, 1)
        root.addLayout(body)

        self.add_page("Главное окно", self.main_page())
        self.add_page("Реестр пациентов", self.patients_page())
        if self.admin:  # остальные разделы только для администратора
            self.booking_page()
            self.card_page()
            button(self.menu, "Запись на медосмотр", self.book)
            self.add_page("Отчетность", self.reports_page())
            self.add_page("Реестр медосмотров", self.doctors_page())
            self.add_page("Учетные записи", self.users_page())
        self.menu.addStretch()
        self.load_main()

    def closeEvent(self, event):
        if confirm("Вы действительно хотите выйти?"):
            event.accept()
        else:
            event.ignore()

    def add_page(self, title, page):
        widget, load = page
        self.pages.addWidget(widget)

        def open_page():
            load()
            self.pages.setCurrentWidget(widget)

        button(self.menu, title, open_page)

    def page(self, title, headers, actions):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        panel = QHBoxLayout()
        table = make_table(headers)
        panel.addWidget(title_label(title))
        panel.addStretch()
        layout.addLayout(panel)
        layout.addWidget(table)
        buttons = QHBoxLayout()
        for text, action in actions:
            button(buttons, text, action)
        buttons.addStretch()
        table.page, table.info = 0, QLabel()
        button(buttons, "Назад", lambda: paginate(table, -1))
        buttons.addWidget(table.info)
        button(buttons, "Далее", lambda: paginate(table, 1))
        layout.addLayout(buttons)
        return widget, panel, table

    # ---------- Главное окно ----------
    def main_page(self):
        def history():
            rows = db.get_patient_history(selected(table, data)[0])
            text = "\n".join(f"{r[2]} {r[1]}: {r[3]}" for r in rows)
            QMessageBox.information(self, "История осмотров", text or "Осмотров нет.")

        actions = [("История осмотров", history)]
        if self.admin:
            actions = [("Добавить запись", self.book), ("Отменить запись", self.cancel)]
        widget, panel, self.main = self.page(
            "Главное окно",
            ["СНИЛС", "ФИО пациента", "Вид медосмотра", "Дата", "ФИО врачей", "Кабинеты"],
            actions)
        self.search, self.filter = QLineEdit(), QLineEdit()
        self.search.setPlaceholderText("ФИО пациента или СНИЛС")
        self.filter.setPlaceholderText("ФИО врача или номер кабинета")
        self.count = QLabel()
        panel.addWidget(QLabel("Поиск:"))
        panel.addWidget(self.search)
        button(panel, "Найти", self.load_main)
        panel.addWidget(QLabel("Фильтр:"))
        panel.addWidget(self.filter)
        button(panel, "Фильтр", self.load_main)
        panel.addWidget(self.count)
        self.main.itemClicked.connect(self.mark)
        return widget, self.load_main

    def load_main(self):
        s, f = self.search.text().strip(), self.filter.text().strip()
        base_rows = db.fetch_all(
            """SELECT e.id, d.id, er.is_passed, p.id, t.name,
                      TO_CHAR(e.exam_datetime, 'DD.MM.YYYY HH24:MI'), d.full_name, c.number, e.status,
                      p.full_name_enc, p.snils_enc
               FROM medical_exams e JOIN patients p ON p.id=e.patient_id
               JOIN exam_types t ON t.id=e.exam_type_id
               JOIN examination_results er ON er.exam_id=e.id
               JOIN doctors d ON d.id=er.doctor_id JOIN cabinets c ON c.id=d.cabinet_id
               WHERE e.cancelled_at IS NULL AND (%s='' OR d.full_name ILIKE %s OR c.number=%s)
               ORDER BY e.exam_datetime, d.full_name""", (f, f"%{f}%", f))
        self.rows = []
        query = s.casefold()
        digits = ''.join(ch for ch in query if ch.isdigit())
        for row in base_rows:
            name, snils = db.decrypt_value(row[9]), db.decrypt_value(row[10])
            if query and query not in name.casefold() and not (digits and digits in ''.join(ch for ch in snils if ch.isdigit())):
                continue
            self.rows.append((row[0], row[1], row[2], row[3], snils, name, row[4], row[5], row[6], row[7], row[8]))
        fill(self.main, [row[4:10] for row in self.rows])
        for r, row in enumerate(self.rows):
            self.main.item(r, 4).setCheckState(
                Qt.CheckState.Checked if row[2] else Qt.CheckState.Unchecked)
            if not self.admin and row[1] != self.doctor_id:  # врач отмечает только свое направление
                item = self.main.item(r, 4)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        self.count.setText(f"Пациентов: {len({row[3] for row in self.rows})}")

    def mark(self, item):
        if item.column() != 4:
            return
        index = self.main.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        if index is None or not 0 <= index < len(self.rows):
            return
        row = self.rows[index]
        if (not self.admin and row[1] != self.doctor_id) or (item.checkState() == Qt.CheckState.Checked) == row[2]:
            return
        try:
            if not row[2]:
                self.mark_passed(row)
        finally:
            self.load_main()

    def mark_passed(self, row):
        """Врач вводит результат. После последнего врача осмотр завершается."""
        text, ok = QInputDialog.getMultiLineText(self, "Осмотр пройден", "Результат:")
        if not ok:
            return
        db.mark_exam_passed(self.user_id, row[0], row[1], text)
        left = db.fetch_all("SELECT COUNT(*) FROM examination_results WHERE exam_id = %s "
                            "AND NOT is_passed", (row[0],))[0][0]
        if left == 0:
            db.complete_exam(row[0])

    def booking_page(self):
        self.booking = QWidget()
        layout = QVBoxLayout(self.booking)
        layout.addWidget(title_label("Запись на медосмотр"))
        layout.addWidget(QLabel("1. Пациент:"))
        self.patient = QComboBox()
        layout.addWidget(self.patient)
        layout.addWidget(QLabel("2. Выбор вида медосмотра:"))
        self.kind, self.chosen, self.when = QComboBox(), QListWidget(), TemplateEdit("00.00 00:00")
        self.kind.addItems(TYPES)
        self.kind.currentTextChanged.connect(lambda _: self.chosen.clear())
        layout.addWidget(self.kind)
        row = QHBoxLayout()
        button(row, "Выбор врачей и направлений", self.choose_doctors)
        button(row, "Удалить прием", lambda: self.chosen.takeItem(self.chosen.currentRow()))
        layout.addLayout(row)
        layout.addWidget(QLabel("Список для прохождения медосмотра"))
        layout.addWidget(self.chosen)
        layout.addWidget(QLabel("Дата и время прохождения (ДД.ММ ЧЧ:ММ):"))
        layout.addWidget(self.when)
        row = QHBoxLayout()
        button(row, "Сохранить", self.save_booking)
        button(row, "Сформировать обходной лист", self.print_sheet)
        button(row, "Закрыть", lambda: (self.load_main(), self.pages.setCurrentIndex(0)))
        row.addStretch()
        layout.addLayout(row)
        self.pages.addWidget(self.booking)

    def book(self, patient_id=None):
        self.patient.clear()
        for p in db.search_patients():
            self.patient.addItem(f"{p[2]} | {p[1]}", p[0])
        if patient_id:
            self.patient.setCurrentIndex(self.patient.findData(patient_id))
        self.chosen.clear()
        self.when.clear()
        self.saved = None
        self.pages.setCurrentWidget(self.booking)

    def choose_doctors(self):
        doctors = {f"{d[3]} — {d[2]}, каб. {d[1]}": d[0] for d in db.get_doctors()
                   if self.kind.currentText() in (d[4] or "")}

        def save(ids):
            self.chosen.clear()
            for name, key in doctors.items():
                if key in ids:
                    item = QListWidgetItem(name, self.chosen)
                    item.setData(Qt.ItemDataRole.UserRole, key)

        form("Реестр медосмотров", [("Врачи", doctors)], save)

    def booking_state(self):
        """Что сейчас заполнено в форме записи."""
        doctors = [self.chosen.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.chosen.count())]
        return self.patient.currentData(), self.kind.currentText(), self.when.text(), doctors

    def save_booking(self):
        patient, kind, text, doctors = state = self.booking_state()
        when = full_datetime(text)
        exam = db.create_exam(patient, kind, when, doctors)
        self.saved = (state, exam, when)
        QMessageBox.information(self, "Готово", "Запись сохранена.")

    def print_sheet(self):
        if not self.saved or self.saved[0] != self.booking_state():
            raise ValueError("Сначала нажмите «Сохранить».")
        _, exam, when = self.saved
        sheet = "".join(f"<p>☐ {escape(self.chosen.item(i).text())}</p>" for i in range(self.chosen.count()))
        save_pdf(f"Обходной лист {exam}", f"<p>{escape(self.patient.currentText())}</p>"
                 f"<p>{self.kind.currentText()}, {when}</p>{sheet}")

    def card_page(self):
        self.card_widget = QWidget()
        layout = QVBoxLayout(self.card_widget)
        layout.addWidget(title_label("Реестр пациентов — Регистрационная карточка"))
        box = QFrame()
        box.setObjectName("box")
        grid = QGridLayout(box)
        grid.addWidget(QLabel("Личные данные пациента:"), 0, 0, 1, 4)
        self.fields = []
        # подпись, строка, столбец, шаблон ввода
        for label, r, c, template in [
                ("ФИО пациента:", 1, 0, ""),
                ("Дата рождения:", 1, 2, "00.00.0000"),
                ("№ паспорта:", 2, 0, "0000 000000"),
                ("СНИЛС:", 2, 2, "000-000-000 00"),
                ("Телефон:", 3, 0, "+7 000 000 00 00"),
                ("Организация:", 4, 0, "")]:
            field = TemplateEdit(template) if template else QLineEdit()
            if label == "Телефон:":
                field.setPlaceholderText(template)
            grid.addWidget(QLabel(label), r, c)
            grid.addWidget(field, r, c + 1)
            self.fields.append(field)
        layout.addWidget(box)
        row = QHBoxLayout()
        button(row, "Добавить", lambda: self.save_card(new=True))
        button(row, "Сохранить изменения", lambda: self.save_card(new=False))
        button(row, "Записать на медосмотр", self.book_from_card)
        button(row, "Закрыть", self.close_card)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()
        self.pages.addWidget(self.card_widget)

    def open_card(self, patient_id=None):
        self.card_id = patient_id
        values = [""] * 6
        if patient_id:
            values = db.get_patient_card(patient_id)
        for field, value in zip(self.fields, values):
            template = getattr(field, "template", "")
            field.setText(apply_template(value, template) if template else value)
        self.pages.setCurrentWidget(self.card_widget)

    def save_card(self, new):
        name, birth, passport, snils, phone, org = [f.text() for f in self.fields]
        passport = passport.replace(" ", "")
        phone = normalize_phone(phone)
        errors = []
        born, today = db.parse_date(birth), date.today()
        if today.year - born.year - ((today.month, today.day) < (born.month, born.day)) < 18:
            errors.append("Пациенту должно быть не меньше 18 лет.")
        for title, value, length in [("Паспорт", passport, 10),
                                     ("СНИЛС", "".join(filter(str.isdigit, snils)), 11)]:
            if len(value) != length:
                errors.append(f"{title}: нужно {length} цифр, введено {len(value)}.")
        if errors:
            raise ValueError("\n".join(errors))
        data = (name, birth, passport[:4], passport[4:], snils, phone, org)
        if new:
            self.card_id = db.add_patient(*data)
        elif self.card_id:
            db.update_patient(self.card_id, *data)
        else:
            raise ValueError("Для нового пациента нажмите «Добавить».")
        QMessageBox.information(self, "Готово", "Данные сохранены.")

    def book_from_card(self):
        if not self.card_id:
            raise ValueError("Сначала добавьте пациента.")
        self.book(self.card_id)

    def close_card(self):
        self.load_patients()
        self.pages.setCurrentWidget(self.patients_widget)

    def cancel(self):
        exam = selected(self.main, self.rows)[0]
        if confirm("Отменить запись на медосмотр?"):
            db.cancel_exam(exam)
            self.load_main()

    # ---------- Реестр пациентов ----------
    def patients_page(self):
        search = QLineEdit()
        search.setPlaceholderText("ФИО или СНИЛС")
        data = []

        def load():
            data[:] = db.search_patients(search.text())
            fill(table, [p[1:] for p in data])

        def delete():
            patient = selected(table, data)
            if confirm(f"Удалить пациента {patient[2]}?"):
                db.delete_patient(patient[0])
                load()

        actions = []
        if self.admin:
            actions += [("Добавить", self.open_card), ("Удалить", delete),
                        ("Изменить", lambda: self.open_card(selected(table, data)[0]))]
        widget, panel, table = self.page(
            "Реестр пациентов", ["СНИЛС", "ФИО", "Дата рождения", "Телефон", "Организация"], actions)
        panel.addWidget(search)
        button(panel, "Найти", load)
        self.patients_widget, self.load_patients = widget, load
        return widget, load

    # ---------- Отчетность ----------
    def reports_page(self):
        kind = QComboBox()
        kind.addItems(["Сводный отчет", "По организациям"])
        start = QLineEdit(date.today().strftime("01.%m.%Y"))
        end = QLineEdit(date.today().strftime("%d.%m.%Y"))
        report = []  # [заголовки, строки]

        def build():
            if kind.currentIndex() == 0:
                head = ["Вид медосмотра", "Назначено", "Завершено", "Отмены"]
                rows = db.report_by_exam_type(start.text(), end.text())
            else:
                head = ["Организация", "Всего", "Завершено", "Не завершено"]
                rows = db.report_by_organization(start.text(), end.text())
            report[:] = [head, rows]
            table.setHorizontalHeaderLabels(head)
            fill(table, rows)

        def to_csv():
            build()
            path, _ = QFileDialog.getSaveFileName(self, "Экспорт в CSV", f"{kind.currentText()} {start.text()}-{end.text()}.csv", "CSV (*.csv)")
            if path:
                with open(path, "w", newline="", encoding="utf-8-sig") as file:
                    csv.writer(file, delimiter=";").writerows([report[0], *report[1]])

        def save_report():
            build()
            path, _ = QFileDialog.getSaveFileName(
                self, "Сохранить отчет", f"{kind.currentText()} {start.text()}-{end.text()}.txt", "Текстовый файл (*.txt)")
            if path:
                with open(path, "w", encoding="utf-8-sig") as file:
                    file.write("	".join(report[0]) + "\n")
                    for row in report[1]:
                        file.write("	".join("" if value is None else str(value) for value in row) + "\n")

        def to_pdf():
            build()
            html = "".join("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>"
                           for row in [report[0], *report[1]])
            save_pdf(f"{kind.currentText()} {start.text()}-{end.text()}",
                     f"<table border='1' cellpadding='4'>{html}</table>")

        widget, panel, table = self.page(
            "Формирование отчетности", ["", "", "", ""], [("Сохранить", save_report), ("Экспорт в PDF", to_pdf), ("Экспорт в CSV", to_csv)])
        for w in (kind, start, end):
            panel.addWidget(w)
        button(panel, "Сформировать", build)
        return widget, build

    # ---------- Врачи ----------
    def doctors_page(self):
        data = []

        def load():
            data[:] = db.get_doctors()
            fill(table, [d[1:] for d in data])

        def add():
            form("Новый врач", [("ФИО", ""), ("Специальность", ""), ("Кабинет", ""),
                                ("Виды осмотров", {t: t for t in TYPES})], db.add_doctor)
            load()

        def delete():
            doctor = selected(table, data)
            if confirm(f"Удалить врача {doctor[3]}?"):
                db.delete_doctor(doctor[0])
                load()

        widget, _, table = self.page("Список врачей и кабинетов", ["Кабинет", "Специальность", "ФИО", "Виды медосмотра"],
                                     [("Добавить врача", add), ("Удалить", delete)])
        return widget, load

    # ---------- Учетные записи ----------
    def users_page(self):
        data = []

        def load():
            data[:] = db.get_users()
            fill(table, [u[1:] for u in data])

        def add():
            doctors = {"— не врач —": None}
            doctors.update({f"{d[3]} ({d[2]})": d[0] for d in db.get_doctors()})
            form("Новый пользователь",
                 [("ФИО", ""), ("Логин", ""), ("Пароль", ""), ("Должность", ""),
                  ("Роль", [db.ROLE_USER, db.ROLE_ADMIN]), ("Это врач", list(doctors))],
                 lambda *v: db.add_user(*v[:5], doctors[v[5]]))
            load()

        def change():
            user = selected(table, data)
            if user[0] == self.user_id:
                raise ValueError("Нельзя изменить собственную роль.")
            role, ok = QInputDialog.getItem(self, "Права", "Роль:",
                                            [db.ROLE_USER, db.ROLE_ADMIN], 0, False)
            if ok:
                db.change_user_role(user[0], role)
                load()

        def delete_user():
            user = selected(table, data)
            if user[0] == self.user_id:
                raise ValueError("Нельзя удалить собственную учетную запись.")
            if confirm(f"Удалить пользователя «{user[1]}»?"):
                db.delete_user(user[0])
                load()

        widget, _, table = self.page("Учетные записи", ["ФИО", "Логин", "Должность", "Роль"],
                                     [("Добавить пользователя", add), ("Изменить права", change),
                                      ("Удалить пользователя", delete_user)])
        return widget, load


def create_first_admin():
    """Создает первую учетную запись администратора для пустой базы."""
    if db.fetch_all("SELECT 1 FROM users LIMIT 1"):
        return True
    QMessageBox.information(
        None, "Первый запуск",
        "В базе пока нет пользователей. Сначала создайте учетную запись администратора.")
    created = []

    def save(name, login_name, password, position):
        db.add_user(name, login_name, password, position, db.ROLE_ADMIN)
        created.append(True)

    result = form("Создание администратора",
                  [("ФИО", ""), ("Логин", "admin"), ("Пароль", ""), ("Должность", "Администратор")],
                  save)
    return bool(created) and result == QDialog.DialogCode.Accepted


def login():
    """Окно авторизации по макету из технического задания."""
    dialog = QDialog()
    dialog.setWindowTitle("Информационная система учета медосмотров")
    dialog.setFixedSize(390, 370)

    outer = QVBoxLayout(dialog)
    outer.setContentsMargins(28, 22, 28, 22)

    frame = QFrame()
    frame.setObjectName("loginBox")
    frame.setStyleSheet("QFrame#loginBox { border: none; background: white; }")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(30, 28, 30, 28)
    layout.setSpacing(12)

    heading = QLabel("АВТОРИЗАЦИЯ")
    heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
    heading.setStyleSheet("font-size: 17px; font-weight: bold; border: none;")
    layout.addWidget(heading)
    layout.addSpacing(12)

    layout.addWidget(QLabel("Имя пользователя"))
    name = QLineEdit()
    name.setMinimumHeight(34)
    layout.addWidget(name)

    layout.addWidget(QLabel("Пароль"))
    password = QLineEdit()
    password.setEchoMode(QLineEdit.EchoMode.Password)
    password.setMinimumHeight(34)
    layout.addWidget(password)

    layout.addSpacing(8)
    enter = QPushButton("Войти")
    enter.setMinimumSize(105, 42)
    enter.setFixedWidth(105)
    layout.addWidget(enter, alignment=Qt.AlignmentFlag.AlignHCenter)
    outer.addWidget(frame)

    result = []

    def check():
        try:
            user = db.authenticate(name.text().strip(), password.text())
            if user is None:
                QMessageBox.warning(dialog, "Авторизация", "Неверный логин или пароль.")
                password.clear()
                password.setFocus()
                return
            result.append(user)
            dialog.accept()
        except Exception as error:
            QMessageBox.warning(dialog, "Ошибка авторизации", error_reason(error))

    enter.clicked.connect(check)
    password.returnPressed.connect(check)
    name.returnPressed.connect(password.setFocus)

    if dialog.exec() == QDialog.DialogCode.Accepted and result:
        return result[0]
    return None


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")  # одинаковые линии в любой версии Windows
    app.setStyleSheet(STYLE)
    translator = QTranslator()
    if translator.load("qtbase_ru", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    sys.excepthook = show_error
    try:
        db.create_tables()
    except Exception as error:
        show_error(type(error), "Нет подключения к базе. Проверьте DB_CONFIG.")
        sys.exit(1)
    if not create_first_admin():
        sys.exit(0)
    current_user = login()
    if current_user:
        window = MainWindow(current_user)
        window.setGeometry(app.primaryScreen().availableGeometry())  # весь экран без панели задач
        window.show()
        sys.exit(app.exec())
